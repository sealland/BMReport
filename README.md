# BM Executive Dashboard

Dashboard แบบเบาสำหรับดูรายงานใบแจ้งซ่อมจาก SQL Server โดยอ่านจากตาราง cache:

- `tbl_BRreport_cache`
- `tbl_BRdetail_cache`
- `tbl_BRManHour_cache`
- `tbl_BRPart_cache`

## สิ่งที่มีใน MVP

- หน้า `Dashboard` สำหรับผู้บริหาร
- filter ตามคำค้น, สถานะ, ความเร่งด่วน, ประเภทงาน, หน่วยงาน, ช่วงวันที่
- summary card และ top breakdown
- ตารางรายการใบแจ้งซ่อม พร้อมลิงก์เข้า detail
- หน้า detail แสดงข้อมูลหลัก, รายละเอียดปัญหา, man-hour, และอะไหล่
- ปุ่ม `Refresh Data` เพื่อ reload cache จาก SQL Server

## วิธีรัน

1. ใช้ Python 3.11+ หรือ runtime ที่มี `Flask` และ `pymssql`
2. ติดตั้ง package

```bash
pip install -r requirements.txt
```

3. ตรวจสอบไฟล์ `.env`

```env
ip = 192.168.x.x
user = sa
password = your_password
database = CEO_REPORT
```

4. รันแอป

```bash
python app.py
```

5. เปิด `http://localhost:5053`

สำหรับ development เปิด debug mode ชั่วคราว:

```bash
set FLASK_DEBUG=1
set FLASK_PORT=5000
python app.py
```

## Deploy บน Windows Server + IIS

### สิ่งที่ต้องติดตั้งบน Server

1. **Python 3.11+** (แนะนำ 3.12)
2. **IIS** + **URL Rewrite Module** + **Application Request Routing (ARR)**
3. เปิด **Proxy** ใน ARR: IIS Manager → Server → Application Request Routing Cache → Server Proxy Settings → Enable proxy

### ขั้นตอน

1. Copy โปรเจกต์ไปที่ server เช่น `C:\Apps\BMreport`
2. สร้าง venv และติดตั้ง package

```powershell
cd C:\Apps\BMreport
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

3. สร้างไฟล์ `.env` สำหรับเชื่อม SQL Server
4. รัน backend (Waitress บน port **5053**)

```powershell
.\run_production.ps1
```

หรือตั้งเป็น Windows Service ด้วย [NSSM](https://nssm.cc/):

```powershell
nssm install BMReport "C:\Apps\BMreport\.venv\Scripts\python.exe" "C:\Apps\BMreport\app.py"
nssm set BMReport AppDirectory "C:\Apps\BMreport"
nssm set BMReport AppEnvironmentExtra FLASK_HOST=127.0.0.1 FLASK_PORT=5053 FLASK_DEBUG=0
nssm start BMReport
```

5. สร้าง IIS Site ชี้ physical path ไปที่ `C:\Apps\BMreport` (มี `web.config` อยู่แล้ว)
6. Bind IIS กับ port 80/443 ตามต้องการ — IIS จะ reverse proxy ไป `http://127.0.0.1:5053`

### โครงสร้างการทำงาน

```
Browser → IIS (80/443) → web.config rewrite → Waitress (127.0.0.1:5053) → Flask app
```

### Production settings

| ตัวแปร | ค่า default | หมายเหตุ |
|--------|-------------|----------|
| `FLASK_HOST` | `127.0.0.1` | ฟังเฉพาะ localhost (IIS เป็น front door) |
| `FLASK_PORT` | `5053` | port ของ Waitress |
| `FLASK_DEBUG` | ปิด | ตั้ง `1` เฉพาะตอน dev |

## หมายเหตุ

- แอปโหลดข้อมูลทั้ง 4 ตารางเข้า memory เพื่อให้หน้า dashboard ตอบสนองไวและลดความซับซ้อนในการ deploy
- หากต้องการขึ้น production จริง ควรย้าย secret ออกจาก `.env` ใน repo และรันผ่าน environment variable หรือ secret manager
