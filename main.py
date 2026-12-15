"""
Astral Valkyries backend prototype (FastAPI + SQLite).

Loads master data from data/characters.json, data/skills.json and
data/stages.json. Player state is stored in SQLite (game.db by default).

Run:
    pip install -r requirements.txt
    uvicorn main:app --reload --port 8000
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import random
import secrets
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection

from combat import ServerBattle, Unit as CombatUnit

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("GAME_DATA_DIR", BASE_DIR / "data"))
if not (DATA_DIR / "characters.json").exists() and (BASE_DIR / "characters.json").exists():
    DATA_DIR = BASE_DIR  # flat upload layout (GitHub web upload)
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    # Local development fallback; production must set PostgreSQL in .env,
    # e.g. DATABASE_URL=postgresql+psycopg://user:pass@host:5432/astral
    f"sqlite:///{BASE_DIR / 'game.db'}",
)
# Railway/Render hand out postgresql:// (or postgres://) URLs; SQLAlchemy
# would pick the psycopg2 dialect, but only psycopg v3 is installed.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgres://"):]
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgresql://"):]

ENVIRONMENT = os.environ.get("ENVIRONMENT", "development")
JWT_SECRET = os.environ.get(
    "JWT_SECRET_KEY", os.environ.get("JWT_SECRET", "dev-only-change-me"))
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS", "*").split(",") if o.strip()]
if ENVIRONMENT == "production" and JWT_SECRET == "dev-only-change-me":
    raise RuntimeError("JWT_SECRET_KEY must be set in production")
JWT_EXPIRE_SECONDS = int(os.environ.get("JWT_EXPIRE_SECONDS", "604800"))
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
    max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "20")),
) if not DATABASE_URL.startswith("sqlite") else create_engine(
    DATABASE_URL, connect_args={"check_same_thread": False})


def load_json(name: str) -> dict:
    with open(DATA_DIR / name, encoding="utf-8") as f:
        return json.load(f)


CHARACTERS: dict[str, dict] = {c["id"]: c for c in load_json("characters.json")["characters"]}
SKILLS: dict[str, dict] = {s["id"]: s for s in load_json("skills.json")["skills"]}
STAGES: list[dict] = load_json("stages.json")["stages"]
STAGE_BY_ID: dict[str, dict] = {s["id"]: s for s in STAGES}

AFK_CAP_HOURS = 12
GACHA_COST_SINGLE = 300
GACHA_RATES = {"SSR": 0.03, "SR": 0.17, "R": 0.80}
SSR_PITY = 50
RARITY_BASE_STARS = {"R": 3, "SR": 4, "SSR": 5}
MAX_STARS = 8
ELEMENTS = {"fire", "water", "wind", "light", "dark"}

app = FastAPI(title="Astral Valkyries Backend", version="0.1.0")


def rate_limit_key(request: Request) -> str:
    """Per-player limit key from the JWT subject, else client IP."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            payload = auth[7:].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(
                payload + "=" * (-len(payload) % 4)))
            if claims.get("sub"):
                return f"player:{claims['sub']}"
        except Exception:
            pass
    return get_remote_address(request)


limiter = Limiter(key_func=rate_limit_key,
                  storage_uri=os.environ.get("RATE_LIMIT_STORAGE_URI", "memory://"))
app.state.limiter = limiter

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)


def error_response(status: int, code: str, message: str) -> JSONResponse:
    # Standard error envelope; "detail" kept for Unity client compatibility.
    return JSONResponse(status_code=status, content={
        "error": {"code": code, "message": message, "status": status},
        "detail": message,
    })


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return error_response(exc.status_code, f"http_{exc.status_code}",
                          str(exc.detail))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request,
                                       exc: RequestValidationError):
    return error_response(422, "validation_error", str(exc.errors()[0]["msg"])
                          if exc.errors() else "invalid request")


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return error_response(429, "rate_limited",
                          "too many requests, please slow down")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    if ENVIRONMENT != "production":
        raise exc
    return error_response(500, "internal_error", "internal server error")


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

class RowProxy:
    """Dict-like row access compatible with the previous RowProxy usage."""

    def __init__(self, mapping):
        self._mapping = dict(mapping)

    def __getitem__(self, key):
        return self._mapping[key]

    def keys(self):
        return self._mapping.keys()


class ResultProxy:
    def __init__(self, result):
        self._result = result
        self.rowcount = result.rowcount

    def fetchone(self):
        row = self._result.mappings().fetchone()
        return RowProxy(row) if row is not None else None

    def fetchall(self):
        return [RowProxy(row) for row in self._result.mappings().fetchall()]


class DbAdapter:
    """Thin SQLAlchemy adapter translating ? placeholders and SQLite-isms
    so the same endpoint code runs on PostgreSQL and local SQLite."""

    def __init__(self, conn: Connection):
        self.conn = conn
        self.dialect = conn.dialect.name

    def execute(self, sql: str, params: tuple = ()) -> ResultProxy:
        sql = sql.strip()
        if sql.upper().startswith("PRAGMA"):
            return ResultProxy(self.conn.execute(text("SELECT 1 AS ok")))
        if "INSERT OR IGNORE INTO" in sql:
            sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO")
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        named = {}
        parts = sql.split("?")
        if len(parts) > 1:
            rebuilt = parts[0]
            for i, part in enumerate(parts[1:]):
                rebuilt += f":p{i}" + part
                named[f"p{i}"] = params[i]
            sql = rebuilt
        return ResultProxy(self.conn.execute(text(sql), named))

    def executescript(self, script: str) -> None:
        for statement in script.split(";"):
            statement = statement.strip()
            if not statement:
                continue
            if self.dialect == "postgresql":
                statement = statement.replace(
                    "INTEGER PRIMARY KEY AUTOINCREMENT",
                    "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
            self.conn.execute(text(statement))


@contextmanager
def db() -> Iterator[DbAdapter]:
    with engine.begin() as conn:
        yield DbAdapter(conn)


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS players (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                gold INTEGER NOT NULL DEFAULT 0,
                star_gem INTEGER NOT NULL DEFAULT 0,
                character_exp INTEGER NOT NULL DEFAULT 0,
                player_exp INTEGER NOT NULL DEFAULT 0,
                stamina INTEGER NOT NULL DEFAULT 120,
                highest_stage_id TEXT,
                last_afk_claim_at REAL NOT NULL,
                afk_equipment_remainder REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS player_characters (
                instance_id TEXT PRIMARY KEY,
                player_id TEXT NOT NULL REFERENCES players(id),
                character_id TEXT NOT NULL,
                level INTEGER NOT NULL DEFAULT 1,
                stars INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS player_items (
                player_id TEXT NOT NULL REFERENCES players(id),
                item_id TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (player_id, item_id)
            );
            CREATE TABLE IF NOT EXISTS gacha_pity (
                player_id TEXT NOT NULL REFERENCES players(id),
                banner_key TEXT NOT NULL,
                pulls_since_ssr INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (player_id, banner_key)
            );
            CREATE TABLE IF NOT EXISTS pvp_defense (
                player_id TEXT PRIMARY KEY REFERENCES players(id),
                team_json TEXT NOT NULL,
                team_power REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pvp_ratings (
                player_id TEXT PRIMARY KEY REFERENCES players(id),
                rating INTEGER NOT NULL DEFAULT 1000,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS resonance_slots (
                player_id TEXT NOT NULL REFERENCES players(id),
                slot_index INTEGER NOT NULL,
                instance_id TEXT NOT NULL,
                assigned_at REAL NOT NULL,
                PRIMARY KEY (player_id, slot_index),
                UNIQUE (player_id, instance_id)
            );
            CREATE TABLE IF NOT EXISTS equipment_master (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                slot TEXT NOT NULL,
                rarity TEXT NOT NULL,
                set_id TEXT NOT NULL,
                base_hp INTEGER NOT NULL DEFAULT 0,
                base_atk INTEGER NOT NULL DEFAULT 0,
                base_def INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS player_equipment (
                instance_id TEXT PRIMARY KEY,
                player_id TEXT NOT NULL REFERENCES players(id),
                equipment_id TEXT NOT NULL REFERENCES equipment_master(id),
                enhance_level INTEGER NOT NULL DEFAULT 0,
                equipped_instance_id TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tower_floors (
                floor INTEGER PRIMARY KEY,
                enemy_power INTEGER NOT NULL,
                reward_gold INTEGER NOT NULL,
                reward_character_exp INTEGER NOT NULL,
                reward_star_gem INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS player_tower (
                player_id TEXT PRIMARY KEY REFERENCES players(id),
                highest_floor INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS daily_logins (
                player_id TEXT NOT NULL REFERENCES players(id),
                login_date TEXT NOT NULL,
                day_index INTEGER NOT NULL,
                claimed_at REAL NOT NULL,
                PRIMARY KEY (player_id, login_date)
            );
            CREATE TABLE IF NOT EXISTS player_quests (
                player_id TEXT NOT NULL REFERENCES players(id),
                quest_date TEXT NOT NULL,
                quest_id TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                claimed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (player_id, quest_date, quest_id)
            );
            CREATE TABLE IF NOT EXISTS gacha_banners (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                featured_char_id TEXT NOT NULL,
                start_time REAL NOT NULL,
                end_time REAL NOT NULL,
                image_url TEXT
            );
            CREATE TABLE IF NOT EXISTS telemetry_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id TEXT NOT NULL,
                event_name TEXT NOT NULL,
                properties_json TEXT NOT NULL DEFAULT '{}',
                app_version TEXT,
                platform TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feedback_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'bug',
                message TEXT NOT NULL,
                device_info TEXT,
                app_version TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS redeem_codes (
                code TEXT PRIMARY KEY,
                rewards_json TEXT NOT NULL,
                max_uses INTEGER,
                uses INTEGER NOT NULL DEFAULT 0,
                expires_at REAL
            );
            CREATE TABLE IF NOT EXISTS code_redemptions (
                player_id TEXT NOT NULL,
                code TEXT NOT NULL,
                redeemed_at REAL NOT NULL,
                PRIMARY KEY (player_id, code)
            );
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )
        columns = {c["name"] for c in inspect(conn.conn).get_columns("players")}
        for column, ddl in (
            ("stamina", "ALTER TABLE players ADD COLUMN stamina INTEGER NOT NULL DEFAULT 120"),
            ("device_id", "ALTER TABLE players ADD COLUMN device_id TEXT"),
            ("email", "ALTER TABLE players ADD COLUMN email TEXT"),
            ("password_hash", "ALTER TABLE players ADD COLUMN password_hash TEXT"),
        ):
            if column not in columns:
                conn.execute(ddl)
        seed_meta_game(conn)
        seed_liveops(conn)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


def log_ledger(conn: DbAdapter, player_id: str, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO ledger (player_id, kind, detail_json, created_at) VALUES (?, ?, ?, ?)",
        (player_id, kind, json.dumps(detail, ensure_ascii=False), time.time()),
    )


def get_player(conn: DbAdapter, player_id: str) -> RowProxy:
    row = conn.execute("SELECT * FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "player not found")
    return row


def add_item(conn: DbAdapter, player_id: str, item_id: str, quantity: int) -> None:
    if quantity < 0 and item_quantity(conn, player_id, item_id) < -quantity:
        raise HTTPException(400, f"not enough {item_id} (need {-quantity})")
    conn.execute(
        """
        INSERT INTO player_items (player_id, item_id, quantity) VALUES (?, ?, ?)
        ON CONFLICT(player_id, item_id)
        DO UPDATE SET quantity = quantity + excluded.quantity
        """,
        (player_id, item_id, quantity),
    )


def safe_amount(value) -> int:
    """Clamp any currency/reward amount to a finite non-negative int."""
    try:
        amount = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if amount != amount or amount in (float("inf"), float("-inf")):
        return 0
    return max(0, amount)


def spend(conn: DbAdapter, player_id: str, column: str, amount: int) -> None:
    """Atomically deduct a currency; never goes negative, even under
    concurrent requests. Raises 400 when the balance is insufficient."""
    amount = safe_amount(amount)
    if amount == 0:
        return
    assert column in ("gold", "star_gem", "character_exp", "stamina")
    result = conn.execute(
        f"UPDATE players SET {column} = {column} - ? "
        f"WHERE id = ? AND {column} >= ?",
        (amount, player_id, amount),
    )
    if result.rowcount == 0:
        raise HTTPException(400, f"not enough {column} (need {amount})")


def item_quantity(conn: DbAdapter, player_id: str, item_id: str) -> int:
    row = conn.execute(
        "SELECT quantity FROM player_items WHERE player_id = ? AND item_id = ?",
        (player_id, item_id),
    ).fetchone()
    return row["quantity"] if row else 0


def grant_character(conn: DbAdapter, player_id: str, character_id: str) -> str:
    instance_id = uuid.uuid4().hex
    stars = RARITY_BASE_STARS[CHARACTERS[character_id]["rarity"]]
    conn.execute(
        "INSERT INTO player_characters VALUES (?, ?, ?, 1, ?, ?)",
        (instance_id, player_id, character_id, stars, time.time()),
    )
    return instance_id


def level_cap(stars: int) -> int:
    return 40 + (stars - 3) * 20


def character_power(character_id: str, level: int, stars: int) -> float:
    data = CHARACTERS[character_id]
    base, growth = data["baseStats"], data["growthPerLevel"]
    steps = level - 1
    star_multiplier = 1 + (stars - RARITY_BASE_STARS[data["rarity"]]) * 0.12
    hp = (base["hp"] + growth["hp"] * steps) * star_multiplier
    atk = (base["atk"] + growth["atk"] * steps) * star_multiplier
    defense = (base["def"] + growth["def"] * steps) * star_multiplier
    return (
        hp * 0.12
        + atk * 4.0
        + defense * 2.5
        + base["spd"] * 8.0
        + base["critRate"] * 600
        + base["critDmg"] * 350
    )


def serialize_instance(row: RowProxy) -> dict:
    data = CHARACTERS[row["character_id"]]
    return {
        "instanceId": row["instance_id"],
        "characterId": row["character_id"],
        "name": data["name"],
        "rarity": data["rarity"],
        "element": data["element"],
        "role": data["role"],
        "level": row["level"],
        "stars": row["stars"],
        "levelCap": level_cap(row["stars"]),
        "power": round(character_power(row["character_id"], row["level"], row["stars"])),
    }


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class PlayerRequest(BaseModel):
    player_id: str


class LevelUpRequest(PlayerRequest):
    instance_id: str
    levels: int = Field(default=1, ge=1, le=50)


class AscendRequest(PlayerRequest):
    instance_id: str
    use_shards: bool = False


class GachaPullRequest(PlayerRequest):
    banner: str = "standard"  # standard | elemental | rate-up banner id
    element: Optional[str] = None
    count: Literal[1, 10] = 1


class SetDefenseRequest(PlayerRequest):
    instance_ids: list[str] = Field(min_length=6, max_length=6)


class StageCompleteRequest(PlayerRequest):
    stage_id: str
    victory: bool = True


class PvpBattleRequest(PlayerRequest):
    opponent_id: str
    instance_ids: list[str] = Field(min_length=6, max_length=6)


# --------------------------------------------------------------------------
# Player bootstrap / master data
# --------------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
    return {
        "ok": database_ok,
        "status": "healthy" if database_ok else "degraded",
        "environment": ENVIRONMENT,
        "characters": len(CHARACTERS),
        "skills": len(SKILLS),
        "stages": len(STAGES),
        "database": engine.dialect.name,
    }


@app.post("/player/register")
def register(req: RegisterRequest) -> dict:
    player_id = uuid.uuid4().hex
    now = time.time()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO players
                (id, name, gold, star_gem, character_exp, highest_stage_id,
                 last_afk_claim_at, created_at)
            VALUES (?, ?, 50000, 3000, 20000, ?, ?, ?)
            """,
            (player_id, req.name, STAGES[0]["id"], now - 3600, now),
        )
        conn.execute("INSERT INTO pvp_ratings (player_id) VALUES (?)", (player_id,))
        starters = ["AV001", "AV002", "AV003", "AV004", "AV005", "AV006"]
        instances = [grant_character(conn, player_id, cid) for cid in starters]
        log_ledger(conn, player_id, "register", {"name": req.name})
    return {"playerId": player_id, "starterInstanceIds": instances}


@app.get("/player/{player_id}")
def player_profile(player_id: str) -> dict:
    with db() as conn:
        player = get_player(conn, player_id)
        characters = conn.execute(
            "SELECT * FROM player_characters WHERE player_id = ? ORDER BY created_at",
            (player_id,),
        ).fetchall()
        items = conn.execute(
            "SELECT item_id, quantity FROM player_items WHERE player_id = ? AND quantity > 0",
            (player_id,),
        ).fetchall()
        rating = conn.execute(
            "SELECT * FROM pvp_ratings WHERE player_id = ?", (player_id,)
        ).fetchone()
    return {
        "playerId": player_id,
        "name": player["name"],
        "gold": player["gold"],
        "starGem": player["star_gem"],
        "characterExp": player["character_exp"],
        "playerExp": player["player_exp"],
        "stamina": player["stamina"],
        "highestStageId": player["highest_stage_id"],
        "characters": [serialize_instance(c) for c in characters],
        "items": {row["item_id"]: row["quantity"] for row in items},
        "pvp": dict(rating) if rating else None,
    }


# --------------------------------------------------------------------------
# 1. AFK rewards
# --------------------------------------------------------------------------

@app.post("/afk/claim")
def claim_afk(req: PlayerRequest) -> dict:
    now = time.time()
    with db() as conn:
        player = get_player(conn, player_id := req.player_id)
        stage = STAGE_BY_ID.get(player["highest_stage_id"]) or STAGES[0]
        rates = stage["afkRewardsPerHour"]

        elapsed_hours = max(0.0, (now - player["last_afk_claim_at"]) / 3600)
        capped_hours = min(elapsed_hours, AFK_CAP_HOURS)

        gold = int(rates["gold"] * capped_hours)
        character_exp = int(rates["characterExp"] * capped_hours)
        player_exp = int(rates["playerExp"] * capped_hours)

        equipment_total = (
            rates["equipmentRollsPerHour"] * capped_hours
            + player["afk_equipment_remainder"]
        )
        equipment_count = int(equipment_total)
        remainder = equipment_total - equipment_count

        equipment = []
        for _ in range(equipment_count):
            slot = random.choice(["weapon", "armor", "helmet", "boots"])
            rarity_roll = random.random()
            rarity = "epic" if rarity_roll < 0.05 else "rare" if rarity_roll < 0.30 else "common"
            item_id = f"equipment_{slot}_{rarity}"
            add_item(conn, player_id, item_id, 1)
            equipment_instance_id = grant_equipment(conn, player_id, slot, rarity)
            equipment.append({"itemId": item_id, "slot": slot, "rarity": rarity,
                              "equipmentInstanceId": equipment_instance_id})

        conn.execute(
            """
            UPDATE players
            SET gold = gold + ?, character_exp = character_exp + ?,
                player_exp = player_exp + ?, last_afk_claim_at = ?,
                afk_equipment_remainder = ?
            WHERE id = ?
            """,
            (gold, character_exp, player_exp, now, remainder, player_id),
        )
        add_quest_progress(conn, player_id, "afk")
        log_ledger(conn, player_id, "afk_claim", {
            "stageId": stage["id"], "hours": capped_hours,
            "gold": gold, "characterExp": character_exp,
            "equipment": len(equipment),
        })

    return {
        "stageId": stage["id"],
        "elapsedHours": round(elapsed_hours, 3),
        "claimedHours": round(capped_hours, 3),
        "capHours": AFK_CAP_HOURS,
        "rewards": {
            "gold": gold,
            "characterExp": character_exp,
            "playerExp": player_exp,
            "equipment": equipment,
        },
    }


# --------------------------------------------------------------------------
# 2. Level up and ascension
# --------------------------------------------------------------------------

def get_owned_instance(conn: DbAdapter, player_id: str,
                       instance_id: str) -> RowProxy:
    row = conn.execute(
        "SELECT * FROM player_characters WHERE instance_id = ? AND player_id = ?",
        (instance_id, player_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "character instance not found")
    return row


@app.post("/character/level-up")
def level_up(req: LevelUpRequest) -> dict:
    with db() as conn:
        player = get_player(conn, req.player_id)
        instance = get_owned_instance(conn, req.player_id, req.instance_id)
        cap = level_cap(instance["stars"])
        target_level = min(cap, instance["level"] + req.levels)
        if target_level == instance["level"]:
            raise HTTPException(400, "character is already at level cap; ascend first")

        levels_gained = target_level - instance["level"]
        exp_cost = sum(100 * level for level in range(instance["level"], target_level))
        gold_cost = sum(50 * level for level in range(instance["level"], target_level))

        if player["character_exp"] < exp_cost:
            raise HTTPException(400, f"not enough character EXP (need {exp_cost})")
        if player["gold"] < gold_cost:
            raise HTTPException(400, f"not enough gold (need {gold_cost})")

        spend(conn, req.player_id, "character_exp", exp_cost)
        spend(conn, req.player_id, "gold", gold_cost)
        conn.execute(
            "UPDATE player_characters SET level = ? WHERE instance_id = ?",
            (target_level, req.instance_id),
        )
        updated = get_owned_instance(conn, req.player_id, req.instance_id)
        log_ledger(conn, req.player_id, "level_up", {
            "instanceId": req.instance_id, "from": instance["level"],
            "to": target_level, "expCost": exp_cost, "goldCost": gold_cost,
        })

    return {
        "character": serialize_instance(updated),
        "levelsGained": levels_gained,
        "expCost": exp_cost,
        "goldCost": gold_cost,
    }


@app.post("/character/ascend")
def ascend(req: AscendRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        instance = get_owned_instance(conn, req.player_id, req.instance_id)
        if instance["stars"] >= MAX_STARS:
            raise HTTPException(400, "character is already at max stars")

        data = CHARACTERS[instance["character_id"]]
        # Cost grows with current stars: 1, 1, 2, 2, 3 copies/shard sets.
        copies_needed = max(1, (instance["stars"] - 3) // 2 + 1)
        consumed: list[str] = []

        if req.use_shards:
            shard_id = f"element_shard_{data['element']}"
            shards_needed = copies_needed * 30
            if item_quantity(conn, req.player_id, shard_id) < shards_needed:
                raise HTTPException(400, f"not enough {shard_id} (need {shards_needed})")
            add_item(conn, req.player_id, shard_id, -shards_needed)
            consumed.append(f"{shard_id} x{shards_needed}")
        else:
            duplicates = conn.execute(
                """
                SELECT instance_id FROM player_characters
                WHERE player_id = ? AND character_id = ? AND instance_id != ?
                ORDER BY level ASC, created_at ASC LIMIT ?
                """,
                (req.player_id, instance["character_id"], req.instance_id, copies_needed),
            ).fetchall()
            if len(duplicates) < copies_needed:
                raise HTTPException(
                    400,
                    f"need {copies_needed} duplicate copies of {data['name']} "
                    f"(have {len(duplicates)}), or set use_shards=true",
                )
            for duplicate in duplicates:
                conn.execute(
                    "DELETE FROM player_characters WHERE instance_id = ?",
                    (duplicate["instance_id"],),
                )
                consumed.append(duplicate["instance_id"])

        new_stars = instance["stars"] + 1
        conn.execute(
            "UPDATE player_characters SET stars = ? WHERE instance_id = ?",
            (new_stars, req.instance_id),
        )
        updated = get_owned_instance(conn, req.player_id, req.instance_id)
        log_ledger(conn, req.player_id, "ascend", {
            "instanceId": req.instance_id, "stars": new_stars, "consumed": consumed,
        })

    return {
        "character": serialize_instance(updated),
        "consumed": consumed,
        "newLevelCap": level_cap(new_stars),
        "statMultiplierBonus": "base stats +12% per ascension star",
    }


# --------------------------------------------------------------------------
# 3. Gacha
# --------------------------------------------------------------------------

def roll_rarity(pity: int) -> str:
    if pity + 1 >= SSR_PITY:
        return "SSR"
    roll = random.random()
    if roll < GACHA_RATES["SSR"]:
        return "SSR"
    if roll < GACHA_RATES["SSR"] + GACHA_RATES["SR"]:
        return "SR"
    return "R"


def pick_character(rarity: str, element: Optional[str]) -> dict:
    pool = [c for c in CHARACTERS.values() if c["rarity"] == rarity]
    if element:
        elemental = [c for c in pool if c["element"] == element]
        if elemental:
            pool = elemental
        else:
            # Element has no character of this rarity yet; fall back to
            # any rarity within the element so the banner stays on-element.
            pool = [c for c in CHARACTERS.values() if c["element"] == element]
    return random.choice(pool)


@app.post("/gacha/pull")
@limiter.limit("30/minute")
def gacha_pull(request: Request, req: GachaPullRequest) -> dict:
    featured_char_id = None
    if req.banner not in ("standard", "elemental"):
        with db() as conn:
            banner_row = conn.execute(
                """
                SELECT * FROM gacha_banners
                WHERE id = ? AND start_time <= ? AND end_time >= ?
                """,
                (req.banner, time.time(), time.time()),
            ).fetchone()
        if banner_row is None:
            raise HTTPException(400, "banner is not active")
        featured_char_id = banner_row["featured_char_id"]
        banner_key = f"rateup:{req.banner}"
        element = None
    elif req.banner == "elemental":
        if req.element not in ELEMENTS:
            raise HTTPException(400, "elemental banner requires a valid element")
        banner_key = f"elemental:{req.element}"
        element = req.element
    else:
        banner_key = "standard"
        element = None

    cost = GACHA_COST_SINGLE * req.count
    with db() as conn:
        player = get_player(conn, req.player_id)
        if player["star_gem"] < cost:
            raise HTTPException(400, f"not enough star gems (need {cost})")

        pity_row = conn.execute(
            "SELECT pulls_since_ssr FROM gacha_pity WHERE player_id = ? AND banner_key = ?",
            (req.player_id, banner_key),
        ).fetchone()
        pity = pity_row["pulls_since_ssr"] if pity_row else 0

        rarities = []
        for _ in range(req.count):
            rarity = roll_rarity(pity)
            rarities.append(rarity)
            pity = 0 if rarity == "SSR" else pity + 1
        # 10-pull guarantees at least one SR or better.
        if req.count == 10 and all(r == "R" for r in rarities):
            rarities[-1] = "SR"

        results = []
        for rarity in rarities:
            if (featured_char_id and rarity == "SSR"
                    and random.random() < 0.5):
                character = CHARACTERS[featured_char_id]
            else:
                character = pick_character(rarity, element)
            instance_id = grant_character(conn, req.player_id, character["id"])
            results.append({
                "instanceId": instance_id,
                "characterId": character["id"],
                "name": character["name"],
                "rarity": character["rarity"],
                "element": character["element"],
                "role": character["role"],
            })

        spend(conn, req.player_id, "star_gem", cost)
        conn.execute(
            """
            INSERT INTO gacha_pity (player_id, banner_key, pulls_since_ssr)
            VALUES (?, ?, ?)
            ON CONFLICT(player_id, banner_key)
            DO UPDATE SET pulls_since_ssr = excluded.pulls_since_ssr
            """,
            (req.player_id, banner_key, pity),
        )
        add_quest_progress(conn, req.player_id, "gacha", req.count)
        log_ledger(conn, req.player_id, "gacha_pull", {
            "banner": banner_key, "count": req.count, "cost": cost,
            "results": [r["characterId"] for r in results],
        })

    return {
        "banner": banner_key,
        "cost": cost,
        "results": results,
        "pity": {"pullsSinceSsr": pity, "ssrGuaranteedWithin": SSR_PITY - pity},
    }



# --------------------------------------------------------------------------
# Campaign stage completion
# --------------------------------------------------------------------------

@app.post("/stage/complete")
def complete_stage(req: StageCompleteRequest) -> dict:
    stage = STAGE_BY_ID.get(req.stage_id)
    if stage is None:
        raise HTTPException(404, "stage not found")
    with db() as conn:
        player = get_player(conn, req.player_id)
        if not req.victory:
            return {"victory": False, "stageId": req.stage_id, "rewards": {}}
        if player["stamina"] < stage["staminaCost"]:
            raise HTTPException(400, "not enough stamina")

        stage_index = STAGES.index(stage)
        highest_index = next(
            (i for i, s in enumerate(STAGES)
             if s["id"] == player["highest_stage_id"]), -1)
        first_clear = stage_index > highest_index
        rewards = stage["firstClearRewards"] if first_clear else stage["repeatRewards"]

        gold = rewards.get("gold", 0)
        character_exp = rewards.get("characterExp", 0)
        star_gem = rewards.get("starGem", 0)
        for item in rewards.get("items", []):
            add_item(conn, req.player_id, item["itemId"], item["quantity"])

        new_highest = stage["id"] if first_clear else player["highest_stage_id"]
        conn.execute(
            """
            UPDATE players
            SET stamina = stamina - ?, gold = gold + ?,
                character_exp = character_exp + ?, star_gem = star_gem + ?,
                highest_stage_id = ?
            WHERE id = ?
            """,
            (stage["staminaCost"], gold, character_exp, star_gem,
             new_highest, req.player_id),
        )
        add_quest_progress(conn, req.player_id, "stage")
        log_ledger(conn, req.player_id, "stage_complete", {
            "stageId": req.stage_id, "firstClear": first_clear,
            "gold": gold, "characterExp": character_exp,
        })
    return {
        "victory": True,
        "stageId": req.stage_id,
        "firstClear": first_clear,
        "staminaCost": stage["staminaCost"],
        "highestStageId": new_highest,
        "rewards": rewards,
    }


# --------------------------------------------------------------------------
# 4. PvP: defense team, matchmaking, battle, leaderboard
# --------------------------------------------------------------------------

def validate_team(conn: DbAdapter, player_id: str,
                  instance_ids: list[str]) -> list[RowProxy]:
    if len(set(instance_ids)) != 6:
        raise HTTPException(400, "team must contain 6 unique characters")
    rows = []
    for instance_id in instance_ids:
        rows.append(get_owned_instance(conn, player_id, instance_id))
    return rows


def team_power(rows: list[RowProxy]) -> float:
    power = sum(
        character_power(r["character_id"], r["level"], r["stars"]) for r in rows
    )
    counts: dict[str, int] = {}
    for row in rows:
        element = CHARACTERS[row["character_id"]]["element"]
        counts[element] = counts.get(element, 0) + 1
    aura_atk = {2: 0.05, 3: 0.08, 4: 0.11, 5: 0.14, 6: 0.18}
    bonus = min(0.22, sum(aura_atk.get(count, 0) for count in counts.values()))
    return power * (1 + bonus)


@app.post("/pvp/set-defense")
def set_defense(req: SetDefenseRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        rows = validate_team(conn, req.player_id, req.instance_ids)
        power = team_power(rows)
        conn.execute(
            """
            INSERT INTO pvp_defense (player_id, team_json, team_power, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(player_id) DO UPDATE SET
                team_json = excluded.team_json,
                team_power = excluded.team_power,
                updated_at = excluded.updated_at
            """,
            (req.player_id, json.dumps(req.instance_ids), power, time.time()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO pvp_ratings (player_id) VALUES (?)",
            (req.player_id,),
        )
    return {"playerId": req.player_id, "teamPower": round(power), "slots": 6}


@app.get("/pvp/matchmaking")
def matchmaking(player_id: str = Query(...), limit: int = Query(5, ge=1, le=20)) -> dict:
    with db() as conn:
        get_player(conn, player_id)
        own = conn.execute(
            "SELECT rating FROM pvp_ratings WHERE player_id = ?", (player_id,)
        ).fetchone()
        own_rating = own["rating"] if own else 1000

        candidates = []
        for window in (200, 400, 800, 100000):
            candidates = conn.execute(
                """
                SELECT p.id, p.name, r.rating, r.wins, r.losses, d.team_power
                FROM pvp_defense d
                JOIN players p ON p.id = d.player_id
                JOIN pvp_ratings r ON r.player_id = d.player_id
                WHERE d.player_id != ? AND ABS(r.rating - ?) <= ?
                ORDER BY ABS(r.rating - ?) ASC
                LIMIT ?
                """,
                (player_id, own_rating, window, own_rating, limit),
            ).fetchall()
            if candidates:
                break

    opponents = [dict(row) for row in candidates]
    random.shuffle(opponents)
    return {"playerRating": own_rating, "opponents": opponents}


@app.post("/pvp/battle")
@limiter.limit("30/minute")
def pvp_battle(request: Request, req: PvpBattleRequest) -> dict:
    if req.opponent_id == req.player_id:
        raise HTTPException(400, "cannot battle yourself")

    with db() as conn:
        get_player(conn, req.player_id)
        get_player(conn, req.opponent_id)
        attack_rows = validate_team(conn, req.player_id, req.instance_ids)
        defense = conn.execute(
            "SELECT * FROM pvp_defense WHERE player_id = ?", (req.opponent_id,)
        ).fetchone()
        if defense is None:
            raise HTTPException(400, "opponent has no defense team")

        attacker_power = team_power(attack_rows)
        defender_power = defense["team_power"]

        # Server-authoritative 6v6 simulation with real team stats.
        player_team = build_player_team(conn, req.player_id, req.instance_ids)
        enemy_team = build_defense_team(conn, req.opponent_id)
        outcome = ServerBattle(player_team, enemy_team, SKILLS_BY_CHARACTER).run()
        victory = outcome["victory"]
        win_probability = 1.0 if victory else 0.0

        ratings = {}
        for pid in (req.player_id, req.opponent_id):
            conn.execute(
                "INSERT OR IGNORE INTO pvp_ratings (player_id) VALUES (?)", (pid,)
            )
            ratings[pid] = conn.execute(
                "SELECT rating FROM pvp_ratings WHERE player_id = ?", (pid,)
            ).fetchone()["rating"]

        expected = 1 / (1 + 10 ** ((ratings[req.opponent_id] - ratings[req.player_id]) / 400))
        delta = round(32 * ((1 if victory else 0) - expected))
        new_attacker = ratings[req.player_id] + delta
        new_defender = ratings[req.opponent_id] - delta

        conn.execute(
            """
            UPDATE pvp_ratings
            SET rating = ?, wins = wins + ?, losses = losses + ?
            WHERE player_id = ?
            """,
            (new_attacker, 1 if victory else 0, 0 if victory else 1, req.player_id),
        )
        conn.execute(
            """
            UPDATE pvp_ratings
            SET rating = ?, wins = wins + ?, losses = losses + ?
            WHERE player_id = ?
            """,
            (new_defender, 0 if victory else 1, 1 if victory else 0, req.opponent_id),
        )
        add_quest_progress(conn, req.player_id, "arena")
        log_ledger(conn, req.player_id, "pvp_battle", {
            "opponentId": req.opponent_id, "victory": victory,
            "ratingDelta": delta,
        })

    return {
        "victory": victory,
        "attackerPower": round(attacker_power),
        "defenderPower": round(defender_power),
        "winProbability": round(win_probability, 3),
        "ratingDelta": delta,
        "newRating": new_attacker,
        "opponentNewRating": new_defender,
        "turns": outcome["turns"],
        "playerTeam": outcome["playerTeam"],
        "enemyTeam": outcome["enemyTeam"],
        "battle_log": outcome["battle_log"],
    }


@app.get("/pvp/leaderboard")
def leaderboard(limit: int = Query(20, ge=1, le=100)) -> dict:
    with db() as conn:
        rows = conn.execute(
            """
            SELECT p.id AS player_id, p.name, r.rating, r.wins, r.losses
            FROM pvp_ratings r JOIN players p ON p.id = r.player_id
            ORDER BY r.rating DESC, r.wins DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return {"leaderboard": [dict(row) for row in rows]}


# --------------------------------------------------------------------------
# Meta-game: Resonance Crystal, Equipment, Endless Tower
# --------------------------------------------------------------------------

RESONANCE_SLOTS = 10
EQUIPMENT_SLOTS = ("weapon", "armor", "helmet", "boots")
EQUIPMENT_RARITIES = {
    "common": 1.0, "rare": 1.6, "epic": 2.5, "legendary": 4.0,
}
EQUIPMENT_SETS = {
    "solar": {"name": "Solar Forge", "bonus2": "atkPercent+8%", "bonus4": "critRate+10%"},
    "tide": {"name": "Tide Guardian", "bonus2": "hpPercent+10%", "bonus4": "defPercent+12%"},
    "gale": {"name": "Gale Runner", "bonus2": "spd+8", "bonus4": "energyGain+15%"},
    "eclipse": {"name": "Eclipse Veil", "bonus2": "critDmg+15%", "bonus4": "damageBonus+10%"},
}
SLOT_BASE_STATS = {
    "weapon": {"hp": 0, "atk": 120, "def": 0},
    "armor": {"hp": 900, "atk": 0, "def": 60},
    "helmet": {"hp": 600, "atk": 40, "def": 30},
    "boots": {"hp": 400, "atk": 0, "def": 40},
}
MAX_ENHANCE_LEVEL = 20


def seed_liveops(conn: DbAdapter) -> None:
    now = time.time()
    featured = "AV016" if "AV016" in CHARACTERS else next(
        (c["id"] for c in CHARACTERS.values() if c["rarity"] in ("UR", "SSR")),
        next(iter(CHARACTERS)))
    conn.execute(
        """
        INSERT OR IGNORE INTO gacha_banners
            (id, name, featured_char_id, start_time, end_time, image_url)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("rateup-launch", "ตู้เรตอัปเปิดตัว: จักรพรรดินีแห่งวงแหวนดาว",
         featured, now - 86400, now + 14 * 86400,
         "https://cdn.example.com/banners/rateup-launch.png"),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO redeem_codes
            (code, rewards_json, max_uses, uses, expires_at)
        VALUES (?, ?, ?, 0, ?)
        """,
        ("ASTRALBETA",
         json.dumps({"gold": 50000, "starGem": 1000,
                     "characterExp": 20000}),
         None, now + 90 * 86400),
    )


def seed_meta_game(conn: DbAdapter) -> None:
    for slot in EQUIPMENT_SLOTS:
        for rarity, multiplier in EQUIPMENT_RARITIES.items():
            for set_id, set_info in EQUIPMENT_SETS.items():
                base = SLOT_BASE_STATS[slot]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO equipment_master
                        (id, name, slot, rarity, set_id, base_hp, base_atk, base_def)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"eq_{slot}_{rarity}_{set_id}",
                        f"{set_info['name']} {slot.title()}",
                        slot, rarity, set_id,
                        round(base["hp"] * multiplier),
                        round(base["atk"] * multiplier),
                        round(base["def"] * multiplier),
                    ),
                )
    for floor in range(1, 101):
        enemy_power = round(8000 * (1.075 ** (floor - 1)))
        gold = 1000 + floor * 250
        character_exp = 800 + floor * 200
        star_gem = 0
        if floor % 10 == 0:
            star_gem = 300 + floor * 5
            gold *= 3
        elif floor % 5 == 0:
            star_gem = 100 + floor * 2
            gold *= 2
        conn.execute(
            """
            INSERT OR IGNORE INTO tower_floors
                (floor, enemy_power, reward_gold, reward_character_exp, reward_star_gem)
            VALUES (?, ?, ?, ?, ?)
            """,
            (floor, enemy_power, gold, character_exp, star_gem),
        )


def sync_level(conn: DbAdapter, player_id: str) -> tuple[int, list[dict]]:
    rows = conn.execute(
        """
        SELECT instance_id, character_id, level FROM player_characters
        WHERE player_id = ? ORDER BY level DESC, created_at ASC LIMIT 5
        """,
        (player_id,),
    ).fetchall()
    top_five = [dict(row) for row in rows]
    level = rows[4]["level"] if len(rows) == 5 else 1
    return level, top_five


def resonance_state(conn: DbAdapter, player_id: str) -> dict:
    level, top_five = sync_level(conn, player_id)
    assigned = conn.execute(
        "SELECT slot_index, instance_id FROM resonance_slots WHERE player_id = ? "
        "ORDER BY slot_index",
        (player_id,),
    ).fetchall()
    return {
        "syncLevel": level,
        "topFive": top_five,
        "slots": [
            {"slotIndex": row["slot_index"], "instanceId": row["instance_id"],
             "effectiveLevel": level}
            for row in assigned
        ],
        "maxSlots": RESONANCE_SLOTS,
    }


class ResonanceRequest(PlayerRequest):
    instance_id: str


@app.get("/resonance/{player_id}")
def get_resonance(player_id: str) -> dict:
    with db() as conn:
        get_player(conn, player_id)
        return resonance_state(conn, player_id)


@app.post("/resonance/assign")
def resonance_assign(req: ResonanceRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        instance = get_owned_instance(conn, req.player_id, req.instance_id)
        level, top_five = sync_level(conn, req.player_id)
        if any(row["instance_id"] == req.instance_id for row in top_five):
            raise HTTPException(400, "top-5 characters cannot enter resonance slots")
        if instance["level"] >= level:
            raise HTTPException(400, "character level is already at or above sync level")
        existing = conn.execute(
            "SELECT slot_index FROM resonance_slots WHERE player_id = ? AND instance_id = ?",
            (req.player_id, req.instance_id),
        ).fetchone()
        if existing:
            raise HTTPException(400, "character is already in a resonance slot")
        used = {row["slot_index"] for row in conn.execute(
            "SELECT slot_index FROM resonance_slots WHERE player_id = ?",
            (req.player_id,)).fetchall()}
        free = next((i for i in range(RESONANCE_SLOTS) if i not in used), None)
        if free is None:
            raise HTTPException(400, "all resonance slots are full")
        conn.execute(
            "INSERT INTO resonance_slots (player_id, slot_index, instance_id, assigned_at) "
            "VALUES (?, ?, ?, ?)",
            (req.player_id, free, req.instance_id, time.time()),
        )
        log_ledger(conn, req.player_id, "resonance_assign",
                   {"instanceId": req.instance_id, "slot": free, "syncLevel": level})
        state = resonance_state(conn, req.player_id)
    return {"assigned": True, "slotIndex": free, "effectiveLevel": level, **state}


@app.post("/resonance/remove")
def resonance_remove(req: ResonanceRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        cursor = conn.execute(
            "DELETE FROM resonance_slots WHERE player_id = ? AND instance_id = ?",
            (req.player_id, req.instance_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "character is not in a resonance slot")
        instance = get_owned_instance(conn, req.player_id, req.instance_id)
        log_ledger(conn, req.player_id, "resonance_remove",
                   {"instanceId": req.instance_id})
        state = resonance_state(conn, req.player_id)
    return {"removed": True, "restoredLevel": instance["level"], **state}


def serialize_equipment(row: RowProxy) -> dict:
    enhance_multiplier = 1 + row["enhance_level"] * 0.08
    return {
        "equipmentInstanceId": row["instance_id"],
        "equipmentId": row["equipment_id"],
        "name": row["name"],
        "slot": row["slot"],
        "rarity": row["rarity"],
        "setId": row["set_id"],
        "enhanceLevel": row["enhance_level"],
        "equippedInstanceId": row["equipped_instance_id"],
        "stats": {
            "hp": round(row["base_hp"] * enhance_multiplier),
            "atk": round(row["base_atk"] * enhance_multiplier),
            "def": round(row["base_def"] * enhance_multiplier),
        },
    }


def get_equipment(conn: DbAdapter, player_id: str,
                  equipment_instance_id: str) -> RowProxy:
    row = conn.execute(
        """
        SELECT pe.*, em.name, em.slot, em.rarity, em.set_id,
               em.base_hp, em.base_atk, em.base_def
        FROM player_equipment pe
        JOIN equipment_master em ON em.id = pe.equipment_id
        WHERE pe.instance_id = ? AND pe.player_id = ?
        """,
        (equipment_instance_id, player_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "equipment not found")
    return row


def grant_equipment(conn: DbAdapter, player_id: str,
                    slot: str, rarity: str, set_id: Optional[str] = None) -> str:
    set_id = set_id or random.choice(list(EQUIPMENT_SETS))
    instance_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO player_equipment (instance_id, player_id, equipment_id, created_at) "
        "VALUES (?, ?, ?, ?)",
        (instance_id, player_id, f"eq_{slot}_{rarity}_{set_id}", time.time()),
    )
    return instance_id


class EquipRequest(PlayerRequest):
    equipment_instance_id: str
    character_instance_id: Optional[str] = None  # null = unequip


class EnhanceRequest(PlayerRequest):
    equipment_instance_id: str
    levels: int = Field(default=1, ge=1, le=10)


@app.get("/equipment/{player_id}")
def list_equipment(player_id: str) -> dict:
    with db() as conn:
        get_player(conn, player_id)
        rows = conn.execute(
            """
            SELECT pe.*, em.name, em.slot, em.rarity, em.set_id,
                   em.base_hp, em.base_atk, em.base_def
            FROM player_equipment pe
            JOIN equipment_master em ON em.id = pe.equipment_id
            WHERE pe.player_id = ? ORDER BY pe.created_at
            """,
            (player_id,),
        ).fetchall()
        sets = {
            set_id: {"name": info["name"], "bonus2": info["bonus2"],
                     "bonus4": info["bonus4"]}
            for set_id, info in EQUIPMENT_SETS.items()
        }
    return {"equipment": [serialize_equipment(r) for r in rows], "sets": sets}


@app.post("/equipment/equip")
def equip_equipment(req: EquipRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        equipment = get_equipment(conn, req.player_id, req.equipment_instance_id)
        if req.character_instance_id is not None:
            get_owned_instance(conn, req.player_id, req.character_instance_id)
            # One item per slot per character: unequip the previous item.
            conn.execute(
                """
                UPDATE player_equipment SET equipped_instance_id = NULL
                WHERE player_id = ? AND equipped_instance_id = ?
                  AND equipment_id IN (SELECT id FROM equipment_master WHERE slot = ?)
                """,
                (req.player_id, req.character_instance_id, equipment["slot"]),
            )
        conn.execute(
            "UPDATE player_equipment SET equipped_instance_id = ? WHERE instance_id = ?",
            (req.character_instance_id, req.equipment_instance_id),
        )
        updated = get_equipment(conn, req.player_id, req.equipment_instance_id)
        log_ledger(conn, req.player_id, "equipment_equip", {
            "equipmentInstanceId": req.equipment_instance_id,
            "characterInstanceId": req.character_instance_id,
        })
    return {"equipment": serialize_equipment(updated)}


@app.post("/equipment/enhance")
def enhance_equipment(req: EnhanceRequest) -> dict:
    with db() as conn:
        player = get_player(conn, req.player_id)
        equipment = get_equipment(conn, req.player_id, req.equipment_instance_id)
        target = min(MAX_ENHANCE_LEVEL, equipment["enhance_level"] + req.levels)
        if target == equipment["enhance_level"]:
            raise HTTPException(400, "equipment is already at max enhance level")
        rarity_multiplier = EQUIPMENT_RARITIES[equipment["rarity"]]
        gold_cost = sum(
            round(500 * rarity_multiplier * (level + 1))
            for level in range(equipment["enhance_level"], target)
        )
        if player["gold"] < gold_cost:
            raise HTTPException(400, f"not enough gold (need {gold_cost})")
        spend(conn, req.player_id, "gold", gold_cost)
        conn.execute(
            "UPDATE player_equipment SET enhance_level = ? WHERE instance_id = ?",
            (target, req.equipment_instance_id),
        )
        updated = get_equipment(conn, req.player_id, req.equipment_instance_id)
        log_ledger(conn, req.player_id, "equipment_enhance", {
            "equipmentInstanceId": req.equipment_instance_id,
            "to": target, "goldCost": gold_cost,
        })
    return {"equipment": serialize_equipment(updated), "goldCost": gold_cost}


class TowerClearRequest(PlayerRequest):
    floor: int = Field(ge=1, le=100)
    victory: bool = True


@app.get("/tower/{player_id}")
def tower_state(player_id: str) -> dict:
    with db() as conn:
        get_player(conn, player_id)
        progress = conn.execute(
            "SELECT highest_floor FROM player_tower WHERE player_id = ?",
            (player_id,),
        ).fetchone()
        highest = progress["highest_floor"] if progress else 0
        next_floor = conn.execute(
            "SELECT * FROM tower_floors WHERE floor = ?", (highest + 1,)
        ).fetchone()
    return {
        "highestFloor": highest,
        "nextFloor": dict(next_floor) if next_floor else None,
        "maxFloor": 100,
    }


@app.post("/tower/clear")
def tower_clear(req: TowerClearRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        conn.execute(
            "INSERT OR IGNORE INTO player_tower (player_id) VALUES (?)",
            (req.player_id,),
        )
        highest = conn.execute(
            "SELECT highest_floor FROM player_tower WHERE player_id = ?",
            (req.player_id,),
        ).fetchone()["highest_floor"]
        if req.floor != highest + 1:
            raise HTTPException(
                400, f"floors must be cleared in order; next floor is {highest + 1}")
        if not req.victory:
            return {"victory": False, "floor": req.floor, "highestFloor": highest,
                    "rewards": {}}
        floor = conn.execute(
            "SELECT * FROM tower_floors WHERE floor = ?", (req.floor,)
        ).fetchone()
        conn.execute(
            "UPDATE players SET gold = gold + ?, character_exp = character_exp + ?, "
            "star_gem = star_gem + ? WHERE id = ?",
            (floor["reward_gold"], floor["reward_character_exp"],
             floor["reward_star_gem"], req.player_id),
        )
        conn.execute(
            "UPDATE player_tower SET highest_floor = ? WHERE player_id = ?",
            (req.floor, req.player_id),
        )
        milestone = req.floor % 10 == 0 or req.floor % 5 == 0
        log_ledger(conn, req.player_id, "tower_clear",
                   {"floor": req.floor, "milestone": milestone})
    return {
        "victory": True,
        "floor": req.floor,
        "highestFloor": req.floor,
        "milestone": milestone,
        "staminaCost": 0,
        "rewards": {
            "gold": floor["reward_gold"],
            "characterExp": floor["reward_character_exp"],
            "starGem": floor["reward_star_gem"],
        },
    }

# --------------------------------------------------------------------------
# Authentication (device login + account binding, JWT HS256)
# --------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def issue_jwt(player_id: str) -> str:
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({
        "sub": player_id,
        "iat": int(time.time()),
        "exp": int(time.time()) + JWT_EXPIRE_SECONDS,
    }).encode())
    signature = _b64url(hmac.new(
        JWT_SECRET.encode(), f"{header}.{payload}".encode(),
        hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def verify_jwt(token: str) -> Optional[str]:
    try:
        header, payload, signature = token.split(".")
        expected = _b64url(hmac.new(
            JWT_SECRET.encode(), f"{header}.{payload}".encode(),
            hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        claims = json.loads(_b64url_decode(payload))
        if claims.get("exp", 0) < time.time():
            return None
        return claims.get("sub")
    except Exception:
        return None


PUBLIC_PATHS = {"/health", "/auth/device-login", "/docs", "/openapi.json", "/redoc", "/system/manifest", "/liveops/banners"}


@app.middleware("http")
async def jwt_middleware(request: Request, call_next):
    # /admin/* and /telemetry/summary authenticate with the Admin API key
    # inside the endpoint, so they must not require a player JWT first.
    if (request.url.path in PUBLIC_PATHS
            or request.url.path.startswith("/system/data/")
            or request.url.path.startswith("/admin/")
            or request.url.path == "/telemetry/summary"
            or request.method == "OPTIONS"):
        return await call_next(request)
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    player_id = verify_jwt(token) if token else None
    if not player_id:
        return error_response(401, "unauthorized",
                              "missing or invalid JWT token")
    # If the request names a player, it must be the token owner.
    body_player = request.query_params.get("player_id")
    if request.method in ("POST", "PUT", "PATCH"):
        try:
            body = await request.json()
            if isinstance(body, dict):
                body_player = body.get("player_id", body_player)
        except Exception:
            pass
    path_parts = request.url.path.strip("/").split("/")
    if (request.method == "GET" and len(path_parts) >= 2
            and path_parts[0] in ("player", "resonance", "equipment", "tower")):
        body_player = path_parts[1]
    if body_player and body_player != player_id:
        return error_response(403, "forbidden",
                              "token does not own this player")
    request.state.player_id = player_id
    return await call_next(request)


class DeviceLoginRequest(BaseModel):
    device_id: str = Field(min_length=4, max_length=128)
    name: str = Field(default="Commander", max_length=40)


class BindAccountRequest(BaseModel):
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=8, max_length=128)


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), 200_000)
    return f"pbkdf2${salt}${digest.hex()}"


@app.post("/auth/device-login")
@limiter.limit("60/minute")
def device_login(request: Request, req: DeviceLoginRequest) -> dict:
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM players WHERE device_id = ?", (req.device_id,)
        ).fetchone()
        if row is not None:
            player_id = row["id"]
            created = False
        else:
            player_id = uuid.uuid4().hex
            now = time.time()
            conn.execute(
                """
                INSERT INTO players
                    (id, name, gold, star_gem, character_exp, highest_stage_id,
                     last_afk_claim_at, created_at, device_id)
                VALUES (?, ?, 50000, 3000, 20000, ?, ?, ?, ?)
                """,
                (player_id, req.name, STAGES[0]["id"], now - 3600, now,
                 req.device_id),
            )
            conn.execute(
                "INSERT INTO pvp_ratings (player_id) VALUES (?) ON CONFLICT DO NOTHING",
                (player_id,))
            for cid in ["AV001", "AV002", "AV003", "AV004", "AV005", "AV006"]:
                grant_character(conn, player_id, cid)
            created = True
        add_quest_progress(conn, player_id, "login")
    return {
        "playerId": player_id,
        "token": issue_jwt(player_id),
        "tokenType": "Bearer",
        "expiresIn": JWT_EXPIRE_SECONDS,
        "created": created,
    }


@app.post("/auth/bind-account")
def bind_account(req: BindAccountRequest, request: Request) -> dict:
    player_id = request.state.player_id
    if "@" not in req.email:
        raise HTTPException(400, "invalid email")
    with db() as conn:
        existing = conn.execute(
            "SELECT id FROM players WHERE email = ? AND id != ?",
            (req.email, player_id),
        ).fetchone()
        if existing is not None:
            raise HTTPException(400, "email is already bound to another account")
        conn.execute(
            "UPDATE players SET email = ?, password_hash = ? WHERE id = ?",
            (req.email, hash_password(req.password), player_id),
        )
    return {"bound": True, "email": req.email}


# --------------------------------------------------------------------------
# Server-authoritative combat
# --------------------------------------------------------------------------

SKILLS_BY_CHARACTER: dict[str, dict[str, dict]] = {}
for _skill in SKILLS.values():
    SKILLS_BY_CHARACTER.setdefault(_skill["characterId"], {})[_skill["type"]] = _skill


def build_player_team(conn: DbAdapter, player_id: str,
                      instance_ids: list[str]) -> list[CombatUnit]:
    rows = validate_team(conn, player_id, instance_ids)
    sync, _ = sync_level(conn, player_id)
    resonance_ids = {row["instance_id"] for row in conn.execute(
        "SELECT instance_id FROM resonance_slots WHERE player_id = ?",
        (player_id,)).fetchall()}
    units = []
    for index, row in enumerate(rows):
        data = CHARACTERS[row["character_id"]]
        level = max(row["level"], sync) if row["instance_id"] in resonance_ids \
            else row["level"]
        steps = level - 1
        star_multiplier = 1 + (row["stars"] - RARITY_BASE_STARS[data["rarity"]]) * 0.12
        hp = (data["baseStats"]["hp"] + data["growthPerLevel"]["hp"] * steps) * star_multiplier
        atk = (data["baseStats"]["atk"] + data["growthPerLevel"]["atk"] * steps) * star_multiplier
        defense = (data["baseStats"]["def"] + data["growthPerLevel"]["def"] * steps) * star_multiplier
        equipment = conn.execute(
            """
            SELECT em.set_id, em.base_hp, em.base_atk, em.base_def, pe.enhance_level
            FROM player_equipment pe
            JOIN equipment_master em ON em.id = pe.equipment_id
            WHERE pe.player_id = ? AND pe.equipped_instance_id = ?
            """,
            (player_id, row["instance_id"]),
        ).fetchall()
        set_counts: dict[str, int] = {}
        for item in equipment:
            multiplier = 1 + item["enhance_level"] * 0.08
            hp += item["base_hp"] * multiplier
            atk += item["base_atk"] * multiplier
            defense += item["base_def"] * multiplier
            set_counts[item["set_id"]] = set_counts.get(item["set_id"], 0) + 1
        if set_counts.get("solar", 0) >= 2:
            atk *= 1.08
        if set_counts.get("tide", 0) >= 2:
            hp *= 1.10
        units.append(CombatUnit(
            unit_id=row["instance_id"],
            name=data["name"],
            side="player",
            slot=index + 1,
            element=data["element"],
            role=data["role"],
            max_hp=hp, atk=atk, defense=defense,
            spd=data["baseStats"]["spd"],
            crit_rate=data["baseStats"]["critRate"],
            crit_dmg=data["baseStats"]["critDmg"],
            character_id=row["character_id"],
        ))
    return units


def build_stage_enemy_team(stage: dict) -> list[CombatUnit]:
    units = []
    for index, enemy in enumerate(stage["enemyTeam"]):
        stats = enemy["stats"]
        units.append(CombatUnit(
            unit_id=f"enemy_{index + 1}",
            name=enemy["name"],
            side="enemy",
            slot=index + 1,
            element=enemy["element"],
            role=enemy["role"],
            max_hp=stats["hp"], atk=stats["atk"],
            defense=stats["def"], spd=stats["spd"],
        ))
    return units


def build_defense_team(conn: DbAdapter, opponent_id: str) -> list[CombatUnit]:
    defense = conn.execute(
        "SELECT team_json FROM pvp_defense WHERE player_id = ?", (opponent_id,)
    ).fetchone()
    if defense is None:
        raise HTTPException(400, "opponent has no defense team")
    units = build_player_team(conn, opponent_id, json.loads(defense["team_json"]))
    for unit in units:
        unit.side = "enemy"
    return units


class StageFightRequest(PlayerRequest):
    stage_id: str
    instance_ids: list[str] = Field(min_length=6, max_length=6)


@app.post("/battle/stage/fight")
@limiter.limit("30/minute")
def stage_fight(request: Request, req: StageFightRequest) -> dict:
    stage = STAGE_BY_ID.get(req.stage_id)
    if stage is None:
        raise HTTPException(404, "stage not found")
    with db() as conn:
        player = get_player(conn, req.player_id)
        if player["stamina"] < stage["staminaCost"]:
            raise HTTPException(400, "not enough stamina")
        player_team = build_player_team(conn, req.player_id, req.instance_ids)
        enemy_team = build_stage_enemy_team(stage)
        outcome = ServerBattle(player_team, enemy_team, SKILLS_BY_CHARACTER).run()

        rewards: dict = {}
        first_clear = False
        spend(conn, req.player_id, "stamina", stage["staminaCost"])
        if outcome["victory"]:
            stage_index = STAGES.index(stage)
            highest_index = next(
                (i for i, s in enumerate(STAGES)
                 if s["id"] == player["highest_stage_id"]), -1)
            first_clear = stage_index > highest_index
            rewards = stage["firstClearRewards"] if first_clear else stage["repeatRewards"]
            for item in rewards.get("items", []):
                add_item(conn, req.player_id, item["itemId"], item["quantity"])
            conn.execute(
                """
                UPDATE players
                SET gold = gold + ?, character_exp = character_exp + ?,
                    star_gem = star_gem + ?, highest_stage_id = ?
                WHERE id = ?
                """,
                (rewards.get("gold", 0), rewards.get("characterExp", 0),
                 rewards.get("starGem", 0),
                 stage["id"] if first_clear else player["highest_stage_id"],
                 req.player_id),
            )
        if outcome["victory"]:
            add_quest_progress(conn, req.player_id, "stage")
        log_ledger(conn, req.player_id, "stage_fight", {
            "stageId": req.stage_id, "victory": outcome["victory"],
            "turns": outcome["turns"],
        })
    return {
        "stageId": req.stage_id,
        "firstClear": first_clear,
        "staminaCost": stage["staminaCost"],
        "rewards": rewards,
        **outcome,
    }

# --------------------------------------------------------------------------
# LiveOps: daily check-in, daily quests, rate-up banners, remote data
# --------------------------------------------------------------------------

from datetime import datetime, timedelta, timezone

BANGKOK = timezone(timedelta(hours=7))

DAILY_CHECKIN_REWARDS = [
    {"gold": 10000, "starGem": 100, "characterExp": 2000},
    {"gold": 15000, "starGem": 100, "characterExp": 3000},
    {"gold": 20000, "starGem": 150, "characterExp": 4000},
    {"gold": 25000, "starGem": 150, "characterExp": 5000},
    {"gold": 30000, "starGem": 200, "characterExp": 6000},
    {"gold": 40000, "starGem": 250, "characterExp": 8000},
    {"gold": 60000, "starGem": 500, "characterExp": 12000},
]

DAILY_QUESTS = [
    {"id": "login", "name": "ล็อกอินเข้าเกม", "target": 1,
     "rewards": {"gold": 5000, "starGem": 30, "characterExp": 1000}},
    {"id": "gacha", "name": "สุ่มกาชา 1 ครั้ง", "target": 1,
     "rewards": {"gold": 8000, "starGem": 50, "characterExp": 1500}},
    {"id": "stage", "name": "ผ่านด่าน 3 ครั้ง", "target": 3,
     "rewards": {"gold": 15000, "starGem": 80, "characterExp": 3000}},
    {"id": "arena", "name": "เล่น Arena 1 ครั้ง", "target": 1,
     "rewards": {"gold": 10000, "starGem": 60, "characterExp": 2000}},
    {"id": "afk", "name": "รับรางวัล AFK 1 ครั้ง", "target": 1,
     "rewards": {"gold": 6000, "starGem": 40, "characterExp": 1200}},
]
QUEST_BY_ID = {q["id"]: q for q in DAILY_QUESTS}


def bangkok_today() -> str:
    return datetime.now(BANGKOK).strftime("%Y-%m-%d")


def add_quest_progress(conn: DbAdapter, player_id: str, quest_id: str,
                       amount: int = 1) -> None:
    if quest_id not in QUEST_BY_ID:
        return
    conn.execute(
        """
        INSERT INTO player_quests (player_id, quest_date, quest_id, progress)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(player_id, quest_date, quest_id)
        DO UPDATE SET progress = player_quests.progress + excluded.progress
        """,
        (player_id, bangkok_today(), quest_id, amount),
    )


def grant_rewards(conn: DbAdapter, player_id: str, rewards: dict) -> None:
    conn.execute(
        """
        UPDATE players SET gold = gold + ?, star_gem = star_gem + ?,
            character_exp = character_exp + ?
        WHERE id = ?
        """,
        (safe_amount(rewards.get("gold", 0)),
         safe_amount(rewards.get("starGem", 0)),
         safe_amount(rewards.get("characterExp", 0)), player_id),
    )


class DailyCheckinRequest(PlayerRequest):
    pass


@app.post("/liveops/daily-checkin")
def daily_checkin(req: DailyCheckinRequest) -> dict:
    today = bangkok_today()
    with db() as conn:
        get_player(conn, req.player_id)
        existing = conn.execute(
            "SELECT * FROM daily_logins WHERE player_id = ? AND login_date = ?",
            (req.player_id, today),
        ).fetchone()
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM daily_logins WHERE player_id = ?",
            (req.player_id,),
        ).fetchone()["c"]
        if existing is not None:
            return {
                "alreadyCheckedIn": True,
                "dayIndex": existing["day_index"],
                "cycleDay": existing["day_index"] % 7 + 1,
                "rewards": {},
                "calendar": DAILY_CHECKIN_REWARDS,
                "totalCheckins": total,
                "date": today,
            }
        day_index = total % 7
        rewards = DAILY_CHECKIN_REWARDS[day_index]
        conn.execute(
            """
            INSERT INTO daily_logins (player_id, login_date, day_index, claimed_at)
            VALUES (?, ?, ?, ?)
            """,
            (req.player_id, today, day_index, time.time()),
        )
        grant_rewards(conn, req.player_id, rewards)
        add_quest_progress(conn, req.player_id, "login")
        log_ledger(conn, req.player_id, "daily_checkin",
                   {"date": today, "dayIndex": day_index, "rewards": rewards})
    return {
        "alreadyCheckedIn": False,
        "dayIndex": day_index,
        "cycleDay": day_index + 1,
        "rewards": rewards,
        "calendar": DAILY_CHECKIN_REWARDS,
        "totalCheckins": total + 1,
        "date": today,
    }


@app.get("/liveops/quests")
def list_quests(player_id: str) -> dict:
    today = bangkok_today()
    with db() as conn:
        get_player(conn, player_id)
        rows = {row["quest_id"]: row for row in conn.execute(
            "SELECT * FROM player_quests WHERE player_id = ? AND quest_date = ?",
            (player_id, today),
        ).fetchall()}
    quests = []
    for quest in DAILY_QUESTS:
        row = rows.get(quest["id"])
        progress = min(row["progress"] if row else 0, quest["target"])
        quests.append({
            **quest,
            "progress": progress,
            "completed": progress >= quest["target"],
            "claimed": bool(row["claimed"]) if row else False,
        })
    return {"date": today, "resetTimezone": "Asia/Bangkok (UTC+7)",
            "quests": quests}


class QuestClaimRequest(PlayerRequest):
    quest_id: str


@app.post("/liveops/quests/claim")
def claim_quest(req: QuestClaimRequest) -> dict:
    quest = QUEST_BY_ID.get(req.quest_id)
    if quest is None:
        raise HTTPException(404, "quest not found")
    today = bangkok_today()
    with db() as conn:
        get_player(conn, req.player_id)
        row = conn.execute(
            """
            SELECT * FROM player_quests
            WHERE player_id = ? AND quest_date = ? AND quest_id = ?
            """,
            (req.player_id, today, req.quest_id),
        ).fetchone()
        if row is None or row["progress"] < quest["target"]:
            raise HTTPException(400, "quest not completed yet")
        if row["claimed"]:
            raise HTTPException(400, "quest reward already claimed")
        conn.execute(
            """
            UPDATE player_quests SET claimed = 1
            WHERE player_id = ? AND quest_date = ? AND quest_id = ?
            """,
            (req.player_id, today, req.quest_id),
        )
        grant_rewards(conn, req.player_id, quest["rewards"])
        log_ledger(conn, req.player_id, "quest_claim",
                   {"questId": req.quest_id, "date": today,
                    "rewards": quest["rewards"]})
    return {"questId": req.quest_id, "rewards": quest["rewards"],
            "date": today}


def active_banners(conn: DbAdapter) -> list[dict]:
    now = time.time()
    rows = conn.execute(
        """
        SELECT * FROM gacha_banners
        WHERE start_time <= ? AND end_time >= ?
        ORDER BY start_time
        """,
        (now, now),
    ).fetchall()
    banners = []
    for row in rows:
        featured = CHARACTERS.get(row["featured_char_id"], {})
        banners.append({
            "id": row["id"],
            "name": row["name"],
            "featuredCharId": row["featured_char_id"],
            "featuredName": featured.get("name", row["featured_char_id"]),
            "featuredRarity": featured.get("rarity"),
            "startTime": row["start_time"],
            "endTime": row["end_time"],
            "imageUrl": row["image_url"],
            "featuredRate": 0.5,
        })
    return banners


@app.get("/liveops/banners")
def list_banners() -> dict:
    with db() as conn:
        return {"banners": active_banners(conn), "serverTime": time.time()}


def master_data_manifest(conn: DbAdapter) -> dict:
    files = {}
    for name in ("characters", "skills", "stages"):
        path = DATA_DIR / f"{name}.json"
        content = path.read_bytes()
        files[name] = {
            "hash": hashlib.sha256(content).hexdigest(),
            "size": len(content),
            "url": f"/system/data/{name}",
        }
    banners = active_banners(conn)
    banners_json = json.dumps(banners, ensure_ascii=False,
                              sort_keys=True).encode()
    files["banners"] = {
        "hash": hashlib.sha256(banners_json).hexdigest(),
        "size": len(banners_json),
        "url": "/liveops/banners",
    }
    combined = "".join(files[k]["hash"] for k in sorted(files))
    return {
        "version": hashlib.sha256(combined.encode()).hexdigest()[:16],
        "files": files,
        "serverTime": time.time(),
    }


@app.get("/system/manifest")
def system_manifest() -> dict:
    with db() as conn:
        return master_data_manifest(conn)


@app.get("/system/data/{name}")
def system_data(name: str):
    if name not in ("characters", "skills", "stages"):
        raise HTTPException(404, "unknown master data file")
    # Return raw bytes so the client hash matches the manifest hash.
    from fastapi.responses import Response
    return Response(content=(DATA_DIR / f"{name}.json").read_bytes(),
                    media_type="application/json")

# --------------------------------------------------------------------------
# Closed Beta: telemetry, feedback, redeem codes, account deletion
# --------------------------------------------------------------------------

ALLOWED_TELEMETRY_EVENTS = {
    "tutorial_complete", "stage_cleared", "stage_failed", "gacha_pull",
    "exception", "session_start", "scene_view", "purchase_intent",
}


class TelemetryEventRequest(PlayerRequest):
    event_name: str = Field(max_length=64)
    properties: dict = Field(default_factory=dict)
    app_version: Optional[str] = Field(default=None, max_length=32)
    platform: Optional[str] = Field(default=None, max_length=32)


@app.post("/telemetry/event")
@limiter.limit("120/minute")
def telemetry_event(request: Request, req: TelemetryEventRequest) -> dict:
    if req.event_name not in ALLOWED_TELEMETRY_EVENTS:
        raise HTTPException(400, "unknown telemetry event")
    properties = json.dumps(req.properties, ensure_ascii=False)[:4000]
    with db() as conn:
        get_player(conn, req.player_id)
        conn.execute(
            """
            INSERT INTO telemetry_events
                (player_id, event_name, properties_json, app_version,
                 platform, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (req.player_id, req.event_name, properties, req.app_version,
             req.platform, time.time()),
        )
    return {"recorded": True, "event": req.event_name}


class FeedbackRequest(PlayerRequest):
    category: str = Field(default="bug", max_length=32)
    message: str = Field(min_length=3, max_length=2000)
    device_info: Optional[str] = Field(default=None, max_length=500)
    app_version: Optional[str] = Field(default=None, max_length=32)


@app.post("/telemetry/feedback")
@limiter.limit("10/minute")
def telemetry_feedback(request: Request, req: FeedbackRequest) -> dict:
    with db() as conn:
        get_player(conn, req.player_id)
        conn.execute(
            """
            INSERT INTO feedback_reports
                (player_id, category, message, device_info, app_version,
                 created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (req.player_id, req.category, req.message, req.device_info,
             req.app_version, time.time()),
        )
    return {"received": True,
            "message": "ขอบคุณสำหรับรายงาน ทีมงานจะตรวจสอบให้ครับ"}


@app.get("/telemetry/summary")
def telemetry_summary(request: Request) -> dict:
    admin_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_key or request.headers.get("X-Admin-Key") != admin_key:
        raise HTTPException(403, "admin key required")
    with db() as conn:
        events = conn.execute(
            """
            SELECT event_name, COUNT(*) AS c FROM telemetry_events
            GROUP BY event_name ORDER BY c DESC
            """
        ).fetchall()
        stage_rows = conn.execute(
            """
            SELECT properties_json FROM telemetry_events
            WHERE event_name IN ('stage_cleared', 'stage_failed')
            """
        ).fetchall()
        feedback_count = conn.execute(
            "SELECT COUNT(*) AS c FROM feedback_reports").fetchone()["c"]
    stages: dict[str, dict] = {}
    for row in stage_rows:
        try:
            props = json.loads(row["properties_json"])
        except Exception:
            continue
        stage_id = str(props.get("stageId", "unknown"))
        entry = stages.setdefault(
            stage_id, {"cleared": 0, "failed": 0, "teamPowers": []})
        if props.get("victory"):
            entry["cleared"] += 1
        else:
            entry["failed"] += 1
        if isinstance(props.get("teamPower"), (int, float)):
            entry["teamPowers"].append(props["teamPower"])
    for entry in stages.values():
        powers = entry.pop("teamPowers")
        entry["avgTeamPower"] = round(sum(powers) / len(powers)) if powers else None
        total = entry["cleared"] + entry["failed"]
        entry["clearRate"] = round(entry["cleared"] / total, 3) if total else None
    return {
        "events": {row["event_name"]: row["c"] for row in events},
        "stages": stages,
        "feedbackReports": feedback_count,
    }


class RedeemCodeRequest(PlayerRequest):
    code: str = Field(min_length=3, max_length=64)


@app.post("/liveops/redeem-code")
@limiter.limit("10/minute")
def redeem_code(request: Request, req: RedeemCodeRequest) -> dict:
    code = req.code.strip().upper()
    with db() as conn:
        get_player(conn, req.player_id)
        row = conn.execute(
            "SELECT * FROM redeem_codes WHERE code = ?", (code,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "invalid redeem code")
        if row["expires_at"] and row["expires_at"] < time.time():
            raise HTTPException(400, "redeem code expired")
        if row["max_uses"] and row["uses"] >= row["max_uses"]:
            raise HTTPException(400, "redeem code fully claimed")
        already = conn.execute(
            """
            SELECT 1 AS ok FROM code_redemptions
            WHERE player_id = ? AND code = ?
            """,
            (req.player_id, code),
        ).fetchone()
        if already is not None:
            raise HTTPException(400, "code already redeemed")
        rewards = json.loads(row["rewards_json"])
        conn.execute(
            """
            INSERT INTO code_redemptions (player_id, code, redeemed_at)
            VALUES (?, ?, ?)
            """,
            (req.player_id, code, time.time()),
        )
        conn.execute(
            "UPDATE redeem_codes SET uses = uses + 1 WHERE code = ?", (code,))
        grant_rewards(conn, req.player_id, rewards)
        log_ledger(conn, req.player_id, "redeem_code",
                   {"code": code, "rewards": rewards})
    return {"redeemed": True, "code": code, "rewards": rewards}


PLAYER_TABLES = [
    "code_redemptions", "feedback_reports", "telemetry_events",
    "daily_logins", "player_quests", "resonance_slots",
    "player_equipment", "player_tower", "pvp_defense", "pvp_ratings",
    "gacha_pity", "player_items", "player_characters", "ledger",
]


@app.delete("/auth/delete-account")
def delete_account(request: Request) -> dict:
    player_id = request.state.player_id
    with db() as conn:
        get_player(conn, player_id)
        for table in PLAYER_TABLES:
            conn.execute(
                f"DELETE FROM {table} WHERE player_id = ?", (player_id,))
        conn.execute("DELETE FROM players WHERE id = ?", (player_id,))
    return {"deleted": True,
            "message": "บัญชีและข้อมูลทั้งหมดถูกลบเรียบร้อย"}


# ================= Admin API (GM Tool) =================
# GM Tool ใช้ได้เฉพาะเมื่อมี Admin API Key ตรงกับ env ADMIN_API_KEY เท่านั้น
def require_admin(request: Request) -> None:
    expected = os.environ.get("ADMIN_API_KEY", "")
    provided = request.headers.get("x-admin-key", "")
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Admin API key required")


@app.post("/admin/verify")
def admin_verify(request: Request) -> dict:
    require_admin(request)
    return {"admin": True}


@app.post("/admin/grant")
def admin_grant(request: Request, payload: dict) -> dict:
    require_admin(request)
    player_id = payload.get("player_id")
    if not player_id:
        raise HTTPException(status_code=400, detail="player_id required")
    colmap = {"gems": "star_gem", "gold": "gold",
              "exp": "character_exp", "stamina": "stamina"}
    grants = {k: int(payload.get(k, 0)) for k in colmap}
    with db() as conn:
        get_player(conn, player_id)
        for currency, amount in grants.items():
            if amount:
                col = colmap[currency]
                conn.execute(
                    f"UPDATE players SET {col} = {col} + ? "
                    "WHERE id = ?", (amount, player_id))
        log_ledger(conn, player_id, "admin_grant", grants)
    return {"granted": grants, "player_id": player_id}


# ================= Cloud save sync =================
@app.post("/save/push")
def save_push(request: Request, payload: dict) -> dict:
    player_id = request.state.player_id
    save_data = payload.get("save")
    if not isinstance(save_data, dict):
        raise HTTPException(status_code=400, detail="save object required")
    with db() as conn:
        get_player(conn, player_id)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cloud_saves ("
            "player_id TEXT PRIMARY KEY, save_json TEXT NOT NULL, "
            "updated_at REAL NOT NULL)")
        conn.execute(
            "INSERT INTO cloud_saves (player_id, save_json, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(player_id) DO UPDATE SET "
            "save_json = excluded.save_json, "
            "updated_at = excluded.updated_at",
            (player_id, json.dumps(save_data), time.time()))
    return {"saved": True, "player_id": player_id}


@app.get("/save/pull")
def save_pull(request: Request) -> dict:
    player_id = request.state.player_id
    with db() as conn:
        get_player(conn, player_id)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cloud_saves ("
            "player_id TEXT PRIMARY KEY, save_json TEXT NOT NULL, "
            "updated_at REAL NOT NULL)")
        row = conn.execute(
            "SELECT save_json, updated_at FROM cloud_saves "
            "WHERE player_id = ?", (player_id,)).fetchone()
    if not row:
        return {"save": None}
    return {"save": json.loads(row["save_json"]), "updated_at": row["updated_at"]}

if __name__ == "__main__":
    import uvicorn

    init_db()
    uvicorn.run(app, host="127.0.0.1", port=8000)
