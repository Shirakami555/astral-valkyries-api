# Deploy Astral Valkyries Backend to Cloud

## 1. Database (PostgreSQL)
Create a PostgreSQL database on your provider (Neon, Supabase, RDS,
Cloud SQL, ...) and copy its connection string.

## 2. Environment variables
Set these in the cloud provider (see `.env.example`):
`ENVIRONMENT=production`, `DATABASE_URL`, `JWT_SECRET_KEY`
(long random value), `ALLOWED_ORIGINS`, optionally
`RATE_LIMIT_STORAGE_URI=redis://...` when running multiple instances.

## 3. Build and run
```bash
docker build -t astral-valkyries-backend .
docker run -p 8000:8000 --env-file .env astral-valkyries-backend
```
The container runs `alembic upgrade head` before starting uvicorn,
so the schema is created/updated automatically on deploy.

## 4. Verify
```bash
curl https://your-domain.example/health
# {"ok":true,"status":"healthy","environment":"production",...}
```

## 5. Unity client
Create a ServerConfig asset (Assets > Create > Astral Valkyries >
Server Config), set Environment to Cloud Production, enter the HTTPS
URL, and assign it to ApiClient in the Inspector before building.

## Notes
- Terminate HTTPS at the provider/load balancer; the container serves HTTP.
- Rate limits: /gacha/pull, /battle/*, /pvp/battle 30/minute per player;
  /auth/device-login 60/minute.
- New schema changes: `alembic revision -m "describe change"`, edit the
  generated file in alembic/versions/, commit, deploy.
