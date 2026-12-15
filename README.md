# Astral Valkyries Backend (FastAPI + SQLite)

ระบบหลังบ้านต้นแบบของเกม Idle Turn-based Gacha RPG โหลดข้อมูลตั้งต้นจาก
`data/characters.json`, `data/skills.json` และ `data/stages.json`
เก็บสถานะผู้เล่นใน SQLite

## รันเซิร์ฟเวอร์

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```

เปิดเอกสาร API อัตโนมัติที่ http://127.0.0.1:8000/docs

## Endpoints

| Method | Path | หน้าที่ |
|---|---|---|
| POST | `/player/register` | สร้างผู้เล่นใหม่พร้อมตัวละครเริ่มต้น 6 ตัว |
| GET | `/player/{player_id}` | โปรไฟล์ สกุลเงิน ตัวละคร ไอเทม และแต้ม PvP |
| POST | `/afk/claim` | รับรางวัล AFK ตามเวลาที่ผ่านไป สูงสุด 12 ชั่วโมง |
| POST | `/character/level-up` | อัปเลเวลโดยหัก Character EXP และ Gold |
| POST | `/character/ascend` | อัปดาวด้วยตัวละครซ้ำหรือเศษธาตุ |
| POST | `/gacha/pull` | สุ่ม 1/10 โรล ตู้ปกติหรือตู้ธาตุ การันตี SSR ทุก 50 โรล |
| POST | `/pvp/set-defense` | ตั้งทีมตั้งรับ 6 ตัว |
| GET | `/pvp/matchmaking?player_id=...` | หาคู่ต่อสู้คะแนนใกล้เคียง |
| POST | `/pvp/battle` | ต่อสู้และอัปเดตแต้ม Elo |
| GET | `/pvp/leaderboard` | ตารางจัดอันดับ |

## กติกาสำคัญ

- AFK คิดจากอัตราดรอปของด่านสูงสุดที่ผ่าน จำกัดสะสม 12 ชั่วโมง
  เศษอัตราอุปกรณ์ที่ยังไม่ครบชิ้นจะสะสมต่อไปรอบหน้า
- เลเวลสูงสุดตามดาว: 3 ดาว = 40, เพิ่มดาวละ +20 จนถึง 8 ดาว = 140
- Ascension ใช้ตัวละครซ้ำ 1–3 ตัวตามขั้นดาว หรือเศษธาตุ 30 ชิ้นต่อตัวซ้ำ
  (`use_shards: true`) และเพิ่มค่าพลังพื้นฐานดาวละ 12%
- กาชาราคา 300 Star Gem ต่อโรล อัตรา SSR 3% / SR 17% / R 80%
  สุ่ม 10 โรลการันตี SR ขึ้นไปอย่างน้อย 1 ตัว ตัวนับ Pity แยกตามตู้
- PvP ใช้คะแนน Elo (K=32) ผลต่อสู้จำลองจากค่าพลังทีมรวม Faction Aura
  ฝั่งเซิร์ฟเวอร์

## ทดสอบ

```bash
python test_main.py
```

หมายเหตุ: นี่คือต้นแบบสำหรับพัฒนา ยังไม่มีระบบยืนยันตัวตนจริง
ก่อนเปิดให้ผู้เล่นจริงต้องเพิ่ม Auth, Rate Limit และการตรวจสอบธุรกรรมฝั่งเซิร์ฟเวอร์
