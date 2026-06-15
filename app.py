from __future__ import annotations

import math
import os
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pymssql
from flask import Flask, abort, redirect, render_template, request, url_for


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PAGE_SIZE = 20
THAI_MONTHS = (
    "",
    "ม.ค.",
    "ก.พ.",
    "มี.ค.",
    "เม.ย.",
    "พ.ค.",
    "มิ.ย.",
    "ก.ค.",
    "ส.ค.",
    "ก.ย.",
    "ต.ค.",
    "พ.ย.",
    "ธ.ค.",
)
TABLES = {
    "reports": "tbl_BRreport_cache",
    "details": "tbl_BRdetail_cache",
    "manhours": "tbl_BRManHour_cache",
    "parts": "tbl_BRPart_cache",
}


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def repair_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if not value:
        return ""

    try:
        repaired = value.encode("latin1").decode("cp874")
        thai_chars = sum(0x0E00 <= ord(ch) <= 0x0E7F for ch in repaired)
        if thai_chars:
            return repaired
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value
    return value


def normalize_cell(value: Any) -> Any:
    value = repair_text(value)
    if isinstance(value, str):
        return value.strip()
    return value


def parse_ymd(date_text: str | None) -> datetime | None:
    if not date_text:
        return None
    clean = str(date_text).strip()
    if len(clean) == 8 and clean.isdigit():
        try:
            return datetime.strptime(clean, "%Y%m%d")
        except ValueError:
            return None
    for fmt in ("%d/%m/%Y", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(clean, fmt)
        except ValueError:
            continue
    return None


def parse_number(value: Any, default: float = 0.0) -> float:
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value in (1, "1", "true", "True", "Y", "y"):
        return True
    return False


def is_cancelled(row: dict[str, Any]) -> bool:
    return (
        row.get("รหัสผู้ยกเลิกรายการ") not in (None, "", "-")
        or row.get("วันที่เวลายกเลิกรายการ") not in (None, "", "-")
    )


def is_unassigned(row: dict[str, Any]) -> bool:
    work_order = pick_first(row, "เลขที่ใบงานซ่อม", default="")
    assignee_code = pick_first(row, "รหัสผู้รับงานซ่อม", default="")
    assignee_name = pick_first(row, "ชื่อผู้รับงานซ่อม", default="")
    return (
        not is_cancelled(row)
        and work_order in ("", "-")
        and assignee_code in ("", "-")
        and assignee_name in ("", "-")
    )


def pick_first(row: dict[str, Any], *keys: str, default: str = "-") -> str:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    return default


def format_time_display(time_text: str | None) -> str:
    if not time_text or time_text in ("", "-"):
        return ""
    clean = str(time_text).strip()
    if len(clean) == 6 and clean.isdigit():
        return f"{clean[:2]}:{clean[2:4]}"
    if ":" in clean:
        parts = clean.split(":")
        if len(parts) >= 2:
            return f"{parts[0]}:{parts[1]}"
    return clean


def format_date_display(date_text: str | None, time_text: str | None = None) -> str:
    parsed = parse_ymd(date_text)
    if not parsed:
        return "-"
    date_part = f"{parsed.day} {THAI_MONTHS[parsed.month]} {parsed.year}"
    time_part = format_time_display(time_text)
    if time_part:
        return f"{date_part} {time_part}"
    return date_part


def format_number(value: Any, decimals: int = 0) -> str:
    number = parse_number(value)
    if decimals:
        return f"{number:,.{decimals}f}"
    return f"{int(round(number)):,}"


def format_money_display(value: float) -> tuple[str, str]:
    if abs(value) >= 1_000_000:
        compact = value / 1_000_000
        return f"฿{compact:,.2f} ล้าน", f"({value:,.2f} บาท)"
    if abs(value) >= 1_000:
        return f"฿{value:,.2f}", "บาท"
    return f"฿{value:,.2f}", "บาท"


def format_chart_month(label: str) -> str:
    parsed = parse_ymd(f"{label}-01")
    if not parsed:
        return label
    return f"{THAI_MONTHS[parsed.month]} {parsed.year}"


def normalize_date_filter(value: str | None) -> str:
    if not value or not str(value).strip():
        return ""
    parsed = parse_ymd(str(value).strip())
    if not parsed:
        return str(value).strip()
    return parsed.strftime("%d/%m/%Y")


def default_year_start_date() -> str:
    today = datetime.now()
    return datetime(today.year, 1, 1).strftime("%d/%m/%Y")


def default_year_end_date() -> str:
    return datetime.now().strftime("%d/%m/%Y")


@dataclass
class DataBundle:
    reports: list[dict[str, Any]]
    report_lookup: dict[str, dict[str, Any]]
    details_by_bm: dict[str, list[dict[str, Any]]]
    manhours_by_bm: dict[str, list[dict[str, Any]]]
    parts_by_bm: dict[str, list[dict[str, Any]]]
    loaded_at: datetime


class DatabaseCache:
    def __init__(self, env_path: Path) -> None:
        self.env_path = env_path
        self.lock = threading.Lock()
        self.bundle: DataBundle | None = None

    def get_bundle(self, force_refresh: bool = False) -> DataBundle:
        with self.lock:
            if self.bundle is None or force_refresh:
                self.bundle = self._load()
            return self.bundle

    def _connection(self) -> pymssql.Connection:
        env = read_env(self.env_path)
        server = env.get("ip") or env.get("server") or env.get("host")
        user = env.get("user")
        password = env.get("password")
        database = env.get("database")
        if not all([server, user, password, database]):
            raise RuntimeError("Missing SQL Server connection settings in .env")

        return pymssql.connect(
            server=server,
            user=user,
            password=password,
            database=database,
            timeout=30,
            login_timeout=10,
        )

    def _rows_from_cursor(self, cursor: pymssql.Cursor) -> list[dict[str, Any]]:
        columns = [normalize_cell(col[0]) for col in cursor.description]
        rows: list[dict[str, Any]] = []
        for db_row in cursor.fetchall():
            record = {
                columns[index]: normalize_cell(value)
                for index, value in enumerate(db_row)
            }
            rows.append(record)
        return rows

    def _fetch_rows(self, cursor: pymssql.Cursor, table_name: str) -> list[dict[str, Any]]:
        cursor.execute(f"SELECT * FROM {table_name}")
        return self._rows_from_cursor(cursor)

    def _load(self) -> DataBundle:
        with self._connection() as conn:
            cursor = conn.cursor()
            reports = self._fetch_rows(cursor, TABLES["reports"])
            details = self._fetch_rows(cursor, TABLES["details"])
            manhours = self._fetch_rows(cursor, TABLES["manhours"])
            parts = self._fetch_rows(cursor, TABLES["parts"])

        reports.sort(
            key=lambda row: (
                parse_ymd(pick_first(row, "วันที่แจ้งซ่อม", default="")) or datetime.min,
                pick_first(row, "เวลาแจ้งซ่อม", default=""),
                pick_first(row, "เลขที่ใบแจ้งซ่อม", default=""),
            ),
            reverse=True,
        )

        report_lookup = {
            pick_first(row, "เลขที่ใบแจ้งซ่อม", default=""): row
            for row in reports
            if pick_first(row, "เลขที่ใบแจ้งซ่อม", default="")
        }

        return DataBundle(
            reports=reports,
            report_lookup=report_lookup,
            details_by_bm=self._group_by(details, "BMNo"),
            manhours_by_bm=self._group_by(manhours, "BMNo"),
            parts_by_bm=self._group_by(parts, "BMNo"),
            loaded_at=datetime.now(),
        )

    @staticmethod
    def _group_by(rows: list[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            value = pick_first(row, key, default="")
            if value:
                grouped[value].append(row)
        return dict(grouped)


app = Flask(__name__)
cache = DatabaseCache(ENV_PATH)


def get_filtered_reports(reports: list[dict[str, Any]], filters: dict[str, str]) -> list[dict[str, Any]]:
    query = filters.get("q", "").strip().lower()
    machine_filter = filters.get("machine", "").strip()
    urgency = filters.get("urgency", "").strip()
    repair_type = filters.get("repair_type", "").strip()
    department = filters.get("department", "").strip()
    status = filters.get("status", "").strip()
    start_date = parse_ymd(filters.get("start_date"))
    end_date = parse_ymd(filters.get("end_date"))

    matched: list[dict[str, Any]] = []
    for row in reports:
        report_no = pick_first(row, "เลขที่ใบแจ้งซ่อม")
        work_no = pick_first(row, "เลขที่ใบงานซ่อม")
        machine = pick_first(row, "ชื่อเครื่องจักร", "รหัสเครื่องจักร")
        requester = pick_first(row, "ชื่อผู้แจ้งซ่อม")
        description = pick_first(row, "รายละเอียดการแจ้งซ่อม", default="")
        row_date = parse_ymd(pick_first(row, "วันที่แจ้งซ่อม", default=""))

        if query:
            haystack = " ".join([report_no, work_no, machine, requester, description]).lower()
            if query not in haystack:
                continue
        if machine_filter and machine != machine_filter:
            continue
        if urgency and pick_first(row, "ระดับความเร่งด่วน") != urgency:
            continue
        if repair_type and pick_first(row, "ประเภทการแจ้งซ่อม") != repair_type:
            continue
        if department and pick_first(row, "หน่วยงานซ่อมบำรุง") != department:
            continue
        if status:
            is_closed = parse_bool(row.get("สถานะปิดใบงานซ่อม"))
            is_done = parse_bool(row.get("สถานะซ่อมเสร็จ"))
            row_status = (
                "cancelled"
                if is_cancelled(row)
                else "unassigned"
                if is_unassigned(row)
                else "closed"
                if is_closed
                else "completed"
                if is_done
                else "open"
            )
            if row_status != status:
                continue
        if start_date and (row_date is None or row_date < start_date):
            continue
        if end_date:
            end_inclusive = end_date.replace(hour=23, minute=59, second=59)
            if row_date is None or row_date > end_inclusive:
                continue

        matched.append(row)
    return matched


def build_filter_options(reports: list[dict[str, Any]]) -> dict[str, list[str]]:
    return {
        "machines": sorted({pick_first(row, "ชื่อเครื่องจักร", "รหัสเครื่องจักร") for row in reports if pick_first(row, "ชื่อเครื่องจักร", "รหัสเครื่องจักร") != "-"}),
        "urgencies": sorted({pick_first(row, "ระดับความเร่งด่วน") for row in reports if pick_first(row, "ระดับความเร่งด่วน") != "-"}),
        "repair_types": sorted({pick_first(row, "ประเภทการแจ้งซ่อม") for row in reports if pick_first(row, "ประเภทการแจ้งซ่อม") != "-"}),
        "departments": sorted({pick_first(row, "หน่วยงานซ่อมบำรุง") for row in reports if pick_first(row, "หน่วยงานซ่อมบำรุง") != "-"}),
    }


def summarize_reports(
    reports: list[dict[str, Any]],
    bundle: DataBundle,
) -> dict[str, Any]:
    cancelled_count = sum(is_cancelled(row) for row in reports)
    unassigned_count = sum(is_unassigned(row) for row in reports)
    closed_count = sum(parse_bool(row.get("สถานะปิดใบงานซ่อม")) for row in reports)
    completed_count = sum(parse_bool(row.get("สถานะซ่อมเสร็จ")) for row in reports)
    urgent_count = sum("1" in pick_first(row, "ระดับความเร่งด่วน", default="") for row in reports)
    unfinished_count = sum(
        not is_cancelled(row)
        and not is_unassigned(row)
        and not parse_bool(row.get("สถานะปิดใบงานซ่อม"))
        and not parse_bool(row.get("สถานะซ่อมเสร็จ"))
        for row in reports
    )

    part_total = 0.0
    manhour_total = 0.0
    machine_counter: Counter[str] = Counter()
    department_counter: Counter[str] = Counter()
    repair_type_counter: Counter[str] = Counter()
    urgency_counter: Counter[str] = Counter()
    monthly_counter: Counter[str] = Counter()

    for row in reports:
        machine_counter[pick_first(row, "ชื่อเครื่องจักร", "รหัสเครื่องจักร")] += 1
        department_counter[pick_first(row, "หน่วยงานซ่อมบำรุง")] += 1
        repair_type_counter[pick_first(row, "ประเภทการแจ้งซ่อม")] += 1
        urgency_counter[pick_first(row, "ระดับความเร่งด่วน")] += 1

        date_value = parse_ymd(pick_first(row, "วันที่แจ้งซ่อม", default=""))
        if date_value:
            monthly_counter[date_value.strftime("%Y-%m")] += 1

        work_order_no = pick_first(row, "เลขที่ใบงานซ่อม", default="")
        if work_order_no:
            manhour_total += sum(
                parse_number(item.get("BMTotal"))
                for item in bundle.manhours_by_bm.get(work_order_no, [])
            )
            part_total += sum(
                parse_number(item.get("PTotal"))
                for item in bundle.parts_by_bm.get(work_order_no, [])
            )

    avg_hours = manhour_total / len(reports) if reports else 0
    part_value, part_hint = format_money_display(part_total)
    chart_points = [
        {"label": format_chart_month(label), "value": value, "raw_label": label}
        for label, value in sorted(monthly_counter.items())[-12:]
    ]
    max_chart = max((item["value"] for item in chart_points), default=1)
    for item in chart_points:
        item["percent"] = max(8, round((item["value"] / max_chart) * 100))

    return {
        "cards": [
            {"label": "ใบแจ้งซ่อม", "value": f"{len(reports):,}", "hint": "จำนวนรายการตาม filter", "style": "", "filter_key": "all"},
            {"label": "งานซ่อมเสร็จ", "value": f"{completed_count:,}", "hint": "สถานะซ่อมเสร็จ", "style": "", "filter_key": "completed"},
            {"label": "ยังไม่ได้รับงาน", "value": f"{unassigned_count:,}", "hint": "ยังไม่มีผู้รับงานหรือเลขที่ใบงาน", "style": "", "filter_key": "unassigned"},
            {"label": "งานที่ยังไม่เสร็จ", "value": f"{unfinished_count:,}", "hint": "งานที่ยังเปิดดำเนินการ", "style": "", "filter_key": "open"},
            {"label": "งานปิดแล้ว", "value": f"{closed_count:,}", "hint": "สถานะปิดใบงานซ่อม", "style": "", "filter_key": "closed"},
            {"label": "งานเร่งด่วน", "value": f"{urgent_count:,}", "hint": "ระดับความเร่งด่วนภายใน 1 วัน", "style": "", "filter_key": "urgent"},
            {
                "label": "อะไหล่รวม",
                "value": part_value,
                "hint": f"{part_hint} · มูลค่าอะไหล่จากรายการที่เลือก",
                "style": "money",
                "filter_key": "",
            },
        ],
        "top_machines": machine_counter.most_common(8),
        "top_departments": department_counter.most_common(8),
        "top_types": repair_type_counter.most_common(8),
        "top_urgencies": urgency_counter.most_common(8),
        "monthly_chart": chart_points,
    }


def decorate_summary_cards(summary: dict[str, Any], filters: dict[str, str]) -> dict[str, Any]:
    active_status = filters.get("status", "")
    active_urgency = filters.get("urgency", "")
    cards: list[dict[str, Any]] = []

    for card in summary["cards"]:
        item = dict(card)
        filter_key = item.get("filter_key", "")
        item["clickable"] = False
        item["active"] = False
        item["url"] = ""

        if filter_key == "all":
            params = {key: value for key, value in filters.items() if key != "status"}
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_status == ""
            item["url"] = url_for("dashboard", **params)
        elif filter_key == "closed":
            params = dict(filters)
            params["status"] = "closed"
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_status == "closed"
            item["url"] = url_for("dashboard", **params)
        elif filter_key == "completed":
            params = dict(filters)
            params["status"] = "completed"
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_status == "completed"
            item["url"] = url_for("dashboard", **params)
        elif filter_key == "open":
            params = dict(filters)
            params["status"] = "open"
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_status == "open"
            item["url"] = url_for("dashboard", **params)
        elif filter_key == "unassigned":
            params = dict(filters)
            params["status"] = "unassigned"
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_status == "unassigned"
            item["url"] = url_for("dashboard", **params)
        elif filter_key == "urgent":
            params = dict(filters)
            params["urgency"] = "ภายใน 1 วัน"
            params["page"] = 1
            item["clickable"] = True
            item["active"] = active_urgency == "ภายใน 1 วัน"
            item["url"] = url_for("dashboard", **params)

        cards.append(item)

    summary["cards"] = cards
    return summary


def paginate(rows: list[dict[str, Any]], page: int) -> dict[str, Any]:
    total = len(rows)
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    page = min(max(page, 1), total_pages)
    start = (page - 1) * PAGE_SIZE
    end = start + PAGE_SIZE
    return {
        "rows": rows[start:end],
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "has_prev": page > 1,
        "has_next": page < total_pages,
    }


def status_label(row: dict[str, Any]) -> tuple[str, str]:
    if is_cancelled(row):
        return "cancelled", "ยกเลิก"
    if is_unassigned(row):
        return "unassigned", "ยังไม่ได้รับงาน"
    if parse_bool(row.get("สถานะปิดใบงานซ่อม")):
        return "closed", "ปิดงานแล้ว"
    if parse_bool(row.get("สถานะซ่อมเสร็จ")):
        return "completed", "ซ่อมเสร็จ"
    return "open", "กำลังดำเนินการ"


def enrich_report_row(row: dict[str, Any]) -> dict[str, Any]:
    report = dict(row)
    report_no = pick_first(row, "เลขที่ใบแจ้งซ่อม")
    request_date = pick_first(row, "วันที่แจ้งซ่อม")
    request_time = pick_first(row, "เวลาแจ้งซ่อม")
    report["report_no"] = report_no
    report["work_order_no"] = pick_first(row, "เลขที่ใบงานซ่อม")
    report["request_date"] = request_date
    report["request_time"] = request_time
    report["request_date_display"] = format_date_display(request_date, request_time)
    report["requester"] = pick_first(row, "ชื่อผู้แจ้งซ่อม", "รหัสผู้แจ้งซ่อม")
    report["machine"] = pick_first(row, "ชื่อเครื่องจักร", "รหัสเครื่องจักร")
    report["location"] = pick_first(row, "สถานที่ติดตั้ง")
    report["urgency"] = pick_first(row, "ระดับความเร่งด่วน")
    report["repair_type"] = pick_first(row, "ประเภทการแจ้งซ่อม")
    report["description"] = pick_first(row, "รายละเอียดการแจ้งซ่อม", default="-")
    report["department"] = pick_first(row, "หน่วยงานซ่อมบำรุง")
    status_key, status_text = status_label(row)
    report["status_key"] = status_key
    report["status_text"] = status_text
    return report


@app.context_processor
def inject_helpers() -> dict[str, Any]:
    def page_args(page: int) -> dict[str, str | int]:
        params = request.args.to_dict(flat=True)
        params["page"] = page
        return params

    def filter_args(**overrides: str) -> dict[str, str]:
        params = request.args.to_dict(flat=True)
        params.pop("page", None)
        for key, value in overrides.items():
            if value in (None, ""):
                params.pop(key, None)
            else:
                params[key] = value
        return params

    def filter_url(**overrides: str) -> str:
        return url_for("dashboard", **filter_args(**overrides))

    return {
        "now": datetime.now(),
        "request": request,
        "page_args": page_args,
        "filter_args": filter_args,
        "filter_url": filter_url,
        "fmt_date": format_date_display,
        "fmt_filter_date": normalize_date_filter,
        "fmt_num": format_number,
        "fmt_money": format_money_display,
    }


@app.route("/")
def dashboard() -> str:
    bundle = cache.get_bundle()
    filters = {
        "q": request.args.get("q", ""),
        "machine": request.args.get("machine", ""),
        "urgency": request.args.get("urgency", ""),
        "repair_type": request.args.get("repair_type", ""),
        "department": request.args.get("department", ""),
        "status": request.args.get("status", ""),
        "start_date": normalize_date_filter(
            request.args.get("start_date", default_year_start_date())
        ),
        "end_date": normalize_date_filter(
            request.args.get("end_date", default_year_end_date())
        ),
    }
    page = request.args.get("page", default=1, type=int)

    filtered_reports = [enrich_report_row(row) for row in get_filtered_reports(bundle.reports, filters)]
    summary = summarize_reports(filtered_reports, bundle)
    summary = decorate_summary_cards(summary, filters)
    pagination = paginate(filtered_reports, page)
    options = build_filter_options([enrich_report_row(row) for row in bundle.reports])

    return render_template(
        "dashboard.html",
        filters=filters,
        options=options,
        summary=summary,
        pagination=pagination,
        loaded_at=bundle.loaded_at,
    )


@app.post("/refresh")
def refresh() -> Any:
    cache.get_bundle(force_refresh=True)
    return redirect(url_for("dashboard"))


@app.route("/report/<report_no>")
def report_detail(report_no: str) -> str:
    bundle = cache.get_bundle()
    report = bundle.report_lookup.get(report_no)
    if not report:
        abort(404)

    enriched = enrich_report_row(report)
    work_order_no = enriched["work_order_no"]
    detail_rows = bundle.details_by_bm.get(work_order_no, [])
    manhour_rows = bundle.manhours_by_bm.get(work_order_no, [])
    part_rows = bundle.parts_by_bm.get(work_order_no, [])

    total_hours = sum(parse_number(item.get("BMTotal")) for item in manhour_rows)
    total_part_cost = sum(parse_number(item.get("PTotal")) for item in part_rows)
    part_display, part_hint = format_money_display(total_part_cost)

    report_fields = [
        ("เลขที่ใบแจ้งซ่อม", enriched["report_no"]),
        ("เลขที่ใบงานซ่อม", enriched["work_order_no"]),
        ("วันที่แจ้ง", enriched["request_date_display"]),
        ("ผู้แจ้งซ่อม", enriched["requester"]),
        ("ประเภทการแจ้งซ่อม", enriched["repair_type"]),
        ("ระดับความเร่งด่วน", enriched["urgency"]),
        ("เครื่องจักร", enriched["machine"]),
        ("สถานที่ติดตั้ง", enriched["location"]),
        ("หน่วยงานซ่อมบำรุง", enriched["department"]),
        ("สถานะ", enriched["status_text"]),
        ("ผู้รับงานซ่อม", pick_first(report, "ชื่อผู้รับงานซ่อม", "รหัสผู้รับงานซ่อม")),
        ("อนุมัติปิดงานซ่อม", pick_first(report, "อนุมัติปิดงานซ่อม")),
    ]

    return render_template(
        "detail.html",
        report=enriched,
        report_fields=report_fields,
        detail_rows=detail_rows,
        manhour_rows=manhour_rows,
        part_rows=part_rows,
        total_hours=total_hours,
        total_part_cost=total_part_cost,
        part_display=part_display,
        part_hint=part_hint,
        loaded_at=bundle.loaded_at,
    )


if __name__ == "__main__":
    host = os.getenv("FLASK_HOST", "127.0.0.1")
    port = int(os.getenv("FLASK_PORT", "5053"))
    debug = os.getenv("FLASK_DEBUG", "").lower() in ("1", "true", "yes")

    if debug:
        app.run(host=host, port=port, debug=True)
    else:
        from waitress import serve

        print(f"BM Report running on http://{host}:{port}")
        serve(app, host=host, port=port)
