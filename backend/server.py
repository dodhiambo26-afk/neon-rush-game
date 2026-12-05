
import os
import hmac
import json
import hashlib
import asyncio
import secrets
import logging

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Header, Query, Request
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import database as db
import mega_tournament
import capacity_tournaments
import fan_zone_tournament
from paypal_payments import capture_and_grant, verify_webhook
from race_engine import simulate_race
from bot import build_application
from telegram import Update
from telegram.error import TelegramError
from mpesa import mpesa_reconciliation_loop, router as mpesa_router
from preview_races import router as preview_races_router
import notifications as notification_service

# Never expose Telegram bot tokens through HTTP client request URL logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# ============================================================
# CONFIGURATION
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
PREVIEW_MODE = os.getenv("PREVIEW_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
MAX_AUTH_AGE = 86400
MAX_ADMIN_AUTH_AGE = 900

MONTHLY_STARS = 300
MONTHLY_PRIZE_PERCENTAGE = 30
MONTHLY_RETAINED_PERCENTAGE = 70

SUPPORT_WHATSAPP = "+254183375330"
SUPPORT_EMAIL = "neonrusharena@yahoo.com"

KENYA = ZoneInfo("Africa/Nairobi")


# ============================================================
# DATE / SESSION HELPERS
# ============================================================

def utc_now():
    return datetime.now(timezone.utc)


def weekly_session():
    key = db.current_weekly_session()

    start = datetime.strptime(
        key, "%Y-%m-%dT%H:%M"
    ).replace(tzinfo=KENYA)

    end = start + timedelta(days=7)

    return {
        "key": key,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": "Africa/Nairobi",
    }


def monthly_session():
    key = db.current_month_key()

    year, month = map(int, key.split("-"))

    start = datetime(year, month, 1, tzinfo=KENYA)

    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=KENYA)
    else:
        end = datetime(year, month + 1, 1, tzinfo=KENYA)

    return {
        "key": key,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": "Africa/Nairobi",
    }


def json_safe(value):
    if isinstance(value, datetime):
        return value.isoformat()

    if isinstance(value, dict):
        return {
            str(key): json_safe(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]

    return value


# ============================================================
# TELEGRAM AUTHENTICATION
# ============================================================

def verify_telegram_data(init_data, max_age=MAX_AUTH_AGE):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))

        received_hash = data.pop("hash", None)

        if not received_hash:
            return None

        auth_date = int(data.get("auth_date", "0"))
        now = int(utc_now().timestamp())

        if auth_date > now + 60:
            return None

        if now - auth_date > max_age:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(data.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256,
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash,
        ):
            return None

        user_data = json.loads(data.get("user", "{}"))

        if not user_data.get("id"):
            return None

        return user_data

    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def authenticate(init_data):
    user = verify_telegram_data(init_data)

    if not user:
        raise HTTPException(
            status_code=401,
            detail=(
                "Telegram authentication failed. "
                "Open the game through Telegram."
            ),
        )

    uid = int(user["id"])

    db.upsert_user(
        uid,
        user.get("username"),
        user.get("first_name"),
        user.get("last_name"),
    )

    if db.is_banned(uid):
        raise HTTPException(
            status_code=403,
            detail="Your account has been blocked.",
        )

    return user


def display_name(user):
    name = " ".join(
        part for part in [
            user.get("first_name"),
            user.get("last_name"),
        ] if part
    )

    if name:
        return name

    if user.get("username"):
        return "@" + user["username"]

    return "Player " + str(user["id"])


# ============================================================
# ADMIN SECURITY
# ============================================================

def get_admin_ids():
    raw = ",".join([
        os.getenv("ADMIN_ID", ""),
        os.getenv("ADMIN_IDS", ""),
    ])

    return {
        int(value.strip())
        for value in raw.split(",")
        if value.strip().isdigit()
    }


def require_admin(init_data):
    # Admin actions require a fresh Telegram WebApp signature (15 minutes).
    user = verify_telegram_data(init_data, max_age=MAX_ADMIN_AUTH_AGE)

    if not user:
        raise HTTPException(
            status_code=401,
            detail=(
                "Telegram verification failed. "
                "Open this page through your Telegram bot."
            ),
        )

    uid = int(user["id"])

    if uid not in get_admin_ids():
        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied. This Telegram account "
                "is not an administrator."
            ),
        )

    return user


# ============================================================
# FIRESTORE ADMIN HELPERS
# ============================================================

def record_admin_action(
    admin_id,
    action,
    target_id=None,
    details="",
):
    return db.record_admin_activity(
        admin_id,
        action,
        target_id,
        {"details": str(details)},
    )


def get_monthly_financial_summary():
    session = monthly_session()
    finances = db.monthly_financials(session["key"])

    collected = int(finances.get("total_stars", 0))

    prize_pool = (
        collected * MONTHLY_PRIZE_PERCENTAGE / 100
    )

    retained = (
        collected * MONTHLY_RETAINED_PERCENTAGE / 100
    )

    return {
        "month": session["key"],
        "stars_collected": collected,
        "mpesa_collected_kes": int(finances.get("total_mpesa_kes", 0)),
        "mpesa_payments_count": int(finances.get("mpesa_payments_count", 0)),
        "prize_percentage": MONTHLY_PRIZE_PERCENTAGE,
        "retained_percentage": MONTHLY_RETAINED_PERCENTAGE,
        "prize_pool_stars": prize_pool,
        "retained_stars": retained,
    }


def user_name_from_record(user):
    name = " ".join(
        part for part in [
            user.get("first_name"),
            user.get("last_name"),
        ] if part
    )

    if name:
        return name

    if user.get("username"):
        return "@" + user["username"]

    return "Player " + str(user.get("telegram_id", ""))


def get_player_best_score(uid):
    best = 0

    for mode in ("weekly", "monthly"):
        periods = db.list_tournament_periods(mode, 500)

        for period in periods:
            key = period.get("period_key")

            scores = db.list_tournament_scores(
                mode,
                key,
                500,
            )

            for score in scores:
                if str(score.get("telegram_id")) == str(uid):
                    best = max(
                        best,
                        int(score.get("score", 0)),
                    )

    return best


# ============================================================
# LEADERBOARD RANKING
# ============================================================

def tournament_player_rankings(mode, session_key):
    rows = db.get_tournament_ranking(
        mode=mode,
        session_key=session_key,
        limit=10000
    )

    # Load suspended accounts once rather than making one database
    # request per leaderboard row.
    banned_ids = {
        str(player.get("telegram_id"))
        for player in db.list_banned_players()
    }

    return [
        row for row in rows
        if str(row.get("telegram_id")) not in banned_ids
    ]
    """
    Return one leaderboard record per player.

    Highest score determines rank.
    Equal scores are ranked by the earliest recorded achievement.

    Original individual game records remain in Firestore.
    """

    rows = db.list_tournament_scores(
        mode,
        session_key,
        10000,
    )

    best_by_player = {}

    def recorded_time(row):
        value = row.get("created_at")

        if value is None:
            return float("inf")

        if hasattr(value, "timestamp"):
            try:
                return value.timestamp()
            except (ValueError, OSError):
                return float("inf")

        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(
                    value.replace("Z", "+00:00")
                )

                if parsed.tzinfo is None:
                    parsed = parsed.replace(
                        tzinfo=timezone.utc
                    )

                return parsed.timestamp()

            except (ValueError, TypeError, OSError):
                return float("inf")

        return float("inf")

    for row in rows:
        uid = str(row.get("telegram_id", "")).strip()

        if not uid:
            continue

        try:
            score = int(row.get("score", 0))
        except (TypeError, ValueError):
            score = 0

        time_key = recorded_time(row)

        current = best_by_player.get(uid)

        if current is None:
            best_by_player[uid] = {
                "row": row,
                "score": score,
                "time": time_key,
            }

        elif (
            score > current["score"]
            or (
                score == current["score"]
                and time_key < current["time"]
            )
        ):
            best_by_player[uid] = {
                "row": row,
                "score": score,
                "time": time_key,
            }

    ranked = sorted(
        best_by_player.values(),
        key=lambda item: (
            -item["score"],
            item["time"],
            str(item["row"].get("telegram_id", "")),
        ),
    )

    return [
        item["row"]
        for item in ranked
    ]


def build_leaderboard(mode, session_key, limit=10):
    rows = tournament_player_rankings(
        mode,
        session_key,
    )

    output = []

    for index, row in enumerate(rows[:limit], start=1):
        uid = str(row.get("telegram_id", ""))

        output.append({
            "position": index,
            "telegram_id": int(uid) if uid.isdigit() else uid,
            "name": (
                row.get("username")
                or row.get("display_name")
                or uid
                or "Player"
            ),
            "score": int(row.get("score", 0)),
        })

    return output


def player_rank_data(uid, mode, session_key):
    rows = tournament_player_rankings(
        mode,
        session_key,
    )

    for index, row in enumerate(rows, start=1):
        if str(row.get("telegram_id")) == str(uid):
            return {
                "position": index,
                "score": int(row.get("score", 0)),
                "display_name": (
                    row.get("username")
                    or row.get("display_name")
                    or str(uid)
                ),
            }

    return {
        "position": None,
        "score": 0,
        "display_name": None,
    }


# ============================================================
# APPLICATION STARTUP
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    if PREVIEW_MODE:
        # Isolated preview: do not initialize Firestore, start Telegram polling,
        # or run payment reconciliation against production resources.
        print("NEON RUSH preview-safe mode enabled; integrations are disabled.")
        yield
        return

    db.init_db()

    bot_application = build_application()
    app.state.bot_application = bot_application

    await bot_application.initialize()

    if bot_application.post_init:
        await bot_application.post_init(bot_application)

    await bot_application.updater.start_polling(
        allowed_updates=Update.ALL_TYPES
    )

    await bot_application.start()

    print("NEON RUSH ARENA Telegram bot started successfully.")
    reconciliation_task = asyncio.create_task(
        mpesa_reconciliation_loop(bot_application)
    )
    notification_task = asyncio.create_task(
        notification_service.notification_scheduler(bot_application)
    )

    try:
        yield

    finally:
        print("Stopping NEON RUSH ARENA Telegram bot...")
        reconciliation_task.cancel()
        notification_task.cancel()
        for task in (reconciliation_task, notification_task):
            try:
                await task
            except asyncio.CancelledError:
                pass

        if bot_application.updater.running:
            await bot_application.updater.stop()

        if bot_application.running:
            await bot_application.stop()

        await bot_application.shutdown()


# ============================================================
# FASTAPI APPLICATION
# ============================================================

app = FastAPI(
    title="NEON RUSH Game Backend",
    version="3.0",
    lifespan=lifespan,
)

@app.middleware("http")
async def preview_isolation_middleware(request: Request, call_next):
    allowed_preview_paths = {
        "/", "/health",
        "/api/preview/races/start",
        "/api/preview/races/submit",
    }
    if PREVIEW_MODE and request.url.path not in allowed_preview_paths:
        return JSONResponse(
            status_code=503,
            content={"status": "preview_only", "detail": "This integration is disabled in preview mode."},
        )
    return await call_next(request)

app.include_router(mpesa_router)
app.include_router(preview_races_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://dodhiambo26-afk.github.io",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "X-Telegram-Init-Data",
        "X-Preview-Test-Key",
    ],
)


# ============================================================
# REQUEST MODELS
# ============================================================

class RaceStartRequest(BaseModel):
    mode: str


class RaceInput(BaseModel):
    tick: int = Field(ge=1, le=432000)
    direction: int = Field(ge=-1, le=1)


class ScoreSubmission(BaseModel):
    score: int = Field(default=0, ge=0, le=100000)  # Client value is informational only.
    mode: str
    race_id: str | None = Field(default=None, min_length=20, max_length=128)
    duration: int = Field(default=0, ge=0, le=7200)
    ticks: int = Field(default=0, ge=1, le=432000)
    inputs: list[RaceInput] = Field(default_factory=list)


class AdminPlayerAction(BaseModel):
    telegram_id: int = Field(gt=0)

class AdminReservationReleaseAction(BaseModel):
    telegram_id: int = Field(gt=0)
    pending_transaction_id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=5, max_length=500)


class AdminContactPlayerAction(BaseModel):
    telegram_id: int = Field(gt=0)
    message: str = Field(min_length=1, max_length=3500)


class WeeklyLockAction(BaseModel):
    locked: bool


class WeeklyFundingAction(BaseModel):
    amount: float = Field(gt=0, le=1000000000)
    currency: str = Field(default="KES", max_length=10)
    funding_source: str = Field(
        default="Administrator",
        max_length=100,
    )
    reference: str | None = Field(
        default=None,
        max_length=200,
    )
    notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class PrizeAwardAction(BaseModel):
    period_type: str
    period_key: str
    position: int = Field(ge=1, le=5)
    telegram_id: int = Field(gt=0)
    amount: float = Field(ge=0)
    currency: str = Field(default="KES", max_length=10)
    notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class PrizePaidAction(BaseModel):
    payment_reference: str | None = Field(
        default=None,
        max_length=200,
    )
    notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class MonthlyGrantAction(BaseModel):
    telegram_id: int = Field(gt=0)


class MegaTournamentDurationAction(BaseModel):
    hours: int = Field(ge=1, le=720)

class CapacityTournamentDurationAction(BaseModel):
    hours: int = Field(ge=1, le=720)


class ContactSettingsAction(BaseModel):
    whatsapp: str = Field(max_length=40)
    email: str = Field(max_length=200)


# ============================================================
# PUBLIC ROUTES
# ============================================================

@app.get("/")
def home():
    if PREVIEW_MODE:
        return {
            "status": "online",
            "game": "NEON RUSH ARENA",
            "version": "3.0",
            "mode": "isolated_preview",
            "integrations": "disabled",
        }

    weekly = weekly_session()
    monthly = monthly_session()

    return {
        "status": "online",
        "game": "NEON RUSH ARENA",
        "version": "3.0",
        "weekly_tournament": {
            "schedule": "Sunday 6:00 PM to Sunday 6:00 PM",
            "timezone": "Africa/Nairobi",
            "entry_price": 0,
            "locked": db.is_weekly_locked(),
            "session": weekly,
        },
        "monthly_tournament": {
            "price_stars": MONTHLY_STARS,
            "expiry": "End of calendar month",
            "session": monthly,
        },
    }


@app.get("/api/paypal/return", response_class=HTMLResponse)
async def paypal_return(token: str = Query(default="")):
    try:
        result = await capture_and_grant(token)
        return HTMLResponse(
            "<html><body style='font-family:Arial;text-align:center;padding:40px'>"
            "<h2>NEON RUSH ARENA</h2><h3>Payment confirmed!</h3>"
            "<p>Your tournament access has been activated. Return to Telegram and reopen the game.</p>"
            "</body></html>"
        )
    except Exception:
        logging.exception("PayPal return capture failed")
        return HTMLResponse(
            "<html><body style='font-family:Arial;text-align:center;padding:40px'>"
            "<h2>NEON RUSH ARENA</h2><h3>Payment not yet confirmed</h3>"
            "<p>Do not pay again immediately. Contact support and provide your PayPal transaction details.</p>"
            "</body></html>", status_code=400
        )


@app.post("/api/paypal/webhook")
async def paypal_webhook(request: Request):
    try:
        event = await request.json()
        if not await verify_webhook(request.headers, event):
            raise HTTPException(status_code=400, detail="Invalid PayPal webhook signature.")
        if event.get("event_type") == "PAYMENT.CAPTURE.COMPLETED":
            resource = event.get("resource") or {}
            order_id = (((resource.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id"))
            if order_id:
                await capture_and_grant(order_id)
        return {"received": True}
    except HTTPException:
        raise
    except Exception:
        logging.exception("PayPal webhook processing failed")
        raise HTTPException(status_code=500, detail="PayPal webhook processing failed.")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/contact")
def public_contact():
    return {
        "whatsapp": db.get_setting(
            "support_whatsapp",
            SUPPORT_WHATSAPP,
        ),
        "email": db.get_setting(
            "support_email",
            SUPPORT_EMAIL,
        ),
    }


# ============================================================
# TELEGRAM PLAYER AUTHENTICATION
# ============================================================

@app.post("/api/auth/telegram")
def telegram_auth(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    uid = int(user["id"])

    weekly = weekly_session()
    monthly = monthly_session()

    weekly_access = db.has_weekly_entry(
        uid,
        weekly["key"],
    )

    monthly_access = db.has_monthly_access(
        uid,
        monthly["key"],
    )
    mega_campaign = mega_tournament.get_status()
    mega_access = mega_tournament.has_access(uid)

    weekly_locked = db.is_weekly_locked()

    contact = {
        "whatsapp": db.get_setting(
            "support_whatsapp",
            SUPPORT_WHATSAPP,
        ),
        "email": db.get_setting(
            "support_email",
            SUPPORT_EMAIL,
        ),
    }

    return {
        "authenticated": True,

        "user": {
            "id": uid,
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
            "display_name": display_name(user),
        },

        "weekly_access": weekly_access,
        "weekly_locked": weekly_locked,
        "weekly_session": weekly,

        "monthly_access": monthly_access,
        "mega_access": mega_access,
        "fan_zone": {
            "status": fan_zone_tournament.get_status().get("status", "active"),
            "has_access": fan_zone_tournament.has_access(uid),
            "paid_members": int(fan_zone_tournament.get_status().get("paid_members", 0)),
            "complimentary_members": int(fan_zone_tournament.get_status().get("complimentary_members", 0)),
            "prize_pool_kes": int(fan_zone_tournament.get_status().get("prize_pool_kes", 0)),
        },
        "capacity_tournaments": {
            kind: {
                "status": capacity_tournaments.get_status(kind).get("status", "waiting"),
                "has_access": capacity_tournaments.has_access(kind, uid),
                "total_members": int(capacity_tournaments.get_status(kind).get("total_members", 0)),
                "target_members": capacity_tournaments.TOURNAMENTS[kind]["target"],
                "entry_price_kes": 50,
                "entry_price_usd": "0.80",
                "entry_price_stars": 50,
            } for kind in ("tournament_10k", "tournament_1k")
        },
        "mega_tournament": {
            "status": mega_campaign.get("status", "waiting"),
            "confirmed_members": int(mega_campaign.get("confirmed_members", 0)),
            "complimentary_members": int(mega_campaign.get("complimentary_members", 0)),
            "total_members": int(mega_campaign.get("total_members", int(mega_campaign.get("confirmed_members", 0)) + int(mega_campaign.get("complimentary_members", 0)))),
            "target_members": mega_tournament.TARGET,
            "entry_price_kes": mega_tournament.ENTRY_KES,
            "started_at": mega_campaign.get("started_at"),
            "ends_at": mega_campaign.get("ends_at"),
        },
        "monthly_session": monthly,
        "monthly_expiry": monthly["end"],

        "weekly": {
            "session": weekly,
            "has_access": weekly_access,
            "locked": weekly_locked,
            "entry_price": 0,
        },

        "monthly": {
            "session": monthly,
            "has_access": monthly_access,
            "entry_price": MONTHLY_STARS,
            "expires_at": monthly["end"],
        },

        "premium": monthly_access,
        "contact": contact,
    }


# ============================================================
# GAME SCORE SUBMISSION
# ============================================================

@app.post("/api/races/start")
def start_race(
    request: RaceStartRequest,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    user = authenticate(x_telegram_init_data)
    uid = int(user["id"])
    mode = request.mode.lower().strip()

    if mode == "weekly":
        session = weekly_session()
        if not db.has_weekly_entry(uid, session["key"]):
            raise HTTPException(status_code=403, detail="Weekly tournament access is required.")
    elif mode == "monthly":
        session = monthly_session()
        if not db.has_monthly_access(uid, session["key"]):
            raise HTTPException(status_code=403, detail="An active monthly membership is required.")
    elif mode in ("tournament_10k", "tournament_1k"):
        campaign = capacity_tournaments.get_status(mode)
        if campaign.get("status") != "active":
            raise HTTPException(status_code=403, detail="This tournament has not reached capacity and started yet.")
        if not capacity_tournaments.has_access(mode, uid):
            raise HTTPException(status_code=403, detail="A confirmed tournament entry is required.")
        session = {"key": capacity_tournaments.TOURNAMENTS[mode]["session_key"]}
    elif mode == "fan_zone":
        campaign = fan_zone_tournament.get_status()
        if campaign.get("status") != "active":
            raise HTTPException(status_code=403, detail="Fan Zone Tournament has finished.")
        if not fan_zone_tournament.has_access(uid):
            raise HTTPException(status_code=403, detail="A confirmed Fan Zone entry is required.")
        session = {"key": fan_zone_tournament.SESSION_KEY}
    elif mode == "mega":
        campaign = mega_tournament.get_status()
        if campaign.get("status") != "active":
            raise HTTPException(status_code=403, detail="The 100K Mega Tournament has not started or has finished.")
        if not mega_tournament.has_access(uid):
            raise HTTPException(status_code=403, detail="A confirmed KSh 35 Mega Tournament entry is required.")
        session = {"key": mega_tournament.SESSION_KEY}
    else:
        raise HTTPException(status_code=400, detail="Race sessions are only available for active tournament entries.")

    race_id = secrets.token_urlsafe(32)
    seed = secrets.randbits(32) or 1
    timing = db.create_race_session(race_id, uid, mode, session["key"], seed=seed)
    return {
        "race_id": race_id,
        "seed": seed,
        "simulation": {"width": 390, "height": 844, "tick_rate": 60, "version": 1},
        "mode": mode,
        "started_at": timing["started_at"].isoformat(),
        "expires_in_seconds": 7200,
    }


def validate_score_plausibility(score, duration):
    """
    Conservative sanity check for the current client game mechanics.
    The game awards at most 100 points per pickup, with pickup spawning
    capped at roughly three per second, plus distance points. A generous
    320 points/second ceiling avoids rejecting plausible legitimate runs.
    This is a screening check, not a substitute for server-authoritative play.
    """
    if duration < 5:
        raise HTTPException(
            status_code=422,
            detail="Race duration is too short to qualify for a tournament score.",
        )

    maximum_plausible = duration * 320 + 100
    if score > maximum_plausible:
        raise HTTPException(
            status_code=422,
            detail=(
                "Score could not be verified against the race duration. "
                "Please replay the tournament normally."
            ),
        )


@app.post("/api/scores")
def submit_score(
    submission: ScoreSubmission,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    uid = int(user["id"])

    mode = submission.mode.lower().strip()

    if mode == "free":
        return {
            "saved": False,
            "score": submission.score,
            "mode": "free",
            "leaderboard": None,
            "player": None,
        }

    if mode not in ("weekly", "monthly", "mega", "tournament_10k", "tournament_1k", "fan_zone"):
        raise HTTPException(
            status_code=400,
            detail="Invalid game mode.",
        )

    if not submission.race_id:
        raise HTTPException(status_code=422, detail="A server-issued race session is required. Please start a new race.")

    race_session = db.get_race_session(submission.race_id)
    if (
        not race_session
        or str(race_session.get("telegram_id")) != str(uid)
        or race_session.get("mode") != mode
        or race_session.get("status") != "active"
    ):
        raise HTTPException(status_code=409, detail="This race session is invalid or has already been submitted. Please start a new race.")

    started_at = race_session.get("started_at")
    if not isinstance(started_at, datetime):
        raise HTTPException(status_code=409, detail="Race start time could not be verified.")

    server_duration = int((utc_now() - started_at).total_seconds())
    if server_duration > 7200:
        raise HTTPException(status_code=410, detail="This race session has expired. Please start a new race.")

    if server_duration < 5:
        raise HTTPException(status_code=422, detail="Race duration is too short to qualify for a tournament score.")

    if not race_session.get("seed"):
        raise HTTPException(status_code=409, detail="This race session does not support verified scoring. Please start a new race.")

    try:
        replay = simulate_race(
            int(race_session["seed"]),
            [item.dict() for item in submission.inputs],
            submission.ticks,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if not replay["ended"] or replay["ticks"] != submission.ticks:
        raise HTTPException(status_code=422, detail="Race history is incomplete or does not match a completed race.")

    # A replay must not run materially faster than real time. Pauses caused
    # by a hidden Telegram WebView are allowed, up to the ticket expiry.
    if server_duration + 5 < (submission.ticks / 60.0):
        raise HTTPException(status_code=422, detail="Race timing could not be verified. Please play a new race.")

    verified_score = replay["score"]
    verified_duration = max(1, round(submission.ticks / 60))

    if mode == "fan_zone":
        campaign = fan_zone_tournament.get_status()
        if campaign.get("status") != "active" or not fan_zone_tournament.has_access(uid):
            raise HTTPException(status_code=403, detail="Fan Zone entry is not active.")
        session = {"key": fan_zone_tournament.SESSION_KEY}
    elif mode in ("tournament_10k", "tournament_1k"):
        campaign = capacity_tournaments.get_status(mode)
        if campaign.get("status") != "active":
            raise HTTPException(status_code=403, detail="This tournament has not started or has finished.")
        if not capacity_tournaments.has_access(mode, uid):
            raise HTTPException(status_code=403, detail="A confirmed tournament entry is required.")
        session = {"key": capacity_tournaments.TOURNAMENTS[mode]["session_key"]}
    elif mode == "mega":
        campaign = mega_tournament.get_status()
        if campaign.get("status") != "active":
            raise HTTPException(status_code=403, detail="The 100K Mega Tournament is not active.")
        if not mega_tournament.has_access(uid):
            raise HTTPException(status_code=403, detail="A confirmed KSh 30 Mega Tournament entry is required.")
        session = {"key": mega_tournament.SESSION_KEY}
    elif mode == "weekly":
        session = weekly_session()

        if not db.has_weekly_entry(uid, session["key"]):
            raise HTTPException(
                status_code=403,
                detail=(
                    "You have not been admitted to "
                    "this week's tournament."
                ),
            )

    else:
        session = monthly_session()

        if not db.has_monthly_access(uid, session["key"]):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Your monthly membership is not active. "
                    "Purchase monthly access through the Telegram bot."
                ),
            )

    if race_session.get("session_key") != session["key"]:
        raise HTTPException(status_code=409, detail="This race belongs to a different tournament period.")

    # Save the verified score and consume its one-use ticket atomically.
    # If Firestore cannot save the score, the transaction rolls back and
    # the player can retry with this same race ticket.
    saved = db.save_verified_score_with_race_session(
        race_id=submission.race_id,
        uid=uid,
        score=verified_score,
        mode=mode,
        session_key=session["key"],
        username=display_name(user),
        duration=verified_duration,
    )

    if not saved:
        raise HTTPException(
            status_code=409,
            detail="This race session is invalid or has already been submitted. Please start a new race.",
        )

    if mode in ("tournament_10k", "tournament_1k"):
        ranked = capacity_tournaments.leaderboard(mode, 1000)
        leaderboard_data = [
            {**item, "rank": position,
             "display_name": item.get("username") or str(item.get("telegram_id"))}
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next((
            {"position": position, "rank": position, "score": item.get("score", 0)}
            for position, item in enumerate(ranked, start=1)
            if str(item.get("telegram_id")) == str(uid)
        ), None)
    elif mode == "fan_zone":
        ranked = fan_zone_tournament.leaderboard(1000)
        leaderboard_data = [
            {**item, "rank": position,
             "display_name": item.get("username") or str(item.get("telegram_id"))}
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next(({"position": position, "rank": position, "score": item.get("score", 0)}
                       for position, item in enumerate(ranked, start=1)
                       if str(item.get("telegram_id")) == str(uid)),
                      {"position": None, "score": 0, "display_name": None})
    elif mode == "mega":
        ranked = mega_tournament.leaderboard(100)
        leaderboard_data = [
            {
                **item,
                "rank": position,
                "display_name": item.get("username") or str(item.get("telegram_id")),
            }
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next((
            {"position": position, "rank": position, "score": item.get("score", 0)}
            for position, item in enumerate(ranked, start=1)
            if str(item.get("telegram_id")) == str(uid)
        ), None)
    else:
        leaderboard_data = build_leaderboard(
            mode,
            session["key"],
            10,
        )
        player = player_rank_data(
            uid,
            mode,
            session["key"],
        )

    return {
        "saved": True,
        "score": verified_score,
        "duration": verified_duration,
        "verification_status": "server_replayed",
        "mode": mode,
        "leaderboard": leaderboard_data,
        "player": player,
        "tournament": session,
    }


# ============================================================
# PUBLIC LEADERBOARD
# ============================================================

@app.get("/api/leaderboard")
def leaderboard(
    mode: str = Query(default="weekly"),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    uid = int(user["id"])

    mode = mode.lower().strip()

    if mode == "weekly":
        session = weekly_session()
        has_access = db.has_weekly_entry(
            uid,
            session["key"],
        )

    elif mode == "monthly":
        session = monthly_session()
        has_access = db.has_monthly_access(
            uid,
            session["key"],
        )
    elif mode in ("tournament_10k", "tournament_1k"):
        campaign = capacity_tournaments.get_status(mode)
        cfg = capacity_tournaments.TOURNAMENTS[mode]
        session = {"key": cfg["session_key"], "status": campaign.get("status"), "ends_at": campaign.get("ends_at")}
        has_access = capacity_tournaments.has_access(mode, uid)
    elif mode == "mega":
        campaign = mega_tournament.get_status()
        session = {"key": mega_tournament.SESSION_KEY, "status": campaign.get("status"), "ends_at": campaign.get("ends_at")}
        has_access = mega_tournament.has_access(uid)
    elif mode == "fan_zone":
        campaign = fan_zone_tournament.get_status()
        session = {"key": fan_zone_tournament.SESSION_KEY, "status": campaign.get("status"), "ends_at": campaign.get("ends_at")}
        has_access = fan_zone_tournament.has_access(uid)
    else:
        raise HTTPException(
            status_code=400,
            detail="Leaderboard mode must be weekly, monthly, mega, tournament_10k, tournament_1k or fan_zone.",
        )

    if mode in ("tournament_10k", "tournament_1k"):
        ranked = capacity_tournaments.leaderboard(mode, 1000)
        data = [
            {**item, "rank": position, "display_name": item.get("username") or str(item.get("telegram_id"))}
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next((
            {"position": position, "rank": position, "score": item.get("score", 0)}
            for position, item in enumerate(ranked, start=1)
            if str(item.get("telegram_id")) == str(uid)
        ), {"position": None, "score": 0, "display_name": None})
    elif mode == "mega":
        ranked = mega_tournament.leaderboard(100)
        data = [
            {**item, "rank": position, "display_name": item.get("username") or str(item.get("telegram_id"))}
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next((
            {"position": position, "rank": position, "score": item.get("score", 0)}
            for position, item in enumerate(ranked, start=1)
            if str(item.get("telegram_id")) == str(uid)
        ), {"position": None, "score": 0, "display_name": None})
    elif mode == "fan_zone":
        ranked = fan_zone_tournament.leaderboard(1000)
        data = [
            {**item, "rank": position,
             "display_name": item.get("username") or str(item.get("telegram_id"))}
            for position, item in enumerate(ranked[:10], start=1)
        ]
        player = next((
            {"position": position, "rank": position, "score": item.get("score", 0)}
            for position, item in enumerate(ranked, start=1)
            if str(item.get("telegram_id")) == str(uid)
        ), {"position": None, "rank": None, "score": 0, "display_name": None})
    else:
        data = build_leaderboard(mode, session["key"], 10)
        player = (
            player_rank_data(uid, mode, session["key"])
            if has_access
            else {"position": None, "score": 0, "display_name": None}
        )

    return {
        "mode": mode,
        "leaderboard": data,
        "player": player,
        "has_access": has_access,
        "tournament": session,
    }


# ============================================================
# PUBLIC TOURNAMENT STATUS
# ============================================================

@app.get("/api/tournament/status")
def tournament_status(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    uid = int(user["id"])

    weekly = weekly_session()
    monthly = monthly_session()
    mega_campaign = mega_tournament.get_status()
    fan_zone_status = fan_zone_tournament.get_status()

    weekly_entries = db.list_weekly_entries(weekly["key"])
    monthly_members = db.list_monthly_members(monthly["key"])

    def count_active_players(records):
        player_ids = set()

        for record in records:
            try:
                player_id = int(record.get("telegram_id"))
            except (TypeError, ValueError):
                continue

            if player_id > 0 and not db.is_banned(player_id):
                player_ids.add(player_id)

        return len(player_ids)

    weekly_count = count_active_players(weekly_entries)
    monthly_count = count_active_players(monthly_members)

    return {
        "weekly": {
            "session": weekly,
            "has_access": db.has_weekly_entry(
                uid,
                weekly["key"],
            ),
            "locked": db.is_weekly_locked(),
            "entry_price": 0,
            "active_players": weekly_count,
        },

        "monthly": {
            "session": monthly,
            "has_access": db.has_monthly_access(
                uid,
                monthly["key"],
            ),
            "entry_price": MONTHLY_STARS,
            "active_players": monthly_count,
        },
        "tournament_10k": {
            "has_access": capacity_tournaments.has_access("tournament_10k", uid),
            **capacity_tournaments.get_status("tournament_10k"),
            "target_members": 10000,
        },
        "tournament_1k": {
            "has_access": capacity_tournaments.has_access("tournament_1k", uid),
            **capacity_tournaments.get_status("tournament_1k"),
            "target_members": 1000,
        },
        "mega": {
            "has_access": mega_tournament.has_access(uid),
            "status": mega_campaign.get("status", "waiting"),
            "confirmed_members": int(mega_campaign.get("confirmed_members", 0)),
            "complimentary_members": int(mega_campaign.get("complimentary_members", 0)),
            "total_members": int(mega_campaign.get("total_members", int(mega_campaign.get("confirmed_members", 0)) + int(mega_campaign.get("complimentary_members", 0)))),
            "target_members": mega_tournament.TARGET,
            "entry_price_kes": mega_tournament.ENTRY_KES,
            "started_at": mega_campaign.get("started_at"),
            "ends_at": mega_campaign.get("ends_at"),
        },
        "fan_zone": {
            "status": fan_zone_status.get("status", "active"),
            "paid_members": int(fan_zone_status.get("paid_members", 0)),
            "complimentary_members": int(fan_zone_status.get("complimentary_members", 0)),
            "total_members": int(fan_zone_status.get("total_members", 0)),
            "prize_pool_kes": int(fan_zone_status.get("prize_pool_kes", 0)),
            "has_access": fan_zone_tournament.has_access(uid),
        },
    }


# ============================================================
# ADMIN ACCESS CHECK
# ============================================================

@app.get("/api/admin/check")
def admin_check(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = require_admin(x_telegram_init_data)

    return {
        "authorized": True,
        "admin": {
            "id": int(user["id"]),
            "name": display_name(user),
        },
    }


# ============================================================
# ADMIN OVERVIEW
# ============================================================

@app.get("/api/admin/overview")
def admin_overview(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    stats = db.get_stats()
    weekly = weekly_session()
    monthly = monthly_session()

    monthly_finances = get_monthly_financial_summary()

    funding_rows = db.list_weekly_funding(weekly["key"])
    prize_rows = db.list_prize_awards("weekly", weekly["key"])

    funding_total = sum(
        float(row.get("amount", 0))
        for row in funding_rows
        if row.get("currency") == "KES"
    )

    prizes_total = sum(
        float(row.get("amount", 0))
        for row in prize_rows
        if row.get("currency") == "KES"
    )

    return {
        "stats": stats,
        "players": stats.get("players", 0),
        "stars_collected": stats.get("stars", 0),

        "weekly": {
            "session": weekly,
            "locked": db.is_weekly_locked(),
            "entries": len(db.list_weekly_entries(weekly["key"])),
            "funding_kes": funding_total,
            "prizes_kes": prizes_total,
        },

        "monthly": {
            "session": monthly,
            "members": len(db.list_monthly_members(monthly["key"])),
            "financials": monthly_finances,
        },

        "admin_id": int(admin["id"]),
    }


# ============================================================
# ADMIN PLAYERS
# ============================================================

@app.get("/api/admin/players")
def admin_players(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    players = db.search_players(q)

    players.sort(
        key=lambda player: str(
            player.get("created_at", "")
        ),
        reverse=True,
    )

    result = []

    for player in players[:limit]:
        uid = player.get("telegram_id")

        result.append({
            "telegram_id": int(uid),
            "username": player.get("username"),
            "first_name": player.get("first_name"),
            "last_name": player.get("last_name"),
            "banned": bool(player.get("banned", False)),
            "created_at": player.get("created_at"),
            "best_score": get_player_best_score(uid),
        })

    return {"players": json_safe(result)}


# ============================================================
# ADMIN CONTACT INDIVIDUAL PLAYER
# ============================================================

@app.post("/api/admin/players/contact")
async def admin_contact_player(
    action: AdminContactPlayerAction,
    request: Request,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    message = action.message.strip()

    if not message:
        raise HTTPException(status_code=422, detail="Message cannot be empty.")

    player = db.get_user(uid)
    if not player:
        raise HTTPException(
            status_code=404,
            detail="Player not found. Ask the player to open the bot first.",
        )

    bot_application = getattr(request.app.state, "bot_application", None)
    if not bot_application or not bot_application.bot:
        raise HTTPException(
            status_code=503,
            detail="Telegram bot is not currently available. Please try again later.",
        )

    try:
        await bot_application.bot.send_message(
            chat_id=uid,
            text=message,
            disable_web_page_preview=True,
        )
    except TelegramError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "Telegram could not deliver this message. The player may not "
                "have started the bot or may have blocked it. "
                "Please verify the User ID and try again."
            ),
        ) from exc

    record_admin_action(
        admin["id"],
        "CONTACT_PLAYER",
        uid,
        f"Private Telegram message sent ({len(message)} characters).",
    )

    return {
        "success": True,
        "sent": True,
        "telegram_id": uid,
        "message": "Private message sent successfully.",
    }


# ============================================================
# ADMIN WEEKLY ENTRIES
# ============================================================

@app.get("/api/admin/entries")
def admin_entries(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    session = weekly_session()
    entries = db.list_weekly_entries(session["key"])

    result = []

    for entry in entries:
        uid = entry.get("telegram_id")
        player = db.get_user(uid) or {}

        result.append({
            **entry,
            "telegram_id": uid,
            "username": player.get("username") or "",
            "first_name": player.get("first_name") or "",
            "last_name": player.get("last_name") or "",
            "display_name": (
                " ".join(filter(None, [
                    player.get("first_name"),
                    player.get("last_name")
                ]))
                or player.get("username")
                or str(uid)
            ),
            "admitted_by": entry.get("granted_by") or "",
            "created_at": entry.get("granted_at") or "",
        })

    return {
        "session": session,
        "locked": db.is_weekly_locked(),
        "entries": json_safe(result),
    }


# ============================================================
# ADMIN WEEKLY DIAGNOSTIC
# ============================================================

@app.get("/api/admin/weekly-diagnostic")
def admin_weekly_diagnostic(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    diagnostic = db.weekly_entries_diagnostic()

    return {
        "current_session": weekly_session(),
        "weekly_entries_total": diagnostic.get(
            "weekly_entries_total", 0
        ),
        "weekly_entries_current": diagnostic.get(
            "weekly_entries_current", 0
        ),
        "legacy_entries_total": 0,
        "legacy_entries_current": 0,
        "weekly_session_records": diagnostic.get(
            "weekly_session_records", []
        ),
        "legacy_session_records": [],
        "note": "Legacy paid daily tournament has been removed.",
    }


# ============================================================
# ADMIN GRANT WEEKLY ENTRY
# ============================================================

@app.post("/api/admin/grant")
def admin_grant(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)

    player = db.get_user(uid)

    if not player:
        raise HTTPException(
            status_code=404,
            detail="Player not found. Ask the player to open the game first.",
        )

    session = weekly_session()

    if db.has_weekly_entry(uid, session["key"]):
        raise HTTPException(
            status_code=409,
            detail="This player already has weekly tournament access.",
        )

    db.grant_weekly_entry(
        uid,
        session["key"],
        int(admin["id"]),
    )

    record_admin_action(
        admin["id"],
        "GRANT_WEEKLY_ENTRY",
        uid,
        "Weekly tournament " + session["key"],
    )

    return {
        "success": True,
        "message": "Weekly tournament access granted.",
        "telegram_id": uid,
        "session": session["key"],
    }


# ============================================================
# ADMIN REVOKE WEEKLY ENTRY
# ============================================================

@app.post("/api/admin/revoke")
def admin_revoke(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)

    session = weekly_session()

    removed = db.revoke_weekly_entry(
        uid,
        session["key"],
    )

    if not removed:
        raise HTTPException(
            status_code=404,
            detail="No weekly tournament entry was found.",
        )

    record_admin_action(
        admin["id"],
        "REVOKE_WEEKLY_ENTRY",
        uid,
        "Weekly tournament " + session["key"],
    )

    return {
        "success": True,
        "message": "Weekly tournament access revoked.",
    }


# ============================================================
# ADMIN WEEKLY LOCK / UNLOCK
# ============================================================

@app.post("/api/admin/weekly/lock")
def admin_weekly_lock(
    action: WeeklyLockAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    db.set_weekly_locked(
        action.locked,
        admin["id"],
    )

    record_admin_action(
        admin["id"],
        "SET_WEEKLY_LOCK",
        None,
        "Weekly locked: " + str(action.locked),
    )

    return {
        "success": True,
        "locked": action.locked,
    }


# ============================================================
# ADMIN MONTHLY MEMBERS
# ============================================================

@app.get("/api/admin/monthly/members")
def admin_monthly_members(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    session = monthly_session()
    members = db.list_monthly_members(session["key"])

    result = []

    for member in members:
        uid = member.get("telegram_id")
        player = db.get_user(uid) or {}

        result.append({
            **member,
            "telegram_id": uid,
            "username": player.get("username") or "",
            "first_name": player.get("first_name") or "",
            "last_name": player.get("last_name") or "",
            "display_name": (
                " ".join(filter(None, [
                    player.get("first_name"),
                    player.get("last_name")
                ]))
                or player.get("username")
                or str(uid)
            ),
            "starts_at": member.get("granted_at") or "",
            "payment_id": member.get("payment_id") or "",
            "granted_by": member.get("granted_by") or "",
        })

    return {
        "session": session,
        "members": json_safe(result),
    }


# ============================================================
# ADMIN GRANT MONTHLY ACCESS
# ============================================================

@app.post("/api/admin/monthly/grant")
def admin_monthly_grant(
    action: MonthlyGrantAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    uid = int(action.telegram_id)

    if not db.get_user(uid):
        raise HTTPException(
            status_code=404,
            detail="Player not found.",
        )

    session = monthly_session()

    db.grant_monthly_access(
        uid,
        session["key"],
        int(admin["id"]),
    )

    record_admin_action(
        admin["id"],
        "GRANT_MONTHLY_ACCESS",
        uid,
        "Monthly membership " + session["key"],
    )

    return {
        "success": True,
        "message": "Monthly access granted.",
        "expires_at": session["end"],
    }


# ============================================================
# ADMIN REVOKE MONTHLY ACCESS
# ============================================================

@app.post("/api/admin/monthly/revoke")
def admin_monthly_revoke(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    uid = int(action.telegram_id)
    session = monthly_session()

    removed = db.revoke_monthly_access(
        uid,
        session["key"],
    )

    if not removed:
        raise HTTPException(
            status_code=404,
            detail="No monthly membership was found.",
        )

    record_admin_action(
        admin["id"],
        "REVOKE_MONTHLY_ACCESS",
        uid,
        "Monthly membership " + session["key"],
    )

    return {
        "success": True,
        "message": "Monthly access revoked.",
    }


# ============================================================
# ADMIN WEEKLY FUNDING
# ============================================================

@app.get("/api/admin/weekly/funding")
def admin_weekly_funding(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    session = weekly_session()

    rows = db.list_weekly_funding(session["key"])

    total_by_currency = {}

    for row in rows:
        currency = row.get("currency", "KES")

        total_by_currency[currency] = (
            total_by_currency.get(currency, 0)
            + float(row.get("amount", 0))
        )

    return {
        "session": session,
        "funding": json_safe(rows),
        "totals": total_by_currency,
    }


@app.post("/api/admin/weekly/funding")
def admin_add_weekly_funding(
    action: WeeklyFundingAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    session = weekly_session()

    funding_id = db.add_weekly_funding(
        session_key=session["key"],
        admin_id=int(admin["id"]),
        amount=action.amount,
        currency=action.currency.upper(),
        funding_source=action.funding_source,
        reference=action.reference,
        notes=action.notes,
    )

    record_admin_action(
        admin["id"],
        "ADD_WEEKLY_PRIZE_FUNDING",
        None,
        f"{action.amount} {action.currency}",
    )

    return {
        "success": True,
        "funding_id": funding_id,
    }


# ============================================================
# ADMIN MONTHLY FINANCIALS
# ============================================================

@app.get("/api/admin/monthly/financials")
def admin_monthly_financials(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    return get_monthly_financial_summary()


# ============================================================
# ADMIN PRIZES
# ============================================================


@app.get("/api/admin/prize-pool/preview")
def admin_prize_pool_preview(
    period_type: str = Query(default="weekly"),
    period_key: str = Query(..., min_length=1, max_length=40),
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    require_admin(x_telegram_init_data)
    period_type = period_type.lower().strip()
    if period_type not in ("weekly", "monthly"):
        raise HTTPException(status_code=400, detail="Invalid tournament type.")
    current = db.current_weekly_session() if period_type == "weekly" else db.current_month_key()
    calculation = db.calculate_prize_pool(period_type, period_key)
    existing = db.list_prize_awards(period_type, period_key)
    return json_safe({
        **calculation,
        "is_closed": period_key != current,
        "already_generated": bool(existing),
        "existing_awards": existing,
        "eligible_currency": "KES",
        "eligible_provider": "mpesa",
        "note": "Only settled M-Pesa receipts are included. Telegram Stars and complimentary entries are excluded from the KES pool.",
    })


@app.post("/api/admin/prize-pool/generate")
def admin_generate_prize_pool(
    period_type: str = Query(...),
    period_key: str = Query(..., min_length=1, max_length=40),
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    admin = require_admin(x_telegram_init_data)
    period_type = period_type.lower().strip()
    if period_type not in ("weekly", "monthly"):
        raise HTTPException(status_code=400, detail="Invalid tournament type.")
    current = db.current_weekly_session() if period_type == "weekly" else db.current_month_key()
    if period_key == current:
        raise HTTPException(status_code=409, detail="The tournament period is still active.")
    try:
        calculation = db.create_calculated_prize_awards(period_type, period_key, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    record_admin_action(
        admin["id"], "GENERATE_PRIZE_AWARDS", None,
        f"{period_type} {period_key}: {calculation['prize_pool_kes']} KES prize pool"
    )
    return json_safe({"success": True, **calculation})


@app.get("/api/admin/prizes")
def admin_prizes(
    period_type: str = Query(default=""),
    period_key: str = Query(default=""),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    if period_type and period_type not in ("weekly", "monthly"):
        raise HTTPException(
            status_code=400,
            detail="Invalid prize period.",
        )

    awards = db.list_prize_awards(
        period_type or None,
        period_key or None,
    )
    for award in awards:
        player = db.get_user(award.get("telegram_id")) or {}
        phone = str(player.get("mpesa_payout_phone") or "")
        award["payout_phone_verified"] = bool(
            player.get("mpesa_phone_verified") and phone
        )
        award["payout_phone_masked"] = (
            "••••••" + phone[-4:] if phone else "Not verified"
        )
    return {"awards": json_safe(awards)}


@app.post("/api/admin/prizes")
def admin_create_prize(
    action: PrizeAwardAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    if action.period_type not in ("weekly", "monthly"):
        raise HTTPException(
            status_code=400,
            detail="Prize period must be weekly or monthly.",
        )

    if not db.get_user(action.telegram_id):
        raise HTTPException(
            status_code=404,
            detail="Prize winner was not found.",
        )

    award_id = db.save_prize_award(
        period_type=action.period_type,
        period_key=action.period_key,
        position=action.position,
        telegram_id=action.telegram_id,
        amount=action.amount,
        currency=action.currency.upper(),
        notes=action.notes,
    )

    record_admin_action(
        admin["id"],
        "CREATE_PRIZE_AWARD",
        action.telegram_id,
        (
            f"{action.period_type} {action.period_key}, "
            f"position {action.position}"
        ),
    )

    return {
        "success": True,
        "award_id": award_id,
    }


@app.post("/api/admin/prizes/{award_id}/paid")
def admin_mark_prize_paid(
    award_id: str,
    action: PrizePaidAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    changed = db.mark_prize_paid(
        award_id,
        action.payment_reference,
        action.notes,
    )

    if not changed:
        raise HTTPException(
            status_code=404,
            detail="Prize record not found.",
        )

    record_admin_action(
        admin["id"],
        "MARK_PRIZE_PAID",
        None,
        f"Prize award {award_id}",
    )

    return {
        "success": True,
        "message": "Prize payout recorded.",
    }


# ============================================================
# ADMIN PERFORMANCE
# ============================================================

@app.get("/api/admin/performance")
def admin_performance(
    mode: str = Query(default="weekly"),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    mode = mode.lower().strip()

    if mode == "weekly":
        session = weekly_session()

    elif mode == "monthly":
        session = monthly_session()

    else:
        raise HTTPException(
            status_code=400,
            detail="Mode must be weekly or monthly.",
        )

    scores = db.get_tournament_ranking(
    mode=mode,
    session_key=session["key"],
    limit=100
)
    return {
        "mode": mode,
        "session": session,
        "top_scores": json_safe(scores),
        "top_five": json_safe(scores[:5]),
    }


# ============================================================
# ADMIN M-PESA TRANSACTIONS
# ============================================================

@app.get("/api/admin/mpesa")
def admin_mpesa_transactions(
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)
    rows = db.list_mpesa_transactions(limit)
    result = []
    for row in rows:
        uid = row.get("telegram_id")
        user = db.get_user(uid) or {}
        result.append({
            **row,
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
        })
    return {"transactions": json_safe(result)}


# ============================================================
# ADMIN PAYMENTS
# ============================================================

@app.get("/api/admin/payments")
def admin_payments(
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    payments = db.list_payments(limit)

    result = []

    for payment in payments:
        uid = payment.get("telegram_id")
        user = db.get_user(uid) or {}

        result.append({
            **payment,
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
        })

    return {"payments": json_safe(result)}


# ============================================================
# ADMIN GAME HISTORY
# ============================================================

@app.get("/api/admin/history")
def admin_history(
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    history = []

    for mode in ("weekly", "monthly"):
        periods = db.list_tournament_periods(mode, 500)

        for period in periods:
            key = period.get("period_key")

            scores = db.list_tournament_scores(
                mode,
                key,
                500,
            )

            for score in scores:
                history.append({
                    "telegram_id": score.get("telegram_id"),
                    "display_name": score.get("username"),
                    "score": score.get("score"),
                    "mode": mode,
                    "day_key": key,
                    "created_at": score.get("created_at"),
                })

    history.sort(
        key=lambda item: str(item.get("created_at", "")),
        reverse=True,
    )

    return {"games": json_safe(history[:limit])}


# ============================================================
# ADMIN TOURNAMENT HISTORY
# ============================================================

def validate_history_period_type(period_type):
    period_type = period_type.lower().strip()

    if period_type not in ("weekly", "monthly"):
        raise HTTPException(
            status_code=400,
            detail="Period type must be weekly or monthly.",
        )

    return period_type


@app.get("/api/admin/history/summary")
def admin_tournament_history_summary(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    return json_safe(
        db.get_tournament_history_summary()
    )


@app.get("/api/admin/history/periods")
def admin_tournament_history_periods(
    period_type: str = Query(default="weekly"),
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    period_type = validate_history_period_type(period_type)

    periods = db.list_tournament_periods(
        period_type,
        limit,
    )

    return {
        "period_type": period_type,
        "periods": json_safe(periods),
    }


@app.get("/api/admin/history/{period_type}/{period_key}")
def admin_tournament_history_detail(
    period_type: str,
    period_key: str,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    period_type = validate_history_period_type(period_type)

    if not period_key or len(period_key) > 30:
        raise HTTPException(
            status_code=400,
            detail="Invalid tournament period key.",
        )

    history = db.get_tournament_history(
        period_type,
        period_key,
    )

    if not history:
        raise HTTPException(
            status_code=404,
            detail="Tournament history was not found.",
        )

    return json_safe(history)


# ============================================================
# ADMIN BANNED PLAYERS
# ============================================================

@app.get("/api/admin/banned")
def admin_banned(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    return {
        "players": json_safe(
            db.list_banned_players()
        ),
    }


# ============================================================
# ADMIN BAN PLAYER
# ============================================================

@app.post("/api/admin/ban")
def admin_ban(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)

    if uid in get_admin_ids():
        raise HTTPException(
            status_code=403,
            detail="An administrator cannot be banned.",
        )

    if not db.get_user(uid):
        raise HTTPException(
            status_code=404,
            detail="Player not found.",
        )

    db.set_banned(uid, True, admin["id"])

    record_admin_action(
        admin["id"],
        "BAN_PLAYER",
        uid,
        "Player banned by administrator",
    )

    return {
        "success": True,
        "message": "Player banned.",
    }


# ============================================================
# ADMIN UNBAN PLAYER
# ============================================================

@app.post("/api/admin/unban")
def admin_unban(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)

    if not db.get_user(uid):
        raise HTTPException(
            status_code=404,
            detail="Player not found.",
        )

    db.set_banned(uid, False, admin["id"])

    record_admin_action(
        admin["id"],
        "UNBAN_PLAYER",
        uid,
        "Player unbanned by administrator",
    )

    return {
        "success": True,
        "message": "Player unbanned.",
    }


# ============================================================
# ADMIN ACTIVITY LOG
# ============================================================

@app.get("/api/admin/activity")
def admin_activity(
    limit: int = Query(default=100, ge=1, le=500),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    return {
        "activity": json_safe(
            db.list_admin_activity(limit)
        ),
    }


# ============================================================
# ADMIN TOURNAMENT INFORMATION
# ============================================================

@app.get("/api/admin/tournament")
def admin_tournament(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    return {
        "weekly": {
            "name": "NEON RUSH Weekly Tournament",
            "entry_price_KES": 25,
            "timezone": "Africa/Nairobi",
            "schedule": "Sunday 6:00 PM to Sunday 6:00 PM",
            "session": weekly_session(),
            "locked": db.is_weekly_locked(),
            "admission": "Administrator controlled",
            "winners": 5,
        },

        "monthly": {
            "name": "NEON RUSH Monthly Premium Tournament",
            "entry_price_stars": MONTHLY_STARS,
            "timezone": "Africa/Nairobi",
            "schedule": "Calendar month",
            "session": monthly_session(),
            "prize_percentage": MONTHLY_PRIZE_PERCENTAGE,
            "retained_percentage": MONTHLY_RETAINED_PERCENTAGE,
            "winners": 5,
        },
    }


# ============================================================
# ADMIN 10K AND 1K CAPACITY TOURNAMENTS
# ============================================================

@app.get("/api/admin/fan-zone")
def admin_fan_zone(x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    require_admin(x_telegram_init_data)
    status = fan_zone_tournament.get_status()
    members = []
    for snap in db.db().collection("fan_zone_members").stream():
        item = snap.to_dict() or {}
        uid = item.get("telegram_id") or snap.id
        player = db.get_user(uid) or {}
        members.append({**item, "telegram_id": str(uid), "username": player.get("username") or "",
                        "first_name": player.get("first_name") or ""})
    return json_safe({**status, "members": members, "leaderboard": fan_zone_tournament.leaderboard(1000)})


@app.post("/api/admin/fan-zone/duration")
def admin_set_fan_zone_duration(action: CapacityTournamentDurationAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    try:
        status = fan_zone_tournament.set_duration(action.hours, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record_admin_action(admin["id"], "SET_FAN_ZONE_DURATION", None, f"Duration set to {action.hours} hours")
    return json_safe({"success": True, **status})


@app.post("/api/admin/fan-zone/members/grant")
def admin_grant_fan_zone_member(action: AdminPlayerAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    if not db.get_user(uid):
        raise HTTPException(status_code=404, detail="Player not found. Ask the player to open the game first.")
    if not fan_zone_tournament.grant_admin_access(uid, admin["id"]):
        raise HTTPException(status_code=409, detail="Player already has access or Fan Zone has finished.")
    record_admin_action(admin["id"], "GRANT_FAN_ZONE", uid, "Complimentary, prize-eligible entry; excluded from paid prize pool.")
    return {"success": True, "telegram_id": uid}


@app.post("/api/admin/fan-zone/members/revoke")
def admin_revoke_fan_zone_member(action: AdminPlayerAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    uid = str(int(action.telegram_id))
    ref = db.db().collection("fan_zone_members").document(uid)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Player has no Fan Zone access.")
    member = snap.to_dict() or {}
    if member.get("source") == "mpesa":
        raise HTTPException(status_code=409, detail="Paid access cannot be revoked through this action.")
    ref.delete()
    status = fan_zone_tournament.get_status()
    complimentary = max(0, int(status.get("complimentary_members", 0)) - 1)
    paid = int(status.get("paid_members", 0))
    db.db().collection("fan_zone_tournament").document("current").set({
        "complimentary_members": complimentary,
        "total_members": paid + complimentary}, merge=True)
    record_admin_action(admin["id"], "REVOKE_FAN_ZONE", uid, "Complimentary access revoked.")
    return {"success": True, "telegram_id": uid}


@app.get("/api/admin/capacity-tournaments/{kind}")
def admin_capacity_tournament(kind: str, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    require_admin(x_telegram_init_data)
    try:
        cfg = capacity_tournaments.TOURNAMENTS[kind]
        status = capacity_tournaments.get_status(kind)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    return json_safe({**status, "kind": kind, "name": cfg["name"],
        "target_members": cfg["target"], "entry_price_kes": cfg["entry_kes"],
        "entry_price_usd": cfg["entry_usd"], "entry_price_stars": cfg["entry_stars"],
        "prizes": cfg["prizes"],
        "remaining_members": max(0, cfg["target"] - int(status.get("total_members", 0)))})



@app.post("/api/admin/capacity-tournaments/{kind}/duration")
def admin_set_capacity_duration(kind: str, action: CapacityTournamentDurationAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    try:
        status = capacity_tournaments.set_duration(kind, action.hours, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record_admin_action(admin["id"], "SET_" + kind.upper() + "_DURATION", None,
        f"Initial run time set to {action.hours} hours")
    return json_safe({"success": True, **status})


@app.post("/api/admin/capacity-tournaments/{kind}/extend")
def admin_extend_capacity_duration(kind: str, action: CapacityTournamentDurationAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    try:
        status = capacity_tournaments.extend_duration(kind, action.hours, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record_admin_action(admin["id"], "EXTEND_" + kind.upper() + "_DURATION", None,
        f"Extended live tournament by {action.hours} hours")
    return json_safe({"success": True, **status})


@app.get("/api/admin/capacity-tournaments/{kind}/members")
def admin_capacity_tournament_members(kind: str, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    require_admin(x_telegram_init_data)
    try:
        members = capacity_tournaments.list_members(kind, 10000)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    result = []
    for member in members:
        uid = member.get("telegram_id") or member.get("id")
        player = db.get_user(uid) or {}
        result.append({**member, "telegram_id": str(uid),
            "username": player.get("username") or "",
            "first_name": player.get("first_name") or "",
            "membership_type": "Complimentary (admin)" if member.get("source") == "admin" else "Paid"})
    return json_safe({"members": result, "count": len(result)})


@app.post("/api/admin/capacity-tournaments/{kind}/members/grant")
def admin_grant_capacity_member(kind: str, action: AdminPlayerAction, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    if not db.get_user(uid):
        raise HTTPException(status_code=404, detail="Player not found. Ask the player to open the game first.")
    try:
        granted = capacity_tournaments.grant_admin_access(kind, uid, admin["id"])
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    if not granted:
        current = capacity_tournaments.get_status(kind)
        if capacity_tournaments.has_access(kind, uid):
            raise HTTPException(status_code=409, detail="This player already has tournament access.")
        if current.get("status") == "finished":
            raise HTTPException(status_code=409, detail="This tournament has finished; no additional entries can be granted.")
        raise HTTPException(status_code=409, detail="The complimentary entry could not be granted. Please refresh and try again.")
    record_admin_action(admin["id"], "GRANT_" + kind.upper(), uid,
        "Complimentary entry counts toward capacity and is prize eligible.")
    return {"success": True, "telegram_id": uid, "message": "Complimentary entry granted and counted toward tournament capacity. Player is prize eligible."}


@app.post("/api/admin/capacity-tournaments/{kind}/members/revoke")
def admin_revoke_capacity_member(kind: str, action: AdminPlayerAction, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    try:
        removed = capacity_tournaments.revoke_access(kind, uid)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    if not removed:
        raise HTTPException(status_code=404, detail="This player has no access to this tournament.")
    record_admin_action(admin["id"], "REVOKE_" + kind.upper(), uid,
        "Tournament access removed; payment history retained.")
    return {"success": True, "telegram_id": uid, "message": "Tournament access revoked. Payment history retained."}


@app.post("/api/admin/capacity-tournaments/{kind}/reservations/release")
def admin_release_capacity_reservation(kind: str, action: AdminReservationReleaseAction, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    admin = require_admin(x_telegram_init_data)
    try:
        capacity_tournaments._config(kind)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    pending_ref = db.db().collection("mpesa_transactions").document(action.pending_transaction_id)
    pending = pending_ref.get()
    if not pending.exists:
        raise HTTPException(status_code=404, detail="Pending M-Pesa transaction not found.")
    pdata = pending.to_dict() or {}
    if str(pdata.get("telegram_id")) != str(action.telegram_id) or pdata.get("payment_type") != kind:
        raise HTTPException(status_code=400, detail="Transaction does not match this player and tournament.")
    if pdata.get("status") not in ("pending", "initiated", "failed", "review_required"):
        raise HTTPException(status_code=409, detail="Only unresolved transactions can be reconciled.")
    released = capacity_tournaments.release_slot(
        kind, action.telegram_id, reason="admin_released",
        expected_checkout_id=action.pending_transaction_id,
    )
    if not released:
        raise HTTPException(status_code=409, detail="Matching reservation was not found or was already resolved.")
    record_admin_action(admin["id"], "RELEASE_RESERVATION_" + kind.upper(), action.telegram_id,
        "Pending transaction " + action.pending_transaction_id + "; reason: " + action.reason)
    return {"success": True, "message": "Reservation released. This does not cancel or refund an M-Pesa payment; verify transaction status before taking further action."}


@app.get("/api/admin/capacity-tournaments/{kind}/leaderboard")
def admin_capacity_tournament_leaderboard(kind: str, x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data")):
    require_admin(x_telegram_init_data)
    try:
        scores = capacity_tournaments.leaderboard(kind, 1000)
        prizes = capacity_tournaments.TOURNAMENTS[kind]["prizes"]
    except (ValueError, KeyError):
        raise HTTPException(status_code=404, detail="Unknown tournament.")
    winners = []
    for position, item in enumerate(scores[:5], start=1):
        player = db.get_user(item.get("telegram_id")) or {}
        winners.append({"position": position, "telegram_id": item.get("telegram_id"),
            "username": player.get("username") or item.get("username"),
            "score": item.get("score", 0), "prize_kes": prizes[position-1]["amount_kes"],
            "award_status": "pending_manual_review"})
    return json_safe({"top_five": winners, "scored_players": len(scores)})


# ============================================================
# ADMIN 100K MEGA TOURNAMENT
# ============================================================

@app.get("/api/admin/mega-tournament")
def admin_mega_tournament(
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    require_admin(x_telegram_init_data)
    status = mega_tournament.get_status()
    return json_safe({
        **status,
        "target_members": mega_tournament.TARGET,
        "entry_price_kes": mega_tournament.ENTRY_KES,
        "prizes": mega_tournament.PRIZES,
        "remaining_members": max(0, mega_tournament.TARGET - int(status.get("total_members", status.get("confirmed_members", 0)))),
        "automatic_start": True,
        "manual_start_enabled": False,
    })


@app.get("/api/admin/mega-tournament/members")
def admin_mega_tournament_members(
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    require_admin(x_telegram_init_data)
    members = mega_tournament.list_members(2000)
    result = []
    for member in members:
        uid = member.get("telegram_id") or member.get("id")
        player = db.get_user(uid) or {}
        result.append({
            **member,
            "telegram_id": str(uid),
            "username": player.get("username") or "",
            "first_name": player.get("first_name") or "",
            "membership_source": member.get("source") or "legacy_paid",
            "membership_type": "Complimentary (admin)" if (
                member.get("source") == "admin" or member.get("admin_granted")
            ) else "Paid",
        })
    return json_safe({"members": result, "count": len(result)})


@app.post("/api/admin/mega-tournament/members/grant")
def admin_grant_mega_member(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    if not db.get_user(uid):
        raise HTTPException(
            status_code=404,
            detail="Player not found. Ask the player to open the game first.",
        )
    if not mega_tournament.grant_admin_access(uid, admin["id"]):
        raise HTTPException(status_code=409, detail="This player already has Mega Tournament access.")
    record_admin_action(
        admin["id"], "GRANT_MEGA_TOURNAMENT_ACCESS", uid,
        "Complimentary Mega Tournament access; included in total-member launch count but excluded from paid revenue.",
    )
    return {
        "success": True,
        "message": "Complimentary access granted and counted toward the 100,000 total-player launch target. No payment was collected.",
        "telegram_id": uid,
    }


@app.post("/api/admin/mega-tournament/members/revoke")
def admin_revoke_mega_member(
    action: AdminPlayerAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    admin = require_admin(x_telegram_init_data)
    uid = int(action.telegram_id)
    removed = mega_tournament.revoke_access(uid)
    if not removed:
        raise HTTPException(status_code=404, detail="This player has no Mega Tournament access.")
    record_admin_action(
        admin["id"], "REVOKE_MEGA_TOURNAMENT_ACCESS", uid,
        "Removed Mega Tournament access; payment history retained.",
    )
    return {
        "success": True,
        "message": "Mega Tournament access revoked. Payment history was not deleted.",
        **removed,
    }


@app.post("/api/admin/mega-tournament/duration")
def admin_set_mega_duration(
    action: MegaTournamentDurationAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    admin = require_admin(x_telegram_init_data)
    try:
        status = mega_tournament.set_duration(action.hours, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record_admin_action(admin["id"], "SET_MEGA_TOURNAMENT_DURATION", None, f"{action.hours} hours")
    return json_safe({"success": True, **status})


@app.post("/api/admin/mega-tournament/extend")
def admin_extend_mega_tournament(
    action: MegaTournamentDurationAction,
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    admin = require_admin(x_telegram_init_data)
    try:
        result = mega_tournament.extend_time(action.hours, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record_admin_action(admin["id"], "EXTEND_MEGA_TOURNAMENT", None, f"{action.hours} hours")
    return json_safe({"success": True, **result})


@app.get("/api/admin/mega-tournament/leaderboard")
def admin_mega_tournament_leaderboard(
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
):
    require_admin(x_telegram_init_data)
    scores = mega_tournament.leaderboard(100)
    winners = []
    for position, item in enumerate(scores[:5], start=1):
        prize = mega_tournament.PRIZES[position - 1]["amount_kes"]
        player = db.get_user(item.get("telegram_id")) or {}
        winners.append({
            "position": position,
            "telegram_id": item.get("telegram_id"),
            "username": player.get("username") or item.get("username"),
            "score": item.get("score", 0),
            "prize_kes": prize,
            "award_status": "pending_manual_review",
        })
    return json_safe({"top_five": winners, "scored_players": len(scores)})


# ============================================================
# ADMIN SETTINGS
# ============================================================

@app.get("/api/admin/settings")
def admin_settings(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)

    settings = db.list_settings()

    return {
        "settings": settings,
        "timezone": "Africa/Nairobi",
        "monthly_price_stars": MONTHLY_STARS,
        "monthly_prize_percentage": MONTHLY_PRIZE_PERCENTAGE,
        "monthly_retained_percentage": MONTHLY_RETAINED_PERCENTAGE,

        "whatsapp": db.get_setting(
            "support_whatsapp",
            SUPPORT_WHATSAPP,
        ),

        "email": db.get_setting(
            "support_email",
            SUPPORT_EMAIL,
        ),
    }


@app.post("/api/admin/settings/contact")
def admin_update_contact(
    action: ContactSettingsAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)

    db.set_setting(
        "support_whatsapp",
        action.whatsapp.strip(),
        admin["id"],
    )

    db.set_setting(
        "support_email",
        action.email.strip(),
        admin["id"],
    )

    record_admin_action(
        admin["id"],
        "UPDATE_CONTACT_SETTINGS",
        None,
        "Support contact details updated",
    )

    return {
        "success": True,
        "whatsapp": action.whatsapp.strip(),
        "email": action.email.strip(),
    }


# ============================================================
# PLAYER NOTIFICATION PREFERENCES AND ADMIN BROADCASTS
# ============================================================

class NotificationPreferencesAction(BaseModel):
    tournament_alerts: bool
    winner_alerts: bool
    daily_reminders: bool
    announcements: bool


class NotificationBroadcastAction(BaseModel):
    message: str = Field(min_length=1, max_length=3500)
    category: str = Field(default="announcement", max_length=20)


@app.get("/api/notifications/preferences")
def player_notification_preferences(
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    return {
        "preferences": notification_service.get_preferences(int(user["id"])),
    }


@app.post("/api/notifications/preferences")
def update_player_notification_preferences(
    action: NotificationPreferencesAction,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    user = authenticate(x_telegram_init_data)
    preferences = notification_service.set_preferences(
        int(user["id"]),
        action.model_dump(),
    )
    if preferences is None:
        raise HTTPException(status_code=404, detail="Player profile not found.")
    return {"success": True, "preferences": preferences}


@app.get("/api/admin/notifications")
def admin_notification_logs(
    limit: int = Query(default=50, ge=1, le=200),
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    require_admin(x_telegram_init_data)
    rows = list(
        db.db().collection("notification_events")
        .order_by("updated_at", direction="DESCENDING")
        .limit(limit)
        .stream()
    )
    return {
        "events": json_safe([
            {"id": row.id, **(row.to_dict() or {})}
            for row in rows
        ]),
    }


@app.post("/api/admin/notifications/broadcast")
async def admin_notification_broadcast(
    action: NotificationBroadcastAction,
    request: Request,
    x_telegram_init_data: str = Header(
        default="",
        alias="X-Telegram-Init-Data",
    ),
):
    admin = require_admin(x_telegram_init_data)
    category = action.category.strip().lower()
    if category not in ("announcement", "service"):
        raise HTTPException(
            status_code=400,
            detail="Category must be announcement or service.",
        )
    application = getattr(request.app.state, "bot_application", None) if request else None
    if application is None:
        raise HTTPException(
            status_code=503,
            detail="Telegram bot is not running. Try again when the service is online.",
        )
    try:
        result = await notification_service.send_admin_broadcast(
            application,
            action.message.strip(),
            category,
            int(admin["id"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True, **result}
