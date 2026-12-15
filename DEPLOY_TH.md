# วิธี Deploy Astral Valkyries Backend (ทำตามทีละขั้น)

## ทางเลือกที่ 1: Railway (แนะนำ ทดสอบฟรี)
1. สมัคร https://railway.app (ใช้ GitHub หรืออีเมล)
2. กด New Project → Deploy from GitHub repo (อัปโหลดโฟลเดอร์ backend ขึ้น GitHub ก่อน)
   หรือใช้ Railway CLI: `railway login` แล้ว `railway up` ในโฟลเดอร์ backend
3. ในโปรเจกต์ กด + New → Database → PostgreSQL
4. เปิด service ของ API → Variables → เพิ่ม:
   - `DATABASE_URL` = กด Reference เลือก Postgres DATABASE_URL
   - `ADMIN_API_KEY` = รหัสลับของคุณเอง (ยาว ๆ เดายาก) ← นี่คือรหัส GM ของคุณคนเดียว
5. Settings → Networking → Generate Domain จะได้ URL เช่น https://astral-api.up.railway.app
6. เปิดเกม → ⚙️ ตั้งค่า → กรอก Server URL + Admin API Key → กดยืนยัน Admin
   ปุ่ม GM จะปรากฏเฉพาะเครื่องของคุณ

## ทางเลือกที่ 2: Render
1. สมัคร https://render.com
2. New → Blueprint → ชี้ repo ที่มีไฟล์ render.yaml นี้
3. Render จะสร้าง API + PostgreSQL ให้เอง และสุ่ม ADMIN_API_KEY ให้
   (ดูค่าได้ที่ Environment ของ service)
4. เอา URL ที่ได้ไปกรอกในแอปเหมือนข้อ 6 ด้านบน

## หมายเหตุ
- ห้ามแชร์ ADMIN_API_KEY ให้ใคร คนที่มีคีย์นี้เสกของได้
- เศรษฐกิจออนไลน์: ผู้เล่นใหม่ทอง 50,000 เพชร 3,000 EXP 20,000
  แจกเยอะกว่าเกมปกติ แต่ไม่มีทรัพยากรมหาศาล
