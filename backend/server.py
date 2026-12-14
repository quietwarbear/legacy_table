from fastapi import FastAPI, APIRouter, HTTPException, Depends, status, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, HTMLResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import PyMongoError
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict, EmailStr, model_validator
from typing import List, Optional
from contextlib import asynccontextmanager
import asyncio
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timezone, timedelta

from email_service import send_email_background, welcome_email_html, gift_code_email_html, verify_email_html
from owner_alerts import (
    ensure_owner_alert_indexes,
    alert_from_revenuecat,
    alert_stripe_subscription,
    alert_stripe_gift,
)
import ga4
import sso_guard
from voice_storage import (
    VoiceStorageError,
    VoiceStorageNotConfigured,
    delete_voice_audio,
    get_voice_audio,
    put_voice_audio,
    voice_storage_configured,
    voice_storage_key,
)
from photo_storage import (
    PhotoStorageError,
    PhotoStorageNotConfigured,
    decode_photo_entry,
    delete_photo,
    get_photo,
    photo_storage_configured,
    photo_storage_key,
    put_photo,
)
import jwt
import jwt as pyjwt
import bcrypt
import json
import httpx
import base64
from openai import AsyncOpenAI
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from cryptography.hazmat.backends import default_backend

from recipe_imports import (
    ImportFailure,
    RecipeImportRequest,
    RecipeImportResult,
    accept_recipe_import,
    delete_family_with_import_tombstones,
    ensure_recipe_import_indexes,
    reconcile_recipe_import,
    tombstone_imported_recipe,
    validate_hash_key,
)

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# JWT Configuration
JWT_SECRET = os.environ['JWT_SECRET']
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_HOURS = 24 * 7  # 7 days

@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await client.admin.command("ping")
        logger.info("Database connection OK")
    except PyMongoError as e:
        logger.error("Database connection failed at startup: type=%s message=%s", type(e).__name__, e)
    try:
        # One-time SSO handoff codes are valid 5 min; TTL on the BSON `expires_at` date
        # lets Mongo auto-purge spent/expired codes so the collection never grows unbounded.
        await db.sso_codes.create_index("expires_at", expireAfterSeconds=0)
        await db.sso_codes.create_index("code_digest", unique=True, sparse=True)
        await db.users.create_index("email_normalized", unique=True, sparse=True)
        # Recipe lists filter by family and sort by created_at; without this index
        # Mongo sorts in memory and fails with QueryExceededMemoryLimitNoDiskUseAllowed
        # once the collection outgrows the 32MB sort limit. Backward traversal also
        # covers the ascending sort used for cookbook printing.
        await db.recipes.create_index([("family_id", 1), ("created_at", -1)])
        # Every <img> render hits /api/photos/{token}; without this multikey
        # index each photo request would collection-scan recipes.
        await db.recipes.create_index("photo_meta.token", sparse=True)
        await ensure_recipe_import_indexes(db)
        await ensure_owner_alert_indexes(db)
    except PyMongoError as e:
        logger.warning("Could not establish security indexes: type=%s", type(e).__name__)
    # Weekly family prompt — the push retention loop. No-ops every tick
    # unless FIREBASE_SERVICE_ACCOUNT is configured.
    prompt_task = asyncio.create_task(weekly_prompt_loop())
    yield
    prompt_task.cancel()
    client.close()

# Crash reporting — enabled only when SENTRY_DSN is set in the environment
# (Railway service variables). No DSN, no SDK, no behavior change.
def _privacy_safe_sentry_event(event, _hint):
    request_data = event.get("request") or {}
    url = str(request_data.get("url") or "")
    sensitive = (
        "/api/recipe-imports" in url
        or "/api/auth/sso-" in url
        or "/api/auth/exchange" in url
    )
    if sensitive:
        request_data["url"] = url.split("?", 1)[0]
        request_data["data"] = "[Filtered]"
        request_data["query_string"] = ""
        request_data["cookies"] = "[Filtered]"
        request_data["headers"] = {
            key: "[Filtered]" if key.lower() in {"authorization", "cookie"} else value
            for key, value in (request_data.get("headers") or {}).items()
        }
        event["request"] = request_data
        event.pop("breadcrumbs", None)
        event.pop("extra", None)
        for span in event.get("spans") or []:
            span.pop("data", None)
    return event


_sentry_dsn = os.environ.get("SENTRY_DSN", "")
if _sentry_dsn:
    import sentry_sdk

    sentry_sdk.init(
        dsn=_sentry_dsn,
        traces_sample_rate=0.2,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        send_default_pii=False,
        include_local_variables=False,
        before_send=_privacy_safe_sentry_event,
    )

# Create the main app
app = FastAPI(lifespan=lifespan)
api_router = APIRouter(prefix="/api")
security = HTTPBearer()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    force=True,
)
logger = logging.getLogger(__name__)

# Maximum request body size: 50MB (for large base64 image payloads)
MAX_REQUEST_BODY_SIZE = 50 * 1024 * 1024  # 50MB

# Middleware to check request body size before processing
class LargeBodyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Check Content-Length header for size validation
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                size = int(content_length)
                if size > MAX_REQUEST_BODY_SIZE:
                    logger.warning(
                        "Request body too large path=%s size=%d max=%d",
                        request.url.path,
                        size,
                        MAX_REQUEST_BODY_SIZE
                    )
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": (
                                f"Request body too large ({size / (1024*1024):.1f}MB). "
                                f"Maximum size is {MAX_REQUEST_BODY_SIZE // (1024*1024)}MB. "
                                "Please reduce the number of photos or use smaller images."
                            )
                        }
                    )
            except ValueError:
                pass
        
        # Let the request proceed - FastAPI will handle body reading
        return await call_next(request)

# Exception handlers: log server faults (5xx) at error level so they reach
# Sentry; log client errors (4xx) at warning level so they stay in the console
# as breadcrumbs but don't create Sentry issues. A 404 for a deleted recipe or
# a 401 on a stale token is expected behavior, not a fault to page on.
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    log = logger.error if exc.status_code >= 500 else logger.warning
    log("HTTPException path=%s status=%s detail=%s", request.url.path, exc.status_code, exc.detail)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors() if hasattr(exc, "errors") else []
    for err in errors:
        if err.get("type") == "json_invalid":
            ctx = err.get("ctx", {})
            error_msg = ctx.get("error", "Unknown JSON error")
            logger.warning(
                "JSON decode error path=%s type=%s ctx=%s loc=%s",
                request.url.path,
                err.get("type"),
                ctx,
                err.get("loc", []),
            )
            
            # Check if it's an unterminated string (likely from truncated body)
            if "Unterminated string" in str(error_msg) or "unterminated" in str(error_msg).lower():
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": (
                            "Request body appears to be truncated or too large. "
                            "Please reduce the number of photos or use smaller images. "
                            "Maximum request size is 50MB."
                        )
                    },
                )
            
            # Check Content-Length to see if body might be too large
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    size_mb = int(content_length) / (1024 * 1024)
                    if size_mb > 40:  # Close to our 50MB limit
                        return JSONResponse(
                            status_code=422,
                            content={
                                "detail": (
                                    f"Request body is very large ({size_mb:.1f}MB). "
                                    "Please reduce the number of photos or compress images before uploading."
                                )
                            },
                        )
                except ValueError:
                    pass
            
            return JSONResponse(
                status_code=422,
                content={
                    "detail": (
                        "Invalid JSON in request body. Please check that all text fields are properly formatted "
                        "and try reducing the number or size of photos."
                    )
                },
            )
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, RequestValidationError):
        return await request_validation_exception_handler(request, exc)
    if isinstance(exc, PyMongoError):
        logger.exception(
            "Database error path=%s type=%s message=%s",
            request.url.path, type(exc).__name__, str(exc)
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "Database unavailable. Please try again later."}
        )
    logger.exception("Unhandled exception path=%s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})

# CORS Configuration - must be added before routers
_cors_origins_raw = os.environ.get('CORS_ORIGINS', 'http://localhost:3000,http://localhost:8000')
_cors_origins = [o.strip() for o in _cors_origins_raw.split(',') if o.strip()]
logger.info(f"CORS origins configured: {_cors_origins}")

# Add middleware for large body handling (must be before CORS)
app.add_middleware(LargeBodyMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# ===================== OPENAI CLIENT =====================
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# ===================== CREDIT SYSTEM =====================

# Monthly credit allocation per subscription tier
TIER_CREDITS = {
    None: 3,               # Free tier — enough to try AI features
    "heritage": 15,        # Heritage Keeper
    "legacy": 50,          # Legacy Collection
    "family_legacy": 50,   # Family Legacy (gift, web-only, 1 year + printed cookbook)
}

# Voice keepsakes included with a free account; any paid tier is unlimited.
FREE_TIER_VOICE_KEEPSAKES = 3

# Recipes included with a free account; any paid tier is unlimited.
#
# The cap exists because free previously gave away the whole product —
# unlimited storage meant the keeper of the recipes never needed to pay.
# It applies only to accounts created on or after the cutoff. Anyone who
# signed up under the unlimited promise keeps it: "your recipes are yours"
# is the trust this product is built on, and retroactively walling a
# family's own archive would spend that trust to collect a few upgrades.
# Existing recipes are NEVER hidden, locked or deleted for anyone — the cap
# only declines the creation of a new one.
FREE_TIER_RECIPE_LIMIT = 25
FREE_TIER_RECIPE_LIMIT_START = "2026-09-20"


def free_recipe_cap_applies(user: dict) -> bool:
    """True when this user's account is subject to the free recipe cap."""
    if user.get("subscription_tier"):
        return False
    created = user.get("created_at") or ""
    # A missing or unparseable created_at means an old account — grandfather it.
    return str(created)[:10] >= FREE_TIER_RECIPE_LIMIT_START if created else False

# Credit costs per AI feature (used when features are built)
CREDIT_COSTS = {
    "recipe_scan": 1,       # AI recipe scanner (OCR + LLM)
    "voice_to_recipe": 2,   # Voice-to-recipe (STT + LLM)
    "ai_share_asset": 1,    # AI-generated share image
}


def get_credits_for_tier(tier: Optional[str]) -> int:
    """Return monthly credit allocation for a subscription tier."""
    return TIER_CREDITS.get(tier, TIER_CREDITS[None])


def next_refresh_date() -> str:
    """Return an ISO timestamp 30 days from now (next credit refresh)."""
    return (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()


async def refresh_credits_if_needed(user: dict) -> dict:
    """Check if credits need refreshing; if so, reset balance and return updated user."""
    refresh_at = user.get("credits_refresh_at")
    if refresh_at:
        try:
            refresh_dt = datetime.fromisoformat(refresh_at)
            if refresh_dt.tzinfo is None:
                refresh_dt = refresh_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) < refresh_dt:
                return user  # Not yet time to refresh
        except (ValueError, TypeError):
            pass  # Invalid date — refresh now

    # Time to refresh credits
    tier = user.get("subscription_tier")
    new_balance = get_credits_for_tier(tier)
    new_refresh = next_refresh_date()

    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"credits_balance": new_balance, "credits_refresh_at": new_refresh}}
    )
    user["credits_balance"] = new_balance
    user["credits_refresh_at"] = new_refresh
    return user


async def consume_credit(user: dict, feature: str) -> dict:
    """
    Deduct credits for using an AI feature.
    Raises HTTPException if insufficient credits.
    Returns updated user dict.
    """
    cost = CREDIT_COSTS.get(feature, 1)
    # Auto-refresh if needed before checking balance
    user = await refresh_credits_if_needed(user)
    balance = user.get("credits_balance", 0)

    if balance < cost:
        tier = user.get("subscription_tier")
        raise HTTPException(
            status_code=403,
            detail={
                "error": "insufficient_credits",
                "credits_balance": balance,
                "credits_needed": cost,
                "message": (
                    f"This feature costs {cost} credit{'s' if cost > 1 else ''}. "
                    f"You have {balance} remaining. "
                    + ("Upgrade your plan for more credits each month." if not tier else "Credits refresh on your billing cycle.")
                ),
            }
        )

    new_balance = balance - cost
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"credits_balance": new_balance}}
    )
    user["credits_balance"] = new_balance
    logger.info("Credit consumed: user=%s feature=%s cost=%d remaining=%d", user["id"], feature, cost, new_balance)
    return user


# ===================== MODELS =====================

class UserCreate(BaseModel):
    name: str
    email: EmailStr
    password: str
    nickname: Optional[str] = None
    # Value of the browser's `_ga` cookie, when the frontend forwards it.
    # Lets the server-side sign_up join the same GA4 session as the ad click.
    ga_client_id: Optional[str] = None

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class GoogleAuthRequest(BaseModel):
    credential: str  # Google ID token from GSI

class AppleAuthRequest(BaseModel):
    id_token: str
    full_name: Optional[str] = ""
    email: Optional[str] = ""

class FacebookAuthRequest(BaseModel):
    access_token: str  # Facebook short-lived access token from the iOS SDK

class UserUpdate(BaseModel):
    nickname: Optional[str] = None
    avatar: Optional[str] = None  # Base64 encoded image

class UserResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    nickname: Optional[str] = None
    email: str
    avatar: Optional[str] = None
    family_id: Optional[str] = None
    role: Optional[str] = None
    subscription_tier: Optional[str] = None  # "heritage" | "legacy" | None
    credits_balance: int = 0
    credits_refresh_at: Optional[str] = None  # ISO datetime of next refresh
    # False only for password accounts that haven't confirmed their address.
    # None (older accounts, Google/Apple/Facebook) is treated as verified.
    email_verified: Optional[bool] = None
    created_at: str

class TokenResponse(BaseModel):
    token: str
    user: UserResponse

# Notification Models
class NotificationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    user_id: str
    type: str  # "new_recipe", "comment", etc.
    message: str
    recipe_id: Optional[str] = None
    from_user_name: str
    is_read: bool
    created_at: str

# Notification V1 Models (New family-scoped notification system)
class NotificationV1Response(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    user_id: str
    family_id: str
    type: str  # "recipe_added", "comment_added", "photo_added"
    payload: dict  # Light metadata like recipe_id, author_name
    is_read: bool
    created_at: str

class VoiceNote(BaseModel):
    """The original recording of the cook explaining the recipe — the
    keepsake the brand promises to keep. Stored alongside the recipe like
    photos are (base64 in Mongo); served publicly via /listen/{token}."""
    audio: str  # Base64 encoded audio
    format: str = "mp4"  # mp4 | m4a | wav | webm
    duration_seconds: Optional[int] = None


class RecipeCreate(BaseModel):
    title: str
    ingredients: List[str]
    instructions: str
    story: Optional[str] = None  # Optional story behind the recipe
    # Base64/data-URI uploads. Stored in the photo bucket, never in the doc
    # (unless PHOTO/VOICE_BUCKET_* are unset — dev fallback embeds as before).
    photos: List[str] = []
    cooking_time: int  # minutes
    servings: int
    category: str
    difficulty: str  # easy, medium, hard
    voice_note: Optional[VoiceNote] = None

class RecipeUpdate(BaseModel):
    title: Optional[str] = None
    ingredients: Optional[List[str]] = None
    instructions: Optional[str] = None
    story: Optional[str] = None
    # Mixed list on edit: /api/photos/{token} URLs for photos being kept,
    # base64/data URIs for new uploads. Order is the display order.
    photos: Optional[List[str]] = None
    cooking_time: Optional[int] = None
    servings: Optional[int] = None
    category: Optional[str] = None
    difficulty: Optional[str] = None

class RecipeResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    family_id: Optional[str] = None  # NEW: Optional for backward compatibility
    title: str
    ingredients: List[str]
    instructions: str
    story: Optional[str] = None
    photos: List[str]
    cooking_time: int
    servings: int
    category: str
    difficulty: str
    author_id: str
    author_name: str
    created_at: str
    holiday_tags: List[str] = []
    # Voice keepsake: the audio itself is never serialized in API responses
    # (extra="ignore" drops the raw voice_note subdoc); clients get the flag
    # and the public listen token instead.
    voice_token: Optional[str] = None
    has_voice_note: bool = False

    @model_validator(mode="after")
    def _derive_has_voice_note(self):
        self.has_voice_note = bool(self.voice_token)
        return self

# Comment Models
class CommentCreate(BaseModel):
    text: str

class CommentResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    recipe_id: str
    user_id: str
    user_name: str
    text: str
    created_at: str

# Family Models
class FamilyCreate(BaseModel):
    name: str
    description: Optional[str] = None

class FamilyUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    cover_image: Optional[str] = None

class FamilyResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    owner_id: str
    invite_code: str
    metadata: Optional[dict] = None
    created_at: str

class FamilyJoinRequest(BaseModel):
    invite_code: str

class FamilyTransferKeeperRequest(BaseModel):
    new_keeper_id: str

class DeleteAccountRequest(BaseModel):
    email: EmailStr

class FamilyMemberResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    nickname: Optional[str] = None
    email: str
    avatar: Optional[str] = None
    role: str
    joined_at: Optional[str] = None  # Will use created_at from user as proxy

# ===================== AUTH HELPERS =====================

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))

def create_token(user_id: str) -> str:
    payload = {
        "user_id": user_id,
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRATION_HOURS)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

# Email verification gate. Password signups start with email_verified=False
# and can only reach these paths until they click the link we send them.
# Older accounts (no field) and Google/Apple/Facebook sign-ins pass.
EMAIL_VERIFICATION_EXEMPT_PATHS = {
    "/api/auth/me",
    "/api/auth/verify/resend",
}
EMAIL_UNVERIFIED_DETAIL = (
    "Please verify your email to continue. Check your inbox for the link we sent, "
    "or request a new one."
)


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), request: Request = None):
    # `request` is injected by FastAPI when used as a dependency; direct
    # callers pass only credentials, and then the gate applies to every path.
    try:
        token = credentials.credentials
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("user_id")
        if not user_id:
            logger.warning("Auth failed: token missing user_id")
            raise HTTPException(status_code=401, detail="Invalid token")
        
        user = await db.users.find_one({"id": user_id}, {"_id": 0})
        if not user:
            logger.warning("Auth failed: user_id=%s not found", user_id)
            raise HTTPException(status_code=401, detail="User not found")

        # Family Legacy gifts run one year; lazily downgrade on expiry so no
        # scheduler is needed (cheap string compare on the hot path).
        if user.get("subscription_tier") == "family_legacy":
            expires = user.get("gift_expires_at")
            if expires and expires < datetime.now(timezone.utc).isoformat():
                await db.users.update_one(
                    {"id": user_id},
                    {"$unset": {"subscription_tier": "", "gift_expires_at": ""},
                     "$set": {"credits_balance": TIER_CREDITS[None],
                              "credits_refresh_at": next_refresh_date()}})
                user.pop("subscription_tier", None)
                user.pop("gift_expires_at", None)
                user["credits_balance"] = TIER_CREDITS[None]

        path = request.url.path if request is not None else ""
        if user.get("email_verified") is False and path not in EMAIL_VERIFICATION_EXEMPT_PATHS:
            raise HTTPException(status_code=403, detail=EMAIL_UNVERIFIED_DETAIL)

        return user
    except jwt.ExpiredSignatureError:
        logger.warning("Auth failed: token expired")
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError as e:
        logger.warning("Auth failed: invalid token - %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")

# ===================== NOTIFICATION V1 HELPERS =====================

async def create_notification_v1(
    family_id: str,
    notification_type: str,
    payload: dict,
    exclude_user_id: Optional[str] = None
):
    """
    Silently create v1 notifications for all family members.
    This function only writes to the database - no external push notifications are sent.
    
    Args:
        family_id: The family ID to create notifications for
        notification_type: Type of notification (e.g., "recipe_added", "comment_added", "photo_added")
        payload: Light metadata dictionary (e.g., {"recipe_id": "...", "author_name": "..."})
        exclude_user_id: Optional user ID to exclude from notifications (e.g., the author)
    """
    if not family_id:
        # Don't create notifications if there's no family
        return
    
    # Get all family members
    query = {"family_id": family_id}
    if exclude_user_id:
        query["id"] = {"$ne": exclude_user_id}
    
    family_members = await db.users.find(
        query,
        {"_id": 0, "id": 1}
    ).to_list(100)
    
    if not family_members:
        return
    
    # Create notification records for each family member
    notifications = []
    for member in family_members:
        notification_doc = {
            "id": str(uuid.uuid4()),
            "user_id": member["id"],
            "family_id": family_id,
            "type": notification_type,
            "payload": payload,
            "is_read": False,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        notifications.append(notification_doc)
    
    # Insert all notifications silently (no external push)
    if notifications:
        await db.notifications_v1.insert_many(notifications)

# ===================== AUTH ROUTES =====================

EMAIL_VERIFY_TTL = timedelta(hours=48)


async def issue_email_verification(user_id: str, address: str, name: str) -> None:
    """Store (replacing any earlier) a verification token and send the link.
    Best-effort: a failure is logged and never breaks signup."""
    try:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        await db.email_verifications.update_one(
            {"user_id": user_id},
            {"$set": {
                "user_id": user_id,
                "email": address,
                "token": token,
                "created_at": now.isoformat(),
                "expires_at": (now + EMAIL_VERIFY_TTL).isoformat(),
            }},
            upsert=True,
        )
        verify_url = f"{PUBLIC_API_BASE}/api/auth/verify/{token}"
        send_email_background(address, "Verify your email for Legacy Table", verify_email_html(name, verify_url))
    except Exception:
        logger.exception("Failed to issue email verification for user %s", user_id)


def _verify_page(title: str, message: str, button_label: str, post_action: Optional[str] = None) -> str:
    if post_action:
        cta = (f'<form method="post" action="{post_action}" style="margin:24px 0 0;">'
               f'<button type="submit" style="background:#92400E;color:#fff;border:none;padding:14px 28px;'
               f'border-radius:12px;font-weight:bold;font-size:16px;cursor:pointer;">{button_label}</button></form>')
    else:
        cta = (f'<div style="margin:24px 0 0;"><a href="{PUBLIC_WEB_BASE}/home" style="background:#92400E;color:#fff;'
               f'padding:14px 28px;border-radius:12px;text-decoration:none;font-weight:bold;font-size:16px;">{button_label}</a></div>')
    return ('<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{title} · Legacy Table</title></head>'
            '<body style="margin:0;background:#FDF8F0;font-family:Georgia,serif;color:#3b2a1a;">'
            '<div style="max-width:480px;margin:48px auto;background:#fff;border:1px solid #eadfcd;border-radius:16px;padding:36px 28px;text-align:center;">'
            '<p style="font-size:14px;letter-spacing:2px;text-transform:uppercase;color:#92400E;margin:0 0 12px;">Legacy Table</p>'
            f'<h1 style="font-size:26px;margin:0 0 12px;">{title}</h1>'
            f'<p style="font-size:16px;line-height:1.6;margin:0;">{message}</p>{cta}</div></body></html>')


def _verification_expired(doc: dict) -> bool:
    raw = doc.get("expires_at")
    if not raw:
        return False
    try:
        exp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp < datetime.now(timezone.utc)


_VERIFY_EXPIRED_MSG = "This link is no longer valid. Open Legacy Table and sign in to get a new one."


@api_router.post("/auth/verify/resend")
async def resend_email_verification(user: dict = Depends(get_current_user)):
    """Re-send the verification link to the signed-in user, if still unverified."""
    if user.get("email_verified") is not False:
        return {"ok": True, "already_verified": True}
    await issue_email_verification(user["id"], user["email"], user.get("name", ""))
    return {"ok": True}


@api_router.get("/auth/verify/{token}", response_class=HTMLResponse)
async def verify_email_confirm(token: str):
    """Confirmation page. A bare GET (mail scanners prefetch links) never
    verifies anyone; the button POSTs."""
    doc = await db.email_verifications.find_one({"token": token}, {"_id": 0})
    if not doc or _verification_expired(doc):
        return HTMLResponse(_verify_page("Link expired", _VERIFY_EXPIRED_MSG, "Open Legacy Table"), status_code=404)
    return HTMLResponse(_verify_page(
        "Verify your email",
        "Click below to confirm your email and finish setting up your Legacy Table account.",
        "Verify my email",
        post_action=f"/api/auth/verify/{token}",
    ))


@api_router.post("/auth/verify/{token}", response_class=HTMLResponse)
async def verify_email(token: str):
    doc = await db.email_verifications.find_one({"token": token}, {"_id": 0})
    if not doc or _verification_expired(doc):
        return HTMLResponse(_verify_page("Link expired", _VERIFY_EXPIRED_MSG, "Open Legacy Table"), status_code=404)
    user = await db.users.find_one({"id": doc["user_id"]}, {"_id": 0})
    if user:
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {"email_verified": True, "email_verified_at": datetime.now(timezone.utc).isoformat()}},
        )
        if user.get("email_verified") is False:
            # Welcome lands only once we know a real person owns this inbox.
            send_email_background(user["email"], "Welcome to Legacy Table", welcome_email_html(user.get("name", "")))
    await db.email_verifications.delete_one({"token": token})
    return HTMLResponse(_verify_page(
        "You're verified!",
        "Your email is confirmed. Head back to Legacy Table — your table is ready.",
        "Open Legacy Table",
    ))


@api_router.post("/auth/register", response_model=TokenResponse)
async def register(user_data: UserCreate):
    # Check if user exists
    existing = await db.users.find_one({"email": user_data.email.lower()})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Create user
    user_id = str(uuid.uuid4())
    initial_credits = get_credits_for_tier(None)  # Free tier credits
    credits_refresh = next_refresh_date()
    user_doc = {
        "id": user_id,
        "name": user_data.name,
        "nickname": user_data.nickname,
        "email": user_data.email.lower(),
        "email_normalized": user_data.email.lower(),
        "password_hash": hash_password(user_data.password),
        "avatar": None,
        "credits_balance": initial_credits,
        "credits_refresh_at": credits_refresh,
        "ga_client_id": user_data.ga_client_id or None,
        "email_verified": False,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.users.insert_one(user_doc)

    # Verify first; the welcome email goes out once they confirm.
    await issue_email_verification(user_id, user_doc["email"], user_data.name)

    # GA4 sign_up, server-side: the web tag misses signups that complete in
    # the mobile app or after the tab is backgrounded.
    ga4.track_sign_up(user_id, method="email", ga_client_id=user_data.ga_client_id or "")

    token = create_token(user_id)
    user_response = UserResponse(
        id=user_id,
        name=user_data.name,
        nickname=user_data.nickname,
        email=user_data.email.lower(),
        avatar=None,
        family_id=None,  # New users start without a family
        role=None,        # New users start without a role
        credits_balance=initial_credits,
        credits_refresh_at=credits_refresh,
        email_verified=False,
        created_at=user_doc["created_at"]
    )
    return TokenResponse(token=token, user=user_response)


class SSOExchangeRequest(BaseModel):
    email: str
    secret: str
    name: str = ""


@api_router.post("/auth/exchange", response_model=TokenResponse)
async def auth_exchange(payload: SSOExchangeRequest):
    """Retired because it returned a session without a single-use authorization code."""
    raise HTTPException(status_code=410, detail="Direct SSO exchange is retired")


class SSOCodeRequest(BaseModel):
    email: str
    secret: str
    name: str = ""
    audience: str
    origin: str


class SSORedeemRequest(BaseModel):
    code: str
    audience: str
    origin: str


SSO_AUDIENCE = "legacy_table"
SSO_ALLOWED_SOURCE_ORIGINS = frozenset({"https://www.heykindred.org"})
SSO_LANDING_ORIGIN = "https://legacytable.app"


def _sso_code_digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


async def _find_or_create_sso_user(email: str, name: str) -> dict:
    """Canonically reconcile one legacy account, and fail on ambiguity."""
    exact_pattern = re.compile(rf"^{re.escape(email)}$", re.IGNORECASE)
    candidates = await db.users.find(
        {"$or": [{"email_normalized": email}, {"email": exact_pattern}]},
        {"_id": 0},
    ).to_list(length=2)
    distinct_ids = {candidate.get("id") for candidate in candidates if candidate.get("id")}
    if len(distinct_ids) > 1:
        raise HTTPException(status_code=409, detail="SSO identity is ambiguous.")
    if candidates:
        user = candidates[0]
        try:
            await db.users.update_one(
                {"id": user["id"]},
                {"$set": {"email": email, "email_normalized": email}},
            )
        except DuplicateKeyError as exc:
            raise HTTPException(status_code=409, detail="SSO identity is ambiguous.") from exc
        user["email"] = email
        user["email_normalized"] = email
        return user

    user = {
        "id": str(uuid.uuid4()),
        "name": name or email.split("@")[0],
        "nickname": None,
        "email": email,
        "email_normalized": email,
        "password_hash": None,
        "avatar": None,
        "auth_provider": "ubuntu-sso",
        "credits_balance": get_credits_for_tier(None),
        "credits_refresh_at": next_refresh_date(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await db.users.insert_one(dict(user))
    except DuplicateKeyError as exc:
        raise HTTPException(status_code=409, detail="SSO identity is ambiguous.") from exc
    # Arrived from Kindred, not from a campaign — its own bucket so cross-app
    # handoffs never get counted as acquisition.
    ga4.track_sign_up(user["id"], method="ubuntu_sso")
    return user


@api_router.post("/auth/sso-code")
async def sso_mint_code(payload: SSOCodeRequest, response: Response):
    """Mint a short-lived, single-use SSO handoff code (server-to-server, secret-gated).

    A trusted sibling product (Kindred) calls this to start a cross-product 'jump'. The
    code — not a session token — goes in the jump URL and is redeemed once via /sso-redeem.
    """
    response.headers["Cache-Control"] = "no-store, max-age=0"
    expected = os.environ.get("UBUNTU_SSO_SECRET", "")
    if not expected or not hmac.compare_digest(payload.secret, expected):
        raise HTTPException(status_code=403, detail="Invalid SSO secret")
    if payload.audience != SSO_AUDIENCE or payload.origin not in SSO_ALLOWED_SOURCE_ORIGINS:
        raise HTTPException(status_code=403, detail="SSO handoff is not authorized.")
    email = (payload.email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email is required")

    try:
        await db.users.create_index("email_normalized", unique=True, sparse=True)
        await db.sso_codes.create_index("code_digest", unique=True, sparse=True)
    except PyMongoError as exc:
        raise HTTPException(status_code=503, detail="Cross-product sign-in is unavailable.") from exc

    user = await _find_or_create_sso_user(email, payload.name)

    code = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    await db.sso_codes.insert_one({
        "code_digest": _sso_code_digest(code),
        "user_id": user["id"],
        "audience": payload.audience,
        "origin": payload.origin,
        "expires_at": now + timedelta(minutes=5),
        "used": False,
        "created_at": now,
    })
    return {"code": code, "expires_in": 300}


@api_router.post("/auth/sso-redeem", response_model=TokenResponse)
async def sso_redeem_code(payload: SSORedeemRequest, request: Request, response: Response):
    """Redeem a single-use SSO code for a Legacy Table session. No secret needed — the
    code itself is the one-time credential."""
    response.headers["Cache-Control"] = "no-store, max-age=0"
    now = datetime.now(timezone.utc)
    if (
        payload.audience != SSO_AUDIENCE
        or payload.origin != SSO_LANDING_ORIGIN
        or request.headers.get("origin", "") != SSO_LANDING_ORIGIN
        or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", payload.code or "")
    ):
        raise HTTPException(status_code=400, detail="This sign-in link is invalid or already used.")
    rec = await db.sso_codes.find_one_and_update(
        {
            "code_digest": _sso_code_digest(payload.code),
            "audience": SSO_AUDIENCE,
            "used": False,
            "expires_at": {"$gt": now},
        },
        {"$set": {"used": True, "used_at": now}, "$unset": {"code_digest": ""}},
        projection={"_id": 0},
        return_document=ReturnDocument.BEFORE,
    )
    if not rec:
        raise HTTPException(status_code=400, detail="This sign-in link is invalid or already used.")

    user = await db.users.find_one({"id": rec["user_id"]})
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    user = await refresh_credits_if_needed(user)
    token = create_token(user["id"])
    user_response = UserResponse(
        id=user["id"],
        name=user.get("name", ""),
        nickname=user.get("nickname"),
        email=user["email"],
        avatar=user.get("avatar"),
        family_id=user.get("family_id"),
        role=user.get("role"),
        subscription_tier=user.get("subscription_tier"),
        credits_balance=user.get("credits_balance", 0),
        credits_refresh_at=user.get("credits_refresh_at"),
        email_verified=user.get("email_verified"),
        created_at=user["created_at"],
    )
    return TokenResponse(token=token, user=user_response)


@api_router.post("/federation/open-kindred")
async def lt_open_kindred(user: dict = Depends(get_current_user)):
    """Start an 'Open in Kindred' jump from Legacy Table. Mints a single-use code at
    Kindred (shared secret) and returns the jump URL — only a one-time code in the URL."""
    if not sso_guard.email_proven(user):
        raise HTTPException(status_code=403, detail=sso_guard.UNVERIFIED_MESSAGE)
    kindred_api = os.environ.get("KINDRED_API_URL", "https://kindred-production-badd.up.railway.app/api").rstrip("/")
    kindred_web = os.environ.get("KINDRED_WEB_URL", "https://www.heykindred.org").rstrip("/")
    secret = os.environ.get("UBUNTU_SSO_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Cross-product sign-in isn't configured.")
    email = (user.get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=400, detail="Your account has no email to carry over.")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{kindred_api}/auth/sso-code",
                json={
                    "email": email,
                    "secret": secret,
                    "name": user.get("name", ""),
                    "audience": "kindred",
                    "origin": SSO_LANDING_ORIGIN,
                },
                follow_redirects=False,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Cross-product sign-in is temporarily unavailable.") from exc
    if resp.is_redirect or resp.status_code != 200:
        raise HTTPException(status_code=502, detail="Cross-product sign-in was declined.")
    code = resp.json().get("code")
    if not code:
        raise HTTPException(status_code=502, detail="Kindred returned no code.")
    return {"url": f"{kindred_web}/sso?code={code}"}


@api_router.post("/auth/login", response_model=TokenResponse)
async def login(credentials: UserLogin):
    user = await db.users.find_one({"email": credentials.email.lower()}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.get("password_hash"):
        raise HTTPException(status_code=400, detail="This account uses Google Sign-In. Please sign in with Google.")
    if not verify_password(credentials.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Auto-refresh credits if needed
    user = await refresh_credits_if_needed(user)
    token = create_token(user["id"])
    user_response = UserResponse(
        id=user["id"],
        name=user["name"],
        nickname=user.get("nickname"),
        email=user["email"],
        avatar=user.get("avatar"),
        family_id=user.get("family_id"),
        role=user.get("role"),
        subscription_tier=user.get("subscription_tier"),
        credits_balance=user.get("credits_balance", 0),
        credits_refresh_at=user.get("credits_refresh_at"),
        email_verified=user.get("email_verified"),
        created_at=user["created_at"]
    )
    return TokenResponse(token=token, user=user_response)

@api_router.post("/auth/google", response_model=TokenResponse)
async def google_auth(body: GoogleAuthRequest):
    """Verify Google ID token and login or register the user."""
    google_client_id = os.environ.get("GOOGLE_CLIENT_ID")
    google_ios_client_id = os.environ.get("GOOGLE_IOS_CLIENT_ID")
    allowed_google_client_ids = {
        client_id
        for client_id in [google_client_id, google_ios_client_id]
        if client_id
    }

    # Legacy Table native iOS client ID fallback so mobile sign-in can work
    # even if the optional env var has not been added in Railway yet.
    allowed_google_client_ids.add(
        "229052236659-h4op49fi71nktbtrtp0vjdemaaputub7.apps.googleusercontent.com"
    )

    if not google_client_id:
        raise HTTPException(status_code=500, detail="Google auth not configured")

    # Verify the ID token with Google
    async with httpx.AsyncClient() as http_client:
        resp = await http_client.get(
            f"https://oauth2.googleapis.com/tokeninfo?id_token={body.credential}"
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Google token")

    google_info = resp.json()
    # Verify audience matches our client ID
    if google_info.get("aud") not in allowed_google_client_ids:
        raise HTTPException(status_code=401, detail="Token audience mismatch")

    email = google_info["email"].lower()
    name = google_info.get("name", email.split("@")[0])
    picture = google_info.get("picture")

    # Check if user exists
    user = await db.users.find_one({"email": email}, {"_id": 0})

    if user:
        # Existing user — log them in
        user = await refresh_credits_if_needed(user)
        token = create_token(user["id"])
        user_response = UserResponse(
            id=user["id"],
            name=user["name"],
            nickname=user.get("nickname"),
            email=user["email"],
            avatar=user.get("avatar"),
            family_id=user.get("family_id"),
            role=user.get("role"),
            subscription_tier=user.get("subscription_tier"),
            credits_balance=user.get("credits_balance", 0),
            credits_refresh_at=user.get("credits_refresh_at"),
            created_at=user["created_at"]
        )
    else:
        # New user — register with Google info (no password)
        user_id = str(uuid.uuid4())
        initial_credits = get_credits_for_tier(None)
        credits_refresh = next_refresh_date()
        user_doc = {
            "id": user_id,
            "name": name,
            "nickname": None,
            "email": email,
            "email_normalized": email,
            "password_hash": None,  # Google users have no password
            "avatar": picture,
            "auth_provider": "google",
            "credits_balance": initial_credits,
            "credits_refresh_at": credits_refresh,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        await db.users.insert_one(user_doc)
        ga4.track_sign_up(user_id, method="google")
        token = create_token(user_id)
        user_response = UserResponse(
            id=user_id,
            name=name,
            nickname=None,
            email=email,
            avatar=picture,
            family_id=None,
            role=None,
            credits_balance=initial_credits,
            credits_refresh_at=credits_refresh,
            created_at=user_doc["created_at"]
        )

    return TokenResponse(token=token, user=user_response)


@api_router.post("/auth/facebook", response_model=TokenResponse)
async def facebook_auth(body: FacebookAuthRequest):
    """Verify a Facebook access token and login or register the user.

    Pattern mirrors /auth/google:
      1. Validate the user-supplied access_token against Facebook's
         debug_token endpoint using our app's APP_ID|APP_SECRET app
         token. This guards against tokens minted for OTHER Facebook
         apps being replayed against us.
      2. Fetch the user's identity from /me?fields=id,email,name with
         the validated user token.
      3. Find-or-create the user record using their Facebook email.
      4. Return a Legacy Table session token (same TokenResponse the
         email/Google/Apple flows return).

    Env vars required (set in Railway):
      FACEBOOK_APP_ID      — public, e.g. 898895229882962
      FACEBOOK_APP_SECRET  — secret, never commit to repo
    """
    facebook_app_id = os.environ.get("FACEBOOK_APP_ID")
    facebook_app_secret = os.environ.get("FACEBOOK_APP_SECRET")

    if not facebook_app_id or not facebook_app_secret:
        raise HTTPException(
            status_code=500,
            detail="Facebook auth not configured (missing FACEBOOK_APP_ID or FACEBOOK_APP_SECRET)",
        )

    user_token = body.access_token
    app_access_token = f"{facebook_app_id}|{facebook_app_secret}"

    async with httpx.AsyncClient(timeout=10.0) as http_client:
        # Step 1 — verify the token is real, unexpired, and minted for OUR app.
        debug_resp = await http_client.get(
            "https://graph.facebook.com/debug_token",
            params={
                "input_token": user_token,
                "access_token": app_access_token,
            },
        )
        if debug_resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Invalid Facebook token (debug_token failed)")

        debug_data = debug_resp.json().get("data", {})
        if not debug_data.get("is_valid"):
            error_msg = debug_data.get("error", {}).get("message", "token invalid or expired")
            raise HTTPException(status_code=401, detail=f"Invalid Facebook token: {error_msg}")

        if str(debug_data.get("app_id")) != str(facebook_app_id):
            raise HTTPException(status_code=401, detail="Facebook token app_id mismatch")

        # Step 2 — fetch the user's identity using the now-validated token.
        me_resp = await http_client.get(
            "https://graph.facebook.com/me",
            params={
                "fields": "id,email,name",
                "access_token": user_token,
            },
        )

    if me_resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Could not fetch Facebook profile")

    fb_info = me_resp.json()
    fb_id = fb_info.get("id")
    email = fb_info.get("email")
    name = fb_info.get("name") or (email.split("@")[0] if email else "Facebook user")

    if not email:
        # Facebook lets users hide their email. Without one we can't
        # find-or-create on the existing schema (which is email-keyed).
        # Apple Sign-In has the same problem and the existing apple flow
        # also requires email — staying consistent.
        raise HTTPException(
            status_code=400,
            detail=(
                "Facebook did not return an email. Please grant email "
                "permission, or sign in with another provider."
            ),
        )

    email = email.lower()

    # Step 3 — find-or-create the user (mirror of /auth/google).
    user = await db.users.find_one({"email": email}, {"_id": 0})

    if user:
        # Existing user — log them in.
        user = await refresh_credits_if_needed(user)
        token = create_token(user["id"])
        user_response = UserResponse(
            id=user["id"],
            name=user["name"],
            nickname=user.get("nickname"),
            email=user["email"],
            avatar=user.get("avatar"),
            family_id=user.get("family_id"),
            role=user.get("role"),
            subscription_tier=user.get("subscription_tier"),
            credits_balance=user.get("credits_balance", 0),
            credits_refresh_at=user.get("credits_refresh_at"),
            created_at=user["created_at"],
        )
    else:
        # New user — register with Facebook info (no password).
        user_id = str(uuid.uuid4())
        initial_credits = get_credits_for_tier(None)
        credits_refresh = next_refresh_date()
        user_doc = {
            "id": user_id,
            "name": name,
            "nickname": None,
            "email": email,
            "email_normalized": email,
            "password_hash": None,
            "avatar": None,
            "auth_provider": "facebook",
            "facebook_id": fb_id,
            "credits_balance": initial_credits,
            "credits_refresh_at": credits_refresh,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        await db.users.insert_one(user_doc)
        ga4.track_sign_up(user_id, method="facebook")
        token = create_token(user_id)
        user_response = UserResponse(
            id=user_id,
            name=name,
            nickname=None,
            email=email,
            avatar=None,
            family_id=None,
            role=None,
            credits_balance=initial_credits,
            credits_refresh_at=credits_refresh,
            created_at=user_doc["created_at"],
        )

    return TokenResponse(token=token, user=user_response)


# Apple Auth JWKS Cache
_apple_jwks_cache = None
_apple_jwks_cache_time = None

async def get_apple_public_keys():
    """Fetch and cache Apple's public keys from https://appleid.apple.com/auth/keys"""
    global _apple_jwks_cache, _apple_jwks_cache_time

    # Cache for 1 hour
    now = datetime.now(timezone.utc)
    if _apple_jwks_cache and _apple_jwks_cache_time:
        if (now - _apple_jwks_cache_time).total_seconds() < 3600:
            return _apple_jwks_cache

    async with httpx.AsyncClient() as http_client:
        resp = await http_client.get("https://appleid.apple.com/auth/keys")
        if resp.status_code != 200:
            raise HTTPException(status_code=500, detail="Could not fetch Apple public keys")

    keys_data = resp.json()
    _apple_jwks_cache = keys_data["keys"]
    _apple_jwks_cache_time = now
    return _apple_jwks_cache

def get_apple_public_key(kid: str):
    """Get a specific public key by kid from the cached keys"""
    for key_data in _apple_jwks_cache or []:
        if key_data.get("kid") == kid:
            return key_data
    return None

def _b64url_decode(data: str) -> bytes:
    """Decode base64url without padding — add correct padding as needed."""
    padding = 4 - (len(data) % 4)
    if padding != 4:
        data += "=" * padding
    return base64.urlsafe_b64decode(data)


async def verify_apple_token(id_token: str):
    """Verify an Apple identity token and return the claims"""
    try:
        # Get the header without verification to extract the kid
        unverified_header = pyjwt.get_unverified_header(id_token)
        kid = unverified_header.get("kid")
        if not kid:
            raise HTTPException(status_code=401, detail="Invalid Apple token header")

        # Fetch Apple's public keys
        apple_keys = await get_apple_public_keys()

        # Find the key with matching kid
        key_data = None
        for k in apple_keys:
            if k.get("kid") == kid:
                key_data = k
                break

        if not key_data:
            # Keys may have rotated — clear cache and retry once
            global _apple_jwks_cache, _apple_jwks_cache_time
            _apple_jwks_cache = None
            _apple_jwks_cache_time = None
            apple_keys = await get_apple_public_keys()
            for k in apple_keys:
                if k.get("kid") == kid:
                    key_data = k
                    break

        if not key_data:
            raise HTTPException(status_code=401, detail="Apple token kid not found")

        # Reconstruct the public key from JWK — use proper base64url decoding
        n = int.from_bytes(_b64url_decode(key_data["n"]), byteorder="big")
        e = int.from_bytes(_b64url_decode(key_data["e"]), byteorder="big")
        public_numbers = RSAPublicNumbers(e, n)
        public_key = public_numbers.public_key(default_backend())

        # Verify the token — accept the native Bundle ID
        # For native iOS apps, the audience is the Bundle ID
        bundle_id = os.environ.get("APPLE_BUNDLE_ID", "com.htrecipes.familyRecipeApp")
        valid_audiences = [bundle_id]
        service_id = os.environ.get("APPLE_SERVICE_ID")
        if service_id:
            valid_audiences.append(service_id)

        claims = pyjwt.decode(
            id_token,
            public_key,
            algorithms=["RS256"],
            audience=valid_audiences,
            issuer="https://appleid.apple.com",
        )

        return claims
    except pyjwt.DecodeError as e:
        logger.error("Apple token decode error: %s", str(e))
        raise HTTPException(status_code=401, detail=f"Invalid Apple token: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Apple token verification failed: %s", str(e))
        raise HTTPException(status_code=401, detail=f"Token verification failed: {str(e)}")

@api_router.post("/auth/apple", response_model=TokenResponse)
async def apple_auth(body: AppleAuthRequest):
    """Verify Apple ID token and login or register the user."""
    # Verify the Apple identity token
    claims = await verify_apple_token(body.id_token)

    # Apple may return email in claims, in the client body, or as a private relay address
    email = (claims.get("email") or body.email or "").lower().strip()
    apple_sub = claims.get("sub", "")

    if not email:
        # If Apple hid the email entirely, check if we already have a user linked by Apple sub
        existing_by_sub = await db.users.find_one({"auth_provider": "apple", "apple_sub": apple_sub}, {"_id": 0})
        if existing_by_sub:
            email = existing_by_sub["email"]
        else:
            raise HTTPException(status_code=400, detail="Email not provided by Apple. Please allow email sharing in Apple ID settings and try again.")

    # Use provided full_name or extract from claims sub
    full_name = body.full_name or ""

    # Check if user exists
    user = await db.users.find_one({"email": email}, {"_id": 0})

    if user:
        # Existing user — log them in; store apple_sub if not already saved
        if apple_sub and not user.get("apple_sub"):
            await db.users.update_one({"id": user["id"]}, {"$set": {"apple_sub": apple_sub}})
        user = await refresh_credits_if_needed(user)
        token = create_token(user["id"])
        user_response = UserResponse(
            id=user["id"],
            name=user["name"],
            nickname=user.get("nickname"),
            email=user["email"],
            avatar=user.get("avatar"),
            family_id=user.get("family_id"),
            role=user.get("role"),
            subscription_tier=user.get("subscription_tier"),
            credits_balance=user.get("credits_balance", 0),
            credits_refresh_at=user.get("credits_refresh_at"),
            created_at=user["created_at"]
        )
    else:
        # New user — register with Apple info (no password)
        user_id = str(uuid.uuid4())
        initial_credits = get_credits_for_tier(None)
        credits_refresh = next_refresh_date()
        user_doc = {
            "id": user_id,
            "name": full_name or email.split("@")[0],
            "nickname": None,
            "email": email,
            "email_normalized": email,
            "password_hash": None,  # Apple users have no password
            "avatar": None,  # Apple does not provide picture
            "auth_provider": "apple",
            "apple_sub": apple_sub,
            "credits_balance": initial_credits,
            "credits_refresh_at": credits_refresh,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        await db.users.insert_one(user_doc)
        ga4.track_sign_up(user_id, method="apple")
        token = create_token(user_id)
        user_response = UserResponse(
            id=user_id,
            name=user_doc["name"],
            nickname=None,
            email=email,
            avatar=None,
            family_id=None,
            role=None,
            subscription_tier=None,
            credits_balance=initial_credits,
            credits_refresh_at=credits_refresh,
            created_at=user_doc["created_at"]
        )

    return TokenResponse(token=token, user=user_response)

@api_router.get("/auth/me", response_model=UserResponse)
async def get_me(user: dict = Depends(get_current_user)):
    # Auto-refresh credits if needed
    user = await refresh_credits_if_needed(user)
    return UserResponse(
        id=user["id"],
        name=user["name"],
        nickname=user.get("nickname"),
        email=user["email"],
        avatar=user.get("avatar"),
        family_id=user.get("family_id"),
        role=user.get("role"),
        subscription_tier=user.get("subscription_tier"),
        credits_balance=user.get("credits_balance", 0),
        credits_refresh_at=user.get("credits_refresh_at"),
        email_verified=user.get("email_verified"),
        created_at=user["created_at"]
    )

@api_router.put("/auth/profile", response_model=UserResponse)
async def update_profile(update_data: UserUpdate, user: dict = Depends(get_current_user)):
    update_fields = {}
    if update_data.nickname is not None:
        update_fields["nickname"] = update_data.nickname if update_data.nickname.strip() else None
    if update_data.avatar is not None:
        update_fields["avatar"] = update_data.avatar if update_data.avatar else None
    
    if update_fields:
        await db.users.update_one({"id": user["id"]}, {"$set": update_fields})
    
    updated_user = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    return UserResponse(
        id=updated_user["id"],
        name=updated_user["name"],
        nickname=updated_user.get("nickname"),
        email=updated_user["email"],
        avatar=updated_user.get("avatar"),
        family_id=updated_user.get("family_id"),
        role=updated_user.get("role"),
        subscription_tier=updated_user.get("subscription_tier"),
        credits_balance=updated_user.get("credits_balance", 0),
        credits_refresh_at=updated_user.get("credits_refresh_at"),
        created_at=updated_user["created_at"]
    )

# ===================== RECIPE ROUTES =====================


def _import_failure_response(operation_id: str, exc: ImportFailure) -> JSONResponse:
    result = RecipeImportResult(
        operation_id=operation_id,
        status=exc.safe_status,
        error_code=exc.code,
    )
    return JSONResponse(
        status_code=exc.http_status,
        content=result.model_dump(exclude_none=True),
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@api_router.post("/recipe-imports", response_model=RecipeImportResult)
async def import_recipe_from_kindred(
    payload: RecipeImportRequest,
    user: dict = Depends(get_current_user),
):
    """Accept one immutable, author-owned recipe revision transactionally."""
    hash_key = os.environ.get("RECIPE_IMPORT_HASH_KEY", "")
    try:
        validate_hash_key(hash_key)
        await ensure_recipe_import_indexes(db)
        result = await accept_recipe_import(db, client, user, payload, hash_key)
    except ImportFailure as exc:
        logger.warning(
            "Recipe import lifecycle operation=%s status=%s code=%s",
            payload.operation_id,
            exc.safe_status,
            exc.code,
        )
        return _import_failure_response(payload.operation_id, exc)
    except PyMongoError as exc:
        logger.warning(
            "Recipe import lifecycle operation=%s status=unavailable code=database_unavailable",
            payload.operation_id,
        )
        return _import_failure_response(
            payload.operation_id,
            ImportFailure("database_unavailable", 503, "unavailable"),
        )
    logger.info(
        "Recipe import lifecycle operation=%s status=%s",
        payload.operation_id,
        result.status,
    )
    return JSONResponse(
        status_code=201 if result.status == "accepted" else 200,
        content=result.model_dump(exclude_none=True),
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@api_router.get("/recipe-imports/{operation_id}", response_model=RecipeImportResult)
async def get_recipe_import_status(
    operation_id: str,
    user: dict = Depends(get_current_user),
):
    """Reconcile an import only for the exact authenticated author."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{15,127}", operation_id or ""):
        return _import_failure_response(
            "invalid-operation",
            ImportFailure("import_operation_not_found", 404, "rejected"),
        )
    try:
        result = await reconcile_recipe_import(
            db,
            user,
            operation_id,
            os.environ.get("RECIPE_IMPORT_HASH_KEY", ""),
        )
    except ImportFailure as exc:
        return _import_failure_response(operation_id, exc)
    except PyMongoError:
        return _import_failure_response(
            operation_id,
            ImportFailure("database_unavailable", 503, "unavailable"),
        )
    return JSONResponse(
        status_code=200,
        content=result.model_dump(exclude_none=True),
        headers={"Cache-Control": "no-store, max-age=0"},
    )

# ---- Recipe photo storage helpers ----
#
# Bucket-backed recipes carry `photo_meta` (one entry per photo, display
# order) and an empty `photos` list; pre-migration recipes still embed
# base64 strings in `photos`. API responses always expose `photos: [str]`
# — public /api/photos/{token} URLs when photo_meta exists, the embedded
# base64 otherwise — so web <img src> and mobile Image.network/Image.memory
# both keep working.

_MAX_PHOTO_B64_CHARS = 15_000_000  # ~11MB decoded, mirrors the voice cap

# Kept-photo references sent back on edit. Only tokens already on the
# recipe are honored, so a token lifted from another family's URL can't be
# grafted in — anything unrecognized must decode as base64 or it's a 400.
_PHOTO_URL_TOKEN_RE = re.compile(r"/api/photos/([0-9a-f]{32})$")


def _photo_token_from_url(entry: str) -> Optional[str]:
    match = _PHOTO_URL_TOKEN_RE.search(entry)
    return match.group(1) if match else None


def _with_photo_urls(recipe: dict) -> dict:
    meta = recipe.get("photo_meta")
    if meta is not None:
        recipe["photos"] = [
            f"{PUBLIC_API_BASE}/api/photos/{m['token']}" for m in meta]
    elif recipe.get("photos") is None:
        recipe["photos"] = []
    return recipe


def _recipe_photo_count(recipe: dict) -> int:
    meta = recipe.get("photo_meta")
    if meta is not None:
        return len(meta)
    return len(recipe.get("photos") or [])


async def _delete_photo_objects(storage_keys: list) -> None:
    # Best-effort bucket cleanup — an orphaned object costs pennies and its
    # unguessable token is unreachable once dropped from the document.
    for key in storage_keys:
        try:
            await delete_photo(key)
        except (PhotoStorageError, PhotoStorageNotConfigured):
            logger.warning("Photo cleanup failed for key=%s", key)


async def _store_recipe_photos(
    recipe_id: str, existing_meta: list, photos: List[str]
) -> tuple[list, list]:
    """Upload new photos and reconcile kept ones against existing_meta.

    Returns (new photo_meta in display order, storage keys the caller must
    delete once the document update lands). Raises HTTPException on invalid
    payloads or bucket failure — never leaving half the batch billed: any
    objects uploaded before the failure are cleaned up here.
    """
    by_token = {m["token"]: m for m in existing_meta}
    new_meta, uploaded_keys = [], []

    async def _fail(exc: HTTPException):
        await _delete_photo_objects(uploaded_keys)
        raise exc

    for entry in photos:
        token = _photo_token_from_url(entry)
        if token:
            if token not in by_token:
                await _fail(HTTPException(
                    status_code=400, detail="Unknown photo reference"))
            new_meta.append(by_token[token])
            continue
        if len(entry) > _MAX_PHOTO_B64_CHARS:
            await _fail(HTTPException(status_code=413, detail="Photo too large"))
        try:
            data, content_type = decode_photo_entry(entry)
        except ValueError:
            await _fail(HTTPException(
                status_code=400, detail="Invalid photo encoding"))
        storage_key = photo_storage_key(recipe_id, uuid.uuid4().hex)
        try:
            await put_photo(storage_key, data, content_type)
        except (PhotoStorageError, PhotoStorageNotConfigured):
            logger.exception("Photo upload failed for recipe=%s", recipe_id)
            await _fail(HTTPException(
                status_code=503,
                detail="Photo storage is temporarily unavailable — please try again"))
        uploaded_keys.append(storage_key)
        new_meta.append({
            "token": uuid.uuid4().hex,
            "storage_key": storage_key,
            "content_type": content_type,
            "size_bytes": len(data),
        })

    kept_tokens = {m["token"] for m in new_meta}
    removed_keys = [
        m["storage_key"] for t, m in by_token.items() if t not in kept_tokens]
    return new_meta, removed_keys


@api_router.post("/recipes", response_model=RecipeResponse)
async def create_recipe(recipe_data: RecipeCreate, user: dict = Depends(get_current_user)):
    # Free accounts opened on or after the cutoff carry a recipe cap. This
    # declines the NEW recipe only — everything already saved stays readable,
    # editable and exportable.
    if free_recipe_cap_applies(user):
        saved = await db.recipes.count_documents({"author_id": user["id"]})
        if saved >= FREE_TIER_RECIPE_LIMIT:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Free accounts hold {FREE_TIER_RECIPE_LIMIT} recipes. "
                    "Upgrade to Heritage Keeper to keep adding — every recipe "
                    "you've already saved stays yours, and you can export them "
                    "any time."
                ),
            )

    # Backward compatible: Allow recipe creation even without family
    user_family_id = user.get("family_id")
    
    recipe_id = str(uuid.uuid4())
    display_name = user.get("nickname") or user["name"]
    recipe_doc = {
        "id": recipe_id,
        "family_id": user_family_id,  # Will be None if user has no family (legacy recipe)
        "title": recipe_data.title,
        "ingredients": recipe_data.ingredients,
        "instructions": recipe_data.instructions,
        "story": recipe_data.story,
        "photos": recipe_data.photos,
        "cooking_time": recipe_data.cooking_time,
        "servings": recipe_data.servings,
        "category": recipe_data.category,
        "difficulty": recipe_data.difficulty,
        "author_id": user["id"],
        "author_name": display_name,
        "created_at": datetime.now(timezone.utc).isoformat()
    }

    # Voice keepsake: persist the original recording and mint the public
    # listen token (unguessable; it's what printed QR codes will point at).
    # Audio goes to the Railway bucket so recipe documents stay small; the
    # doc keeps only voice_meta. Without VOICE_BUCKET_* configured (dev),
    # fall back to embedding the audio in the document as before.
    if recipe_data.voice_note is not None:
        if len(recipe_data.voice_note.audio) > 15_000_000:  # ~11MB decoded
            raise HTTPException(status_code=413, detail="Voice recording too large")
        if not user.get("subscription_tier"):
            # Keepsakes live as embedded voice_note (pre-migration) or
            # bucket-backed voice_meta — the cap must count both.
            existing_keepsakes = await db.recipes.count_documents(
                {"author_id": user["id"],
                 "$or": [{"voice_note": {"$exists": True}},
                         {"voice_meta": {"$exists": True}}]})
            if existing_keepsakes >= FREE_TIER_VOICE_KEEPSAKES:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Free accounts include {FREE_TIER_VOICE_KEEPSAKES} voice keepsakes. "
                        "Upgrade to Heritage Keeper for unlimited voice recordings — "
                        "or save this recipe without the recording."
                    ),
                )
        try:
            voice_audio = base64.b64decode(recipe_data.voice_note.audio)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid voice recording encoding")
        recipe_doc["voice_token"] = uuid.uuid4().hex
        if voice_storage_configured():
            storage_key = voice_storage_key(recipe_id)
            media_type = _AUDIO_MEDIA_TYPES.get(
                recipe_data.voice_note.format, "audio/mpeg")
            try:
                await put_voice_audio(storage_key, voice_audio, media_type)
            except VoiceStorageError:
                logger.exception("Voice upload failed for recipe=%s", recipe_id)
                raise HTTPException(
                    status_code=503,
                    detail="Voice storage is temporarily unavailable — please try again")
            recipe_doc["voice_meta"] = {
                "format": recipe_data.voice_note.format,
                "duration_seconds": recipe_data.voice_note.duration_seconds,
                "size_bytes": len(voice_audio),
                "storage_key": storage_key,
            }
        else:
            recipe_doc["voice_note"] = recipe_data.voice_note.model_dump()

    # Photos go to the bucket so recipe documents stay small; the doc keeps
    # only photo_meta. Without the bucket configured (dev), fall back to
    # embedding the base64 in the document as before. Runs after the voice
    # checks so their rejections can't orphan uploaded photo objects.
    if recipe_data.photos and photo_storage_configured():
        photo_meta, _ = await _store_recipe_photos(
            recipe_id, [], recipe_data.photos)
        recipe_doc["photo_meta"] = photo_meta
        recipe_doc["photos"] = []

    await db.recipes.insert_one(recipe_doc)
    
    # Create notifications only if user has a family
    if user_family_id:
        family_members = await db.users.find(
            {"family_id": user_family_id, "id": {"$ne": user["id"]}},
            {"_id": 0, "id": 1}
        ).to_list(100)
        
        notifications = []
        for member in family_members:
            notification_doc = {
                "id": str(uuid.uuid4()),
                "user_id": member["id"],
                "type": "new_recipe",
                "message": f"{display_name} shared a new recipe: {recipe_data.title}",
                "recipe_id": recipe_id,
                "from_user_name": display_name,
                "is_read": False,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            notifications.append(notification_doc)
        
        if notifications:
            await db.notifications.insert_many(notifications)
    
    # Create v1 notifications silently (new notification system)
    if user_family_id:
        await create_notification_v1(
            family_id=user_family_id,
            notification_type="recipe_added",
            payload={
                "recipe_id": recipe_id,
                "author_name": display_name,
                "recipe_title": recipe_data.title
            },
            exclude_user_id=user["id"]
        )
    
    return RecipeResponse(
        **_with_photo_urls({k: v for k, v in recipe_doc.items() if k != "_id"}))

@api_router.get("/recipes", response_model=List[RecipeResponse])
async def get_recipes(
    category: Optional[str] = None,
    author_id: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    # Backward compatible: Handle both family-scoped and legacy recipes
    user_family_id = user.get("family_id")
    
    if user_family_id:
        # User has a family: show family-scoped recipes only
        query = {"family_id": user_family_id}
    else:
        # User has no family: show legacy recipes (family_id is null)
        query = {"family_id": None}
    
    # Apply filters
    if category:
        query["category"] = category
    if author_id:
        query["author_id"] = author_id
    
    # voice_note excluded: the audio never travels in list payloads —
    # clients get voice_token/has_voice_note and stream via /listen.
    recipes = await db.recipes.find(query, {"_id": 0, "voice_note": 0}).sort("created_at", -1).to_list(100)
    return [RecipeResponse(**_with_photo_urls(r)) for r in recipes]

@api_router.get("/recipes/{recipe_id}", response_model=RecipeResponse)
async def get_recipe(recipe_id: str, user: dict = Depends(get_current_user)):
    recipe = await db.recipes.find_one({"id": recipe_id}, {"_id": 0, "voice_note": 0})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    
    recipe_family_id = recipe.get("family_id")
    user_family_id = user.get("family_id")
    
    # Backward compatible access control:
    # 1. Legacy recipes (family_id is None): accessible to everyone
    # 2. Family-scoped recipes: only accessible to family members
    if recipe_family_id is None:
        # Legacy recipe: accessible to all users
        pass
    elif recipe_family_id != user_family_id:
        # Family-scoped recipe: user must be in the same family
        raise HTTPException(status_code=403, detail="Not authorized to view this recipe")

    return RecipeResponse(**_with_photo_urls(recipe))

@api_router.put("/recipes/{recipe_id}", response_model=RecipeResponse)
async def update_recipe(recipe_id: str, recipe_data: RecipeUpdate, user: dict = Depends(get_current_user)):
    recipe = await db.recipes.find_one({"id": recipe_id}, {"_id": 0})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    
    # Check authorization: only author can update
    if recipe["author_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized to update this recipe")
    
    # Backward compatible: Check family access for family-scoped recipes
    recipe_family_id = recipe.get("family_id")
    user_family_id = user.get("family_id")
    
    if recipe_family_id is not None and recipe_family_id != user_family_id:
        raise HTTPException(status_code=403, detail="Not authorized to update this recipe")
    
    # Check if photos are being added (for v1 notification)
    photos_added = (
        recipe_data.photos is not None
        and len(recipe_data.photos) > _recipe_photo_count(recipe)
    )

    update_data = {k: v for k, v in recipe_data.model_dump().items() if v is not None}
    removed_keys = []
    if recipe_data.photos is not None and photo_storage_configured():
        # Entries are either /api/photos/{token} URLs (kept, possibly
        # reordered) or base64 uploads. Resent legacy base64 gets uploaded
        # too, so editing a pre-migration recipe converts it organically.
        update_data["photo_meta"], removed_keys = await _store_recipe_photos(
            recipe_id, recipe.get("photo_meta") or [], recipe_data.photos)
        update_data["photos"] = []
    if update_data:
        await db.recipes.update_one({"id": recipe_id}, {"$set": update_data})
    # Delete dropped photos only after the document update landed.
    await _delete_photo_objects(removed_keys)

    updated = await db.recipes.find_one({"id": recipe_id}, {"_id": 0})

    # Create v1 notification for photo_added event (silent)
    if photos_added and recipe_family_id:
        display_name = user.get("nickname") or user["name"]
        await create_notification_v1(
            family_id=recipe_family_id,
            notification_type="photo_added",
            payload={
                "recipe_id": recipe_id,
                "recipe_title": recipe.get("title", ""),
                "author_name": display_name,
                "photo_count": _recipe_photo_count(updated)
            },
            exclude_user_id=user["id"]  # Don't notify the recipe author
        )

    return RecipeResponse(**_with_photo_urls(updated))

@api_router.delete("/recipes/{recipe_id}")
async def delete_recipe(recipe_id: str, user: dict = Depends(get_current_user)):
    recipe = await db.recipes.find_one({"id": recipe_id}, {"_id": 0})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    
    recipe_family_id = recipe.get("family_id")
    user_family_id = user.get("family_id")
    
    # Backward compatible access control:
    # 1. Legacy recipes (family_id is None): only author can delete
    # 2. Family-scoped recipes: author can always delete, keeper can delete any
    if recipe_family_id is None:
        # Legacy recipe: only author can delete
        if recipe["author_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Not authorized to delete this recipe")
    else:
        # Family-scoped recipe: check family membership
        if recipe_family_id != user_family_id:
            raise HTTPException(status_code=403, detail="Not authorized")
        
        # Role-based deletion: Keeper can delete any, Member can only delete own
        if recipe["author_id"] != user["id"] and user.get("role") != "keeper":
            raise HTTPException(status_code=403, detail="Only keepers can delete others' recipes")
    
    if recipe.get("import_receipt_reference"):
        try:
            deleted = await tombstone_imported_recipe(db, client, recipe_id)
        except PyMongoError as exc:
            raise HTTPException(status_code=503, detail="Recipe deletion is temporarily unavailable") from exc
        if not deleted:
            raise HTTPException(status_code=409, detail="Recipe deletion could not be reconciled")
    else:
        await db.recipes.delete_one({"id": recipe_id})

    # Best-effort bucket cleanup — an orphaned object costs pennies and the
    # unguessable key is unreachable once the doc (and its token) are gone.
    storage_key = (recipe.get("voice_meta") or {}).get("storage_key")
    if storage_key:
        try:
            await delete_voice_audio(storage_key)
        except (VoiceStorageError, VoiceStorageNotConfigured):
            logger.warning("Voice cleanup failed for key=%s", storage_key)
    await _delete_photo_objects(
        [m["storage_key"] for m in recipe.get("photo_meta") or []])
    return {"message": "Recipe deleted successfully"}

@api_router.get("/categories", response_model=List[str])
async def get_categories():
    categories = await db.recipes.distinct("category")
    default_categories = ["Main Course", "Appetizer", "Dessert", "Soup", "Salad", "Breakfast", "Snack", "Beverage"]
    all_cats = list(set(default_categories + categories))
    return sorted(all_cats)

# ===================== COMMENT ROUTES =====================

@api_router.post("/recipes/{recipe_id}/comments", response_model=CommentResponse)
async def create_comment(recipe_id: str, comment_data: CommentCreate, user: dict = Depends(get_current_user)):
    # Verify recipe exists
    recipe = await db.recipes.find_one({"id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    
    comment_id = str(uuid.uuid4())
    display_name = user.get("nickname") or user["name"]
    comment_doc = {
        "id": comment_id,
        "recipe_id": recipe_id,
        "user_id": user["id"],
        "user_name": display_name,
        "text": comment_data.text,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.comments.insert_one(comment_doc)
    
    # Create notification for recipe author if they're in a family and it's not their own comment
    if recipe["author_id"] != user["id"]:
        recipe_family_id = recipe.get("family_id")
        if recipe_family_id:
            # Check if recipe author is in the same family
            author = await db.users.find_one({"id": recipe["author_id"]}, {"_id": 0})
            if author and author.get("family_id") == recipe_family_id:
                notification_doc = {
                    "id": str(uuid.uuid4()),
                    "user_id": recipe["author_id"],
                    "type": "comment",
                    "message": f"{display_name} commented on your recipe: {recipe['title']}",
                    "recipe_id": recipe_id,
                    "from_user_name": display_name,
                    "is_read": False,
                    "created_at": datetime.now(timezone.utc).isoformat()
                }
                await db.notifications.insert_one(notification_doc)
    
    # Create v1 notifications silently (new notification system)
    recipe_family_id = recipe.get("family_id")
    if recipe_family_id:
        # Notify all family members about the new comment
        await create_notification_v1(
            family_id=recipe_family_id,
            notification_type="comment_added",
            payload={
                "recipe_id": recipe_id,
                "recipe_title": recipe.get("title", ""),
                "comment_author_name": display_name,
                "comment_id": comment_id
            },
            exclude_user_id=user["id"]  # Don't notify the comment author
        )
    
    return CommentResponse(**{k: v for k, v in comment_doc.items() if k != "_id"})

@api_router.get("/recipes/{recipe_id}/comments", response_model=List[CommentResponse])
async def get_comments(recipe_id: str):
    comments = await db.comments.find({"recipe_id": recipe_id}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return [CommentResponse(**c) for c in comments]

@api_router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: str, user: dict = Depends(get_current_user)):
    comment = await db.comments.find_one({"id": comment_id}, {"_id": 0})
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    if comment["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized to delete this comment")
    
    await db.comments.delete_one({"id": comment_id})
    return {"message": "Comment deleted successfully"}

# ===================== NOTIFICATION ROUTES =====================

@api_router.get("/notifications", response_model=List[NotificationResponse])
async def get_notifications(user: dict = Depends(get_current_user)):
    notifications = await db.notifications.find(
        {"user_id": user["id"]}, 
        {"_id": 0}
    ).sort("created_at", -1).to_list(50)
    return [NotificationResponse(**n) for n in notifications]

@api_router.get("/notifications/unread-count")
async def get_unread_count(user: dict = Depends(get_current_user)):
    count = await db.notifications.count_documents({"user_id": user["id"], "is_read": False})
    return {"count": count}

@api_router.put("/notifications/{notification_id}/read")
async def mark_notification_read(notification_id: str, user: dict = Depends(get_current_user)):
    result = await db.notifications.update_one(
        {"id": notification_id, "user_id": user["id"]},
        {"$set": {"is_read": True}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"message": "Notification marked as read"}

@api_router.put("/notifications/read-all")
async def mark_all_notifications_read(user: dict = Depends(get_current_user)):
    await db.notifications.update_many(
        {"user_id": user["id"], "is_read": False},
        {"$set": {"is_read": True}}
    )
    return {"message": "All notifications marked as read"}

# ===================== FAMILY ROUTES =====================

@api_router.post("/families", response_model=FamilyResponse)
async def create_family(family_data: FamilyCreate, user: dict = Depends(get_current_user)):
    # Check if user already has a family
    if user.get("family_id"):
        raise HTTPException(status_code=400, detail="User already belongs to a family")
    
    # Generate unique invite code
    invite_code = str(uuid.uuid4())[:8].upper()
    
    # Ensure invite code is unique
    while await db.families.find_one({"invite_code": invite_code}):
        invite_code = str(uuid.uuid4())[:8].upper()
    
    family_id = str(uuid.uuid4())
    family_doc = {
        "id": family_id,
        "name": family_data.name,
        "owner_id": user["id"],
        "invite_code": invite_code,
        "metadata": {
            "description": family_data.description
        } if family_data.description else None,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.families.insert_one(family_doc)
    
    # Update user to be keeper of this family
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"family_id": family_id, "role": "keeper"}}
    )
    
    return FamilyResponse(**{k: v for k, v in family_doc.items() if k != "_id"})

@api_router.post("/families/join", response_model=FamilyResponse)
async def join_family(join_data: FamilyJoinRequest, user: dict = Depends(get_current_user)):
    # Check if user already has a family
    if user.get("family_id"):
        raise HTTPException(status_code=400, detail="User already belongs to a family")
    
    # Find family by invite code
    family = await db.families.find_one({"invite_code": join_data.invite_code.upper()}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Invalid invite code")
    
    # Update user to be member of this family
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"family_id": family["id"], "role": "member"}}
    )
    
    # Create notification for family keeper
    keeper = await db.users.find_one({"id": family["owner_id"]}, {"_id": 0})
    if keeper:
        display_name = user.get("nickname") or user["name"]
        notification_doc = {
            "id": str(uuid.uuid4()),
            "user_id": family["owner_id"],
            "type": "family_invite",
            "message": f"{display_name} joined your family: {family['name']}",
            "from_user_name": display_name,
            "is_read": False,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        await db.notifications.insert_one(notification_doc)
    
    return FamilyResponse(**family)

@api_router.get("/families/{family_id}", response_model=FamilyResponse)
async def get_family(family_id: str, user: dict = Depends(get_current_user)):
    # Verify user belongs to this family
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    return FamilyResponse(**family)

@api_router.put("/families/{family_id}", response_model=FamilyResponse)
async def update_family(family_id: str, family_data: FamilyUpdate, user: dict = Depends(get_current_user)):
    # Verify user belongs to this family and is the keeper
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    if user.get("role") != "keeper":
        raise HTTPException(status_code=403, detail="Only the family keeper can update the family")
    
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    # Build update fields
    update_fields = {}
    if family_data.name is not None:
        update_fields["name"] = family_data.name
    
    # Handle metadata updates
    metadata_updates = {}
    if family_data.description is not None:
        metadata_updates["description"] = family_data.description
    if family_data.cover_image is not None:
        metadata_updates["cover_image"] = family_data.cover_image
    
    # Update metadata if needed
    if metadata_updates:
        current_metadata = family.get("metadata") or {}
        updated_metadata = {**current_metadata, **metadata_updates}
        update_fields["metadata"] = updated_metadata
    
    # Apply updates
    if update_fields:
        await db.families.update_one({"id": family_id}, {"$set": update_fields})
    
    updated_family = await db.families.find_one({"id": family_id}, {"_id": 0})
    return FamilyResponse(**updated_family)

@api_router.delete("/families/{family_id}")
async def delete_family(family_id: str, user: dict = Depends(get_current_user)):
    # Verify user belongs to this family and is the keeper
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    if user.get("role") != "keeper":
        raise HTTPException(status_code=403, detail="Only the family keeper can delete the family")
    
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    try:
        await delete_family_with_import_tombstones(db, client, family_id)
    except (ImportFailure, PyMongoError) as exc:
        raise HTTPException(status_code=503, detail="Family deletion is temporarily unavailable") from exc
    
    return {"message": "Family deleted successfully. All members have been removed from the family."}

@api_router.get("/families/{family_id}/members", response_model=List[FamilyMemberResponse])
async def get_family_members(family_id: str, user: dict = Depends(get_current_user)):
    # Verify user belongs to this family
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    # Verify family exists
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    # Get all family members
    members = await db.users.find(
        {"family_id": family_id},
        {"_id": 0, "id": 1, "name": 1, "nickname": 1, "email": 1, "avatar": 1, "role": 1, "created_at": 1}
    ).to_list(100)
    
    # Convert to response model
    member_responses = []
    for member in members:
        member_responses.append(FamilyMemberResponse(
            id=member["id"],
            name=member["name"],
            nickname=member.get("nickname"),
            email=member["email"],
            avatar=member.get("avatar"),
            role=member.get("role", "member"),
            joined_at=member.get("created_at")  # Using created_at as proxy for joined_at
        ))
    
    return member_responses

@api_router.delete("/families/{family_id}/members/{user_id}")
async def remove_family_member(family_id: str, user_id: str, user: dict = Depends(get_current_user)):
    # Verify user belongs to this family and is the keeper
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    if user.get("role") != "keeper":
        raise HTTPException(status_code=403, detail="Only the family keeper can remove members")
    
    # Verify family exists
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    # Prevent keeper from removing themselves
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="Keeper cannot remove themselves. Delete the family instead.")
    
    # Verify the member exists and belongs to this family
    member = await db.users.find_one({"id": user_id, "family_id": family_id}, {"_id": 0})
    if not member:
        raise HTTPException(status_code=404, detail="Member not found or does not belong to this family")
    
    # Remove member from family
    await db.users.update_one(
        {"id": user_id},
        {"$unset": {"family_id": "", "role": ""}}
    )
    
    # Create notification for removed member
    display_name = user.get("nickname") or user["name"]
    notification_doc = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "type": "family_invite",
        "message": f"You have been removed from {family['name']} by {display_name}",
        "from_user_name": display_name,
        "is_read": False,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.notifications.insert_one(notification_doc)
    
    return {"message": "Member removed from family successfully"}

@api_router.delete("/families/{family_id}/leave")
async def leave_family(family_id: str, user: dict = Depends(get_current_user)):
    """
    Allow a member to leave the family themselves.
    - Regular members can leave immediately
    - Keeper can only leave if they are the only member, or after transferring keeper role
    """
    # Verify user belongs to this family
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    # Verify family exists
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    user_role = user.get("role")
    is_keeper = user_role == "keeper"
    
    # Check if user is the keeper
    if is_keeper:
        # Count total members in the family
        member_count = await db.users.count_documents({"family_id": family_id})
        
        if member_count > 1:
            # Keeper cannot leave if there are other members
            raise HTTPException(
                status_code=400,
                detail="Keeper cannot leave the family while other members exist. Please transfer the keeper role first or remove other members."
            )
        # If keeper is the only member, they can leave (family will be empty)
    
    # Remove user from family
    await db.users.update_one(
        {"id": user["id"]},
        {"$unset": {"family_id": "", "role": ""}}
    )
    
    # If keeper was the only member and left, optionally delete the family
    # Or keep it for potential future members (your choice)
    # For now, we'll keep the family but it will have no members
    
    # Create notification for family keeper (if there is one and it's not the leaving user)
    if not is_keeper and family.get("owner_id") != user["id"]:
        display_name = user.get("nickname") or user["name"]
        notification_doc = {
            "id": str(uuid.uuid4()),
            "user_id": family["owner_id"],
            "type": "family_invite",
            "message": f"{display_name} left your family: {family['name']}",
            "from_user_name": display_name,
            "is_read": False,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        await db.notifications.insert_one(notification_doc)
    
    return {"message": "Successfully left the family"}

@api_router.put("/families/{family_id}/transfer-keeper")
async def transfer_keeper(
    family_id: str,
    transfer_data: FamilyTransferKeeperRequest,
    user: dict = Depends(get_current_user)
):
    """
    Transfer the keeper role from the current keeper to another member.
    Only the current keeper can transfer their role.
    """
    # Verify user belongs to this family and is the keeper
    if user.get("family_id") != family_id:
        raise HTTPException(status_code=403, detail="Not a member of this family")
    
    if user.get("role") != "keeper":
        raise HTTPException(
            status_code=403,
            detail="Only the family keeper can transfer the keeper role"
        )
    
    # Verify family exists
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    if not family:
        raise HTTPException(status_code=404, detail="Family not found")
    
    # Prevent transferring to yourself
    if transfer_data.new_keeper_id == user["id"]:
        raise HTTPException(
            status_code=400,
            detail="Cannot transfer keeper role to yourself"
        )
    
    # Verify the new keeper exists and is a member of this family
    new_keeper = await db.users.find_one(
        {"id": transfer_data.new_keeper_id, "family_id": family_id},
        {"_id": 0}
    )
    if not new_keeper:
        raise HTTPException(
            status_code=404,
            detail="New keeper not found or is not a member of this family"
        )
    
    # Transfer keeper role
    # 1. Update family owner_id to new keeper
    await db.families.update_one(
        {"id": family_id},
        {"$set": {"owner_id": transfer_data.new_keeper_id}}
    )
    
    # 2. Update new keeper's role to "keeper"
    await db.users.update_one(
        {"id": transfer_data.new_keeper_id},
        {"$set": {"role": "keeper"}}
    )
    
    # 3. Update old keeper's role to "member"
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"role": "member"}}
    )
    
    # Create notifications
    old_keeper_name = user.get("nickname") or user["name"]
    new_keeper_name = new_keeper.get("nickname") or new_keeper["name"]
    
    # Notify new keeper
    notification_doc_new = {
        "id": str(uuid.uuid4()),
        "user_id": transfer_data.new_keeper_id,
        "type": "family_invite",
        "message": f"You are now the keeper of {family['name']}",
        "from_user_name": old_keeper_name,
        "is_read": False,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.notifications.insert_one(notification_doc_new)
    
    # Notify other family members (optional - you can skip this if not needed)
    other_members = await db.users.find(
        {
            "family_id": family_id,
            "id": {"$nin": [user["id"], transfer_data.new_keeper_id]}
        },
        {"_id": 0, "id": 1}
    ).to_list(100)
    
    if other_members:
        notifications = []
        for member in other_members:
            notification_doc = {
                "id": str(uuid.uuid4()),
                "user_id": member["id"],
                "type": "family_invite",
                "message": f"{new_keeper_name} is now the keeper of {family['name']}",
                "from_user_name": old_keeper_name,
                "is_read": False,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            notifications.append(notification_doc)
        
        if notifications:
            await db.notifications.insert_many(notifications)
    
    return {"message": f"Keeper role successfully transferred to {new_keeper_name}"}

# ===================== DELETE ACCOUNT =====================

@api_router.post("/delete-account")
async def delete_account_request(body: DeleteAccountRequest):
    """Store account deletion request for processing."""
    doc = {
        "id": str(uuid.uuid4()),
        "email": body.email.lower(),
        "status": "pending",
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.accountDeletionRequests.insert_one(doc)
    logger.info("Account deletion request received for email=%s", body.email.lower())
    return {"message": "Deletion request received. We will process it shortly."}

# ===================== SUBSCRIPTIONS =====================

import hmac
import hashlib

# Stripe price IDs live in env so the Stripe account can move without a code
# change. Defaults are the original "Ubuntu Market" account prices, so an
# unconfigured deploy keeps its current behaviour.
def _price_env(var: str, default: str) -> str:
    # Values pasted from the Stripe dashboard carry trailing commas/whitespace.
    return (os.environ.get(var) or default).strip(" ,\n\t\r")


STRIPE_PRICE_IDS = {
    "heritage_monthly": _price_env("STRIPE_PRICE_HERITAGE_MONTHLY", "price_1TCNF2Ak1UyEdCJUJKEmydMm"),
    "heritage_annual":  _price_env("STRIPE_PRICE_HERITAGE_ANNUAL",  "price_1TCMgEAk1UyEdCJUozc8nt8L"),
    "legacy_monthly":   _price_env("STRIPE_PRICE_LEGACY_MONTHLY",   "price_1TCND7Ak1UyEdCJUQCBO5leT"),
    "legacy_annual":    _price_env("STRIPE_PRICE_LEGACY_ANNUAL",    "price_1TCMiqAk1UyEdCJUomu9wkct"),
}

# (tier, amount in cents, recurring interval) per price key. The amount and
# interval are verified against Stripe before checkout so a price ID from the
# wrong account can never silently charge the wrong price.
STRIPE_PRICE_SPECS = {
    "heritage_monthly": ("heritage", 999,   "month"),
    "heritage_annual":  ("heritage", 9999,  "year"),
    "legacy_monthly":   ("legacy",   1999,  "month"),
    "legacy_annual":    ("legacy",   19999, "year"),
}

# Stripe price ID → subscription tier mapping
STRIPE_PRICE_TIERS = {
    STRIPE_PRICE_IDS[key]: spec[0] for key, spec in STRIPE_PRICE_SPECS.items()
}

# Stripe price ID → price key, for spec lookups at checkout time.
STRIPE_PRICE_KEYS = {STRIPE_PRICE_IDS[key]: key for key in STRIPE_PRICE_SPECS}

# Cache of price IDs already verified against Stripe, so we hit the API once
# per price per process.
_verified_price_ids: set = set()

# RevenueCat product ID → subscription tier mapping
RC_PRODUCT_TIERS = {
    "com.htrecipes.familyRecipeApp.keeper.monthly":    "heritage",
    "com.htrecipes.familyRecipeApp.keeper.annual":     "heritage",
    "com.htrecipes.familyRecipeApp.collection.monthly": "legacy",
    "com.htrecipes.familyRecipeApp.collection.annual":  "legacy",
}

# RevenueCat events that mean the subscription is active
RC_ACTIVE_EVENTS = {"INITIAL_PURCHASE", "RENEWAL", "PRODUCT_CHANGE", "UNCANCELLATION"}
# RevenueCat events that mean the subscription ended
RC_INACTIVE_EVENTS = {"CANCELLATION", "EXPIRATION", "SUBSCRIBER_ALIAS", "BILLING_ISSUE"}


async def forward_stripe_sub_to_revenuecat(app_user_id: str, stripe_subscription_id: str):
    """Report a web Stripe subscription to RevenueCat so web + app-store revenue
    share one analytics dashboard. Analytics only — entitlements are still
    granted by this webhook, never by RevenueCat. app_user_id must be users.id
    (the same id the mobile app passes to Purchases.logIn) so RevenueCat merges
    the web subscription into the existing customer.

    No-op unless REVENUECAT_STRIPE_PUBLIC_KEY is set; best-effort — a
    RevenueCat outage must never fail the Stripe webhook.
    """
    rc_key = os.environ.get("REVENUECAT_STRIPE_PUBLIC_KEY", "")
    if not rc_key or not app_user_id or not stripe_subscription_id:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                "https://api.revenuecat.com/v1/receipts",
                headers={
                    "Authorization": f"Bearer {rc_key}",
                    "X-Platform": "stripe",
                    "Content-Type": "application/json",
                },
                json={"app_user_id": app_user_id, "fetch_token": stripe_subscription_id},
            )
            if resp.status_code >= 400:
                logger.warning(
                    "RevenueCat Stripe forward failed: HTTP %s", resp.status_code
                )
    except Exception as e:
        logger.warning("RevenueCat Stripe forward error: %s", e)


class SubscriptionStatusResponse(BaseModel):
    subscription_tier: Optional[str] = None  # "heritage" | "legacy" | None
    is_active: bool
    credits_balance: int = 0
    credits_refresh_at: Optional[str] = None
    monthly_allowance: int = 3
    recipes_saved: int = 0
    # None = no cap (paid tiers, and free accounts grandfathered in)
    recipe_limit: Optional[int] = None


# Owner/admin emails that always receive top-tier ("legacy") access
ADMIN_EMAILS = {
    "hodari@ubuntu-village.org",
    "shy@ubuntu-village.org",
    "quiet927@gmail.com",
}


@api_router.get("/subscriptions/status", response_model=SubscriptionStatusResponse)
async def get_subscription_status(user: dict = Depends(get_current_user)):
    """Return the current user's subscription tier and credit info."""
    user = await refresh_credits_if_needed(user)
    email = (user.get("email") or "").lower()
    # Admin/owner override — always top tier
    if email in ADMIN_EMAILS or email.endswith("@ubuntu-village.org"):
        top_tier = "legacy"
        return SubscriptionStatusResponse(
            subscription_tier=top_tier,
            is_active=True,
            credits_balance=max(user.get("credits_balance", 0), get_credits_for_tier(top_tier)),
            credits_refresh_at=user.get("credits_refresh_at"),
            monthly_allowance=get_credits_for_tier(top_tier),
            recipes_saved=await db.recipes.count_documents({"author_id": user["id"]}),
            recipe_limit=None,
        )
    tier = user.get("subscription_tier")
    return SubscriptionStatusResponse(
        subscription_tier=tier,
        is_active=tier is not None,
        credits_balance=user.get("credits_balance", 0),
        credits_refresh_at=user.get("credits_refresh_at"),
        monthly_allowance=get_credits_for_tier(tier),
        recipes_saved=await db.recipes.count_documents({"author_id": user["id"]}),
        recipe_limit=FREE_TIER_RECIPE_LIMIT if free_recipe_cap_applies(user) else None,
    )


@api_router.post("/subscriptions/webhook/revenuecat")
async def revenuecat_webhook(request: Request):
    """
    Receive subscription lifecycle events from RevenueCat and update user tier.
    Set REVENUECAT_WEBHOOK_SECRET in your .env to validate incoming requests.
    """
    rc_secret = os.environ.get("REVENUECAT_WEBHOOK_SECRET", "")
    # Fail closed: a payments webhook must never process unverified payloads.
    # (Matches kindred and ile_ubuntu; the RevenueCat dashboard sends the raw
    # secret as the Authorization header value — no "Bearer " prefix.)
    if not rc_secret:
        raise HTTPException(
            status_code=503, detail="RevenueCat webhook secret not configured"
        )
    auth_header = request.headers.get("Authorization", "")
    if auth_header != rc_secret:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = payload.get("event", {})
    event_type = event.get("type", "")
    app_user_id = event.get("app_user_id", "")
    product_id = event.get("product_id", "")

    logger.info("RevenueCat webhook: type=%s user=%s product=%s", event_type, app_user_id, product_id)

    if event_type == "TEST":
        # RevenueCat dashboard "Send test event" — prove the alert path end to end.
        alert_from_revenuecat(db, event, None, None)
        return {"status": "ok", "test": True}

    if not app_user_id:
        return {"status": "ignored", "reason": "no app_user_id"}

    tier = RC_PRODUCT_TIERS.get(product_id)

    if event_type in RC_ACTIVE_EVENTS:
        if tier:
            new_credits = get_credits_for_tier(tier)
            await db.users.update_one(
                {"id": app_user_id},
                {"$set": {
                    "subscription_tier": tier,
                    "credits_balance": new_credits,
                    "credits_refresh_at": next_refresh_date(),
                }}
            )
            logger.info("Set subscription_tier=%s credits=%d for user=%s", tier, new_credits, app_user_id)
            # GA4 purchase — the store paths (App Store / Play / web billing)
            # are the live revenue; until now only the Stripe web checkout
            # reported conversions. Only real charges carry a price; GA4
            # dedupes by transaction_id if RevenueCat retries the webhook.
            price = event.get("price") or 0
            if event_type in ("INITIAL_PURCHASE", "RENEWAL") and price > 0:
                ga4.track_purchase(
                    transaction_id=event.get("transaction_id") or event.get("id", ""),
                    value_cents=int(round(price * 100)),
                    item_id=product_id,
                    item_name="%s (%s)" % (
                        "Heritage Keeper" if tier == "heritage" else "Legacy Collection",
                        event.get("store", "unknown"),
                    ),
                    user_id=app_user_id,
                )

    elif event_type in RC_INACTIVE_EVENTS:
        free_credits = get_credits_for_tier(None)
        await db.users.update_one(
            {"id": app_user_id},
            {
                "$unset": {"subscription_tier": ""},
                "$set": {
                    "credits_balance": free_credits,
                    "credits_refresh_at": next_refresh_date(),
                }
            }
        )
        logger.info("Cleared subscription_tier, reset to %d free credits for user=%s", free_credits, app_user_id)

    # Owner sales alert (email). Fire-and-forget; never affects the response.
    user_doc = await db.users.find_one({"id": app_user_id}, {"_id": 0, "email": 1})
    alert_from_revenuecat(db, event, (user_doc or {}).get("email"), tier)

    return {"status": "ok"}


@api_router.post("/subscriptions/webhook/stripe")
async def stripe_webhook(request: Request):
    """
    Receive Stripe subscription events and update user tier.
    Requires STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET in .env.
    """
    stripe_secret = os.environ.get("STRIPE_SECRET_KEY", "")
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

    if not stripe_secret or not webhook_secret:
        logger.warning("Stripe env vars not configured — webhook ignored")
        return {"status": "not_configured"}

    # Verify Stripe signature
    payload_bytes = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        import stripe as stripe_lib
        stripe_lib.api_key = stripe_secret
        event = stripe_lib.Webhook.construct_event(payload_bytes, sig_header, webhook_secret)
    except Exception as e:
        logger.error("Stripe webhook signature verification failed: %s", e)
        raise HTTPException(status_code=400, detail="Invalid Stripe signature")

    event_type = event["type"]
    subscription_obj = event["data"]["object"]

    logger.info("Stripe webhook: type=%s", event_type)

    if event_type in ("customer.subscription.created", "customer.subscription.updated"):
        status_val = subscription_obj.get("status", "")
        if status_val not in ("active", "trialing"):
            return {"status": "ignored", "reason": f"subscription status={status_val}"}

        # Get price ID from subscription items
        items = subscription_obj.get("items", {}).get("data", [])
        price_id = items[0]["price"]["id"] if items else None
        tier = STRIPE_PRICE_TIERS.get(price_id) if price_id else None

        # Match user by Stripe customer email
        customer_email = None
        user_doc = None  # may stay None if the email never matched a user
        try:
            customer = stripe_lib.Customer.retrieve(subscription_obj["customer"])
            customer_email = customer.get("email", "").lower()
        except Exception as e:
            logger.error("Could not retrieve Stripe customer: %s", e)

        if customer_email and tier:
            new_credits = get_credits_for_tier(tier)
            new_refresh = next_refresh_date()
            user_doc = await db.users.find_one({"email": customer_email}, {"_id": 0, "id": 1})
            await db.users.update_one(
                {"email": customer_email},
                {"$set": {
                    "subscription_tier": tier,
                    "stripe_customer_id": subscription_obj["customer"],
                    "credits_balance": new_credits,
                    "credits_refresh_at": new_refresh,
                }}
            )
            logger.info("Set subscription_tier=%s credits=%d for email=%s", tier, new_credits, customer_email)
            # Feed RevenueCat's analytics once per subscription; RevenueCat
            # tracks renewals/cancellations itself via its Stripe connection.
            if event_type == "customer.subscription.created" and user_doc:
                await forward_stripe_sub_to_revenuecat(
                    user_doc.get("id", ""), subscription_obj.get("id", "")
                )
        if event_type == "customer.subscription.created":
            # Owner sales alert — even if the email didn't match a user yet.
            alert_stripe_subscription(db, subscription_obj, event_type, customer_email, tier)
            # GA4 purchase. Sent from here, not the success page, so a buyer
            # who closes the tab still counts as a conversion.
            _meta = subscription_obj.get("metadata") or {}
            _price_key = _meta.get("price_key") or STRIPE_PRICE_KEYS.get(price_id or "")
            if _price_key in STRIPE_PRICE_SPECS:
                _t, _cents, _interval = STRIPE_PRICE_SPECS[_price_key]
                ga4.track_purchase(
                    transaction_id=subscription_obj.get("id", ""),
                    value_cents=_cents,
                    item_id=_price_key,
                    item_name="%s (%s)" % (_t.title(), "annual" if _interval == "year" else "monthly"),
                    user_id=_meta.get("user_id") or (user_doc or {}).get("id", ""),
                    ga_client_id=_meta.get("ga_client_id", ""),
                )

    elif event_type == "checkout.session.completed":
        # Family Legacy gift purchase (mode=payment). Mint the gift code
        # here — payment confirmation is the source of truth.
        session_obj = subscription_obj
        metadata = session_obj.get("metadata") or {}
        if metadata.get("kind") == "family_legacy_gift" and session_obj.get("payment_status") == "paid":
            existing = await db.gifts.find_one({"stripe_session_id": session_obj["id"]})
            if not existing:
                code = _generate_gift_code()
                while await db.gifts.find_one({"code": code}):
                    code = _generate_gift_code()
                purchaser_email = (
                    (session_obj.get("customer_details") or {}).get("email")
                    or session_obj.get("customer_email")
                    or ""
                ).lower()
                await db.gifts.insert_one({
                    "id": str(uuid.uuid4()),
                    "kind": "family_legacy",
                    "code": code,
                    "stripe_session_id": session_obj["id"],
                    "purchaser_email": purchaser_email,
                    "recipient_name": metadata.get("recipient_name") or None,
                    "status": "unredeemed",
                    "cookbook_status": "not_started",  # print pipeline claims this later
                    "created_at": datetime.now(timezone.utc).isoformat(),
                })
                logger.info("Minted family_legacy gift for %s", purchaser_email)
                # Deliver the code by email — before this, the buyer's only
                # copy lived on the /gift/success screen. Fire-and-forget:
                # the webhook must succeed regardless of email state.
                send_email_background(
                    purchaser_email,
                    "Your Family Legacy gift code",
                    gift_code_email_html(code, metadata.get("recipient_name")),
                )
                alert_stripe_gift(db, session_obj, purchaser_email, metadata.get("recipient_name"))
                ga4.track_purchase(
                    transaction_id=session_obj["id"],
                    value_cents=FAMILY_LEGACY_PRICE_CENTS,
                    item_id="family_legacy_gift",
                    item_name="Family Legacy gift (one year)",
                    item_category="gift",
                    ga_client_id=metadata.get("ga_client_id", ""),
                )

    elif event_type == "customer.subscription.deleted":
        customer_id = subscription_obj.get("customer")
        if customer_id:
            free_credits = get_credits_for_tier(None)
            await db.users.update_one(
                {"stripe_customer_id": customer_id},
                {
                    "$unset": {"subscription_tier": ""},
                    "$set": {
                        "credits_balance": free_credits,
                        "credits_refresh_at": next_refresh_date(),
                    }
                }
            )
            logger.info("Cleared subscription_tier, reset to %d free credits for stripe_customer=%s", free_credits, customer_id)
            gone = await db.users.find_one({"stripe_customer_id": customer_id}, {"_id": 0, "email": 1, "subscription_tier": 1})
            alert_stripe_subscription(db, subscription_obj, event_type, (gone or {}).get("email"), None)

    return {"status": "ok"}


# ---- Stripe Checkout (web subscriptions) ----

class CheckoutRequest(BaseModel):
    # Preferred: name the plan and let the server resolve the Stripe price ID,
    # so the Stripe account can move without a frontend redeploy. price_id is
    # still accepted for clients that already send it directly.
    tier: Optional[str] = None
    billing_period: Optional[str] = None
    price_id: Optional[str] = None
    success_url: str = "https://legacytable.app/subscription/success"
    cancel_url: str = "https://legacytable.app/pricing"
    # Browser `_ga` cookie, forwarded so the purchase webhook can attribute
    # the sale to the session and campaign that started it.
    ga_client_id: Optional[str] = None


def _verify_stripe_price(stripe_lib, price_id: str, key: str) -> None:
    """Guard against a price ID belonging to the wrong Stripe account: the
    price must exist on the account the current API key points at, and its
    amount and interval must match what we advertise. Verified once per price
    per process."""
    if price_id in _verified_price_ids:
        return
    _, expected_cents, expected_interval = STRIPE_PRICE_SPECS[key]
    try:
        price = stripe_lib.Price.retrieve(price_id)
    except Exception as e:
        logger.error("Stripe price %s (%s) not retrievable: %s", price_id, key, e)
        raise HTTPException(status_code=500, detail="Payment configuration error — contact support")
    # Stripe objects are not dicts in current stripe-python (`.get` raises
    # AttributeError), so read fields by attribute. getattr tolerates the
    # one-time-price case where `recurring` is None.
    recurring = getattr(price, "recurring", None)
    interval = getattr(recurring, "interval", None)
    unit_amount = getattr(price, "unit_amount", None)
    if unit_amount != expected_cents or interval != expected_interval:
        logger.error(
            "Stripe price %s (%s) mismatch: got %s/%s, expected %s/%s",
            price_id, key, unit_amount, interval,
            expected_cents, expected_interval,
        )
        raise HTTPException(status_code=500, detail="Payment configuration error — contact support")
    _verified_price_ids.add(price_id)


def _is_missing_customer_error(exc: Exception) -> bool:
    """True when Stripe rejected the customer ID itself — the symptom of a
    customer created against a different Stripe account, or since deleted.
    Matched without importing Stripe's error classes, which move between major
    versions of the library."""
    if getattr(exc, "param", None) == "customer":
        return True
    return "no such customer" in str(exc).lower()


async def _create_stripe_customer(stripe_lib, user: dict) -> str:
    """Create a Stripe customer for this user and persist the ID."""
    try:
        customer = stripe_lib.Customer.create(
            email=user.get("email", ""),
            metadata={"legacy_table_user_id": user.get("id", "")},
        )
    except Exception as e:
        logger.error("Failed to create Stripe customer: %s", e)
        raise HTTPException(status_code=500, detail="Could not create customer")
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"stripe_customer_id": customer.id}},
    )
    return customer.id


@api_router.post("/subscriptions/create-checkout-session")
async def create_checkout_session(body: CheckoutRequest, user: dict = Depends(get_current_user)):
    """Create a Stripe Checkout Session for web subscription purchase."""
    stripe_secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not stripe_secret:
        raise HTTPException(status_code=500, detail="Stripe not configured")

    import stripe as stripe_lib
    stripe_lib.api_key = stripe_secret

    # Resolve the plan to a Stripe price ID. Named tier wins; a directly
    # supplied price_id must still be one of ours.
    if body.tier:
        period = "annual" if (body.billing_period or "monthly").lower() == "annual" else "monthly"
        price_key = f"{body.tier.strip().lower()}_{period}"
        if price_key not in STRIPE_PRICE_SPECS:
            raise HTTPException(status_code=400, detail="Invalid plan")
        price_id = STRIPE_PRICE_IDS[price_key]
    else:
        price_id = (body.price_id or "").strip(" ,\n\t\r")
        if price_id not in STRIPE_PRICE_TIERS:
            raise HTTPException(status_code=400, detail="Invalid price ID")
        price_key = STRIPE_PRICE_KEYS[price_id]

    _verify_stripe_price(stripe_lib, price_id, price_key)

    # Reuse existing Stripe customer or create one
    customer_id = user.get("stripe_customer_id") or await _create_stripe_customer(stripe_lib, user)

    def _new_session(cust_id: str):
        return stripe_lib.checkout.Session.create(
            customer=cust_id,
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=body.success_url + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=body.cancel_url,
            allow_promotion_codes=True,
            subscription_data={"metadata": {
                "user_id": user.get("id", ""),
                "ga_client_id": (body.ga_client_id or user.get("ga_client_id") or ""),
                "price_key": price_key,
            }},
        )

    try:
        try:
            session = _new_session(customer_id)
        except Exception as e:
            if not _is_missing_customer_error(e):
                raise
            # The stored customer lives on a different Stripe account — the
            # expected symptom after an account migration. Mint a replacement
            # and retry once, so the user never sees the failure.
            logger.warning(
                "Stripe customer %s unusable for user %s (%s) — recreating",
                customer_id, user.get("id"), e,
            )
            customer_id = await _create_stripe_customer(stripe_lib, user)
            session = _new_session(customer_id)
        _tier, _cents, _interval = STRIPE_PRICE_SPECS[price_key]
        ga4.track_begin_checkout(
            user.get("id", ""),
            tier=_tier,
            billing_period="annual" if _interval == "year" else "monthly",
            value_cents=_cents,
            ga_client_id=(body.ga_client_id or user.get("ga_client_id") or ""),
        )
        return {"checkout_url": session.url}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to create checkout session: %s", e)
        raise HTTPException(status_code=500, detail="Could not create checkout session")


@api_router.post("/subscriptions/create-portal-session")
async def create_portal_session(user: dict = Depends(get_current_user)):
    """Create a Stripe Customer Portal session so users can manage their subscription."""
    stripe_secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not stripe_secret:
        raise HTTPException(status_code=500, detail="Stripe not configured")

    import stripe as stripe_lib
    stripe_lib.api_key = stripe_secret

    customer_id = user.get("stripe_customer_id")
    if not customer_id:
        raise HTTPException(status_code=400, detail="No active subscription found")

    try:
        session = stripe_lib.billing_portal.Session.create(
            customer=customer_id,
            return_url="https://legacytable.app/settings",
        )
        return {"portal_url": session.url}
    except Exception as e:
        if _is_missing_customer_error(e):
            # Customer lives on a different Stripe account, so there is no
            # subscription here to manage. Drop the stale ID so the next
            # checkout starts clean, and answer honestly rather than leaking
            # the Stripe error.
            logger.warning(
                "Stale stripe_customer_id %s for user %s — clearing",
                customer_id, user.get("id"),
            )
            await db.users.update_one(
                {"id": user["id"]},
                {"$unset": {"stripe_customer_id": ""}},
            )
            raise HTTPException(status_code=400, detail="No active subscription found")
        logger.error("Failed to create portal session: %s", e)
        raise HTTPException(status_code=500, detail="Could not create portal session")


# ===================== HEALTH CHECK =====================

# ---- Sample Family & Onboarding ----

SAMPLE_RECIPES = [
    {
        "title": "Grandma's Sunday Pot Roast",
        "ingredients": [
            "3 lb chuck roast", "4 carrots, chunked", "4 potatoes, quartered",
            "1 onion, quartered", "3 cloves garlic", "2 cups beef broth",
            "2 tbsp tomato paste", "1 tsp thyme", "Salt and pepper to taste",
            "2 tbsp olive oil"
        ],
        "instructions": (
            "Season the roast generously with salt and pepper. Heat olive oil in a Dutch oven over "
            "high heat and sear the roast on all sides until deeply browned, about 3-4 minutes per side. "
            "Remove the roast and add onion and garlic, cooking for 2 minutes. Stir in tomato paste and "
            "thyme, then pour in beef broth. Return the roast, bring to a simmer, cover and cook in a "
            "325°F oven for 2.5 hours. Add carrots and potatoes for the last 45 minutes. Rest 10 minutes "
            "before slicing. Serve with the vegetables and pan juices."
        ),
        "story": (
            "Every Sunday after church, Grandma would have this roast waiting. The whole house smelled "
            "like heaven. She always said the secret was patience — low and slow, just like love."
        ),
        "cooking_time": 180,
        "servings": 6,
        "category": "Main Dish",
        "difficulty": "medium",
    },
    {
        "title": "Auntie Mae's Sweet Potato Pie",
        "ingredients": [
            "2 large sweet potatoes", "1/2 cup butter, softened", "1 cup sugar",
            "1/2 cup milk", "2 eggs", "1 tsp vanilla extract",
            "1/2 tsp cinnamon", "1/4 tsp nutmeg", "1 unbaked 9-inch pie crust"
        ],
        "instructions": (
            "Boil sweet potatoes until tender, about 40 minutes. Drain, peel, and mash until smooth. "
            "Preheat oven to 350°F. Beat together sweet potatoes and butter until fluffy. Add sugar, "
            "milk, eggs, vanilla, cinnamon, and nutmeg — mix until well combined. Pour into pie crust. "
            "Bake for 55-60 minutes until a knife inserted in the center comes out clean. "
            "Cool completely before serving. Best with a dollop of whipped cream."
        ),
        "story": (
            "Auntie Mae brought this pie to every family gathering. She never wrote the recipe down — "
            "just pinches of this and handfuls of that. We finally got her to measure it out one "
            "Thanksgiving. Now it lives on for the next generation."
        ),
        "cooking_time": 100,
        "servings": 8,
        "category": "Dessert",
        "difficulty": "easy",
    },
    {
        "title": "Dad's Famous Jerk Chicken",
        "ingredients": [
            "8 chicken thighs", "6 scotch bonnet peppers, seeded", "1 bunch scallions",
            "4 cloves garlic", "2 tbsp soy sauce", "1 tbsp brown sugar",
            "2 tsp allspice", "1 tsp thyme", "1 tsp black pepper",
            "Juice of 2 limes", "2 tbsp vegetable oil"
        ],
        "instructions": (
            "Blend scotch bonnets, scallions, garlic, soy sauce, brown sugar, allspice, thyme, pepper, "
            "lime juice, and oil into a smooth marinade. Score chicken thighs with a knife and coat "
            "generously with marinade. Refrigerate for at least 4 hours, overnight is best. "
            "Grill over medium-high heat for 6-8 minutes per side until charred and cooked through "
            "(internal temp 165°F). Rest 5 minutes before serving with rice and peas."
        ),
        "story": (
            "Dad learned this from his father, who learned it from a cook in Kingston. He says the "
            "secret is the overnight marinade and real scotch bonnets — no substitutes. Every Fourth "
            "of July, the whole block lines up for a plate."
        ),
        "cooking_time": 30,
        "servings": 8,
        "category": "Main Dish",
        "difficulty": "medium",
    },
]


@api_router.post("/onboarding/seed-sample-family")
async def seed_sample_family(user: dict = Depends(get_current_user)):
    """
    Create a sample 'Legacy Family' with demo recipes for first-run users.
    Only works if the user is NOT already in a family.
    """
    if user.get("family_id"):
        raise HTTPException(status_code=400, detail="You are already in a family")

    # Check if user already seeded (idempotency)
    existing = await db.families.find_one({"created_by": user["id"], "is_sample": True})
    if existing:
        raise HTTPException(status_code=400, detail="Sample family already created")

    # Create the sample family
    family_id = str(uuid.uuid4())
    family_doc = {
        "id": family_id,
        "name": f"The {user['name'].split()[0]} Family" if user.get("name") else "My Family",
        # owner_id is required by FamilyResponse — without it, GET /families/{id}
        # 500s for seeded families and clients render "No family yet".
        "owner_id": user["id"],
        "invite_code": str(uuid.uuid4())[:8].upper(),
        "created_by": user["id"],
        "keeper_id": user["id"],
        "is_sample": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.families.insert_one(family_doc)

    # Update user with family
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"family_id": family_id, "role": "keeper"}}
    )

    # Seed sample recipes
    now = datetime.now(timezone.utc)
    for i, recipe_data in enumerate(SAMPLE_RECIPES):
        recipe_doc = {
            "id": str(uuid.uuid4()),
            "family_id": family_id,
            "title": recipe_data["title"],
            "ingredients": recipe_data["ingredients"],
            "instructions": recipe_data["instructions"],
            "story": recipe_data.get("story"),
            "photos": [],
            "cooking_time": recipe_data["cooking_time"],
            "servings": recipe_data["servings"],
            "category": recipe_data["category"],
            "difficulty": recipe_data["difficulty"],
            "author_id": user["id"],
            "author_name": user.get("name", "Family Chef"),
            "created_at": (now - timedelta(days=i)).isoformat(),
        }
        await db.recipes.insert_one(recipe_doc)

    logger.info("Seeded sample family=%s with %d recipes for user=%s", family_id, len(SAMPLE_RECIPES), user["id"])

    return {
        "family_id": family_id,
        "family_name": family_doc["name"],
        "recipes_created": len(SAMPLE_RECIPES),
        "message": "Welcome to Legacy Table! We've added some sample recipes to get you started.",
    }


# ---- Voice keepsake public listen ----
#
# The QR code printed in a Family Legacy cookbook resolves here. No auth:
# the unguessable token IS the capability — grandma's book must play in any
# browser with zero accounts. Owners rotate access implicitly by deleting
# the recipe.

_AUDIO_MEDIA_TYPES = {
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
    "webm": "audio/webm",
}


# ---- Recipe photo serving ----
#
# <img> tags and Image.network can't send a Bearer token, so photos are
# served by capability like /listen: the unguessable 32-hex token IS the
# access control, and deleting the photo (or recipe) revokes it. Tokens are
# minted per upload and never reused, so responses are immutable-cacheable.

@api_router.get("/photos/{token}")
async def get_recipe_photo(token: str):
    recipe = await db.recipes.find_one(
        {"photo_meta.token": token}, {"_id": 0, "photo_meta": 1})
    if not recipe:
        raise HTTPException(status_code=404, detail="Photo not found")
    meta = next(
        (m for m in recipe.get("photo_meta", []) if m.get("token") == token),
        None)
    if not meta:
        raise HTTPException(status_code=404, detail="Photo not found")
    try:
        data = await get_photo(meta["storage_key"])
    except (PhotoStorageError, PhotoStorageNotConfigured):
        logger.exception("Photo fetch failed for key=%s", meta["storage_key"])
        raise HTTPException(
            status_code=503, detail="Photo is temporarily unavailable")
    return Response(
        content=data,
        media_type=meta.get("content_type", "image/jpeg"),
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Disposition": "inline",
        },
    )


@api_router.get("/listen/{token}")
async def listen_voice_note(token: str):
    recipe = await db.recipes.find_one(
        {"voice_token": token}, {"_id": 0, "voice_note": 1, "voice_meta": 1})
    if not recipe:
        raise HTTPException(status_code=404, detail="Voice note not found")
    meta = recipe.get("voice_meta") or {}
    vn = recipe.get("voice_note")
    if meta.get("storage_key"):
        try:
            audio = await get_voice_audio(meta["storage_key"])
        except (VoiceStorageError, VoiceStorageNotConfigured):
            logger.exception("Voice fetch failed for key=%s", meta["storage_key"])
            raise HTTPException(
                status_code=503, detail="Voice note is temporarily unavailable")
        fmt = meta.get("format", "mp4")
    elif vn:
        # Legacy embedded audio — recipes created before the bucket migration.
        try:
            audio = base64.b64decode(vn["audio"])
        except Exception:
            raise HTTPException(status_code=404, detail="Voice note not found")
        fmt = vn.get("format", "mp4")
    else:
        raise HTTPException(status_code=404, detail="Voice note not found")
    media_type = _AUDIO_MEDIA_TYPES.get(fmt, "audio/mpeg")
    return Response(
        content=audio,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "Content-Disposition": "inline",
        },
    )


@api_router.get("/listen/{token}/meta")
async def listen_voice_note_meta(token: str):
    """Title/author for the public listen page — never the recipe body."""
    recipe = await db.recipes.find_one(
        {"voice_token": token},
        {"_id": 0, "title": 1, "author_name": 1, "voice_meta": 1,
         "voice_note.duration_seconds": 1, "voice_note.format": 1})
    if not recipe:
        raise HTTPException(status_code=404, detail="Voice note not found")
    vn = recipe.get("voice_meta") or recipe.get("voice_note") or {}
    return {
        "title": recipe.get("title"),
        "author_name": recipe.get("author_name"),
        "duration_seconds": vn.get("duration_seconds"),
        "format": vn.get("format", "mp4"),
    }


# ---- Push notifications (FCM) ----
#
# Firebase here is delivery-only: tokens live in OUR Mongo (`push_tokens`),
# targeting logic lives here, FCM just carries the message to the device.
# Requires the FIREBASE_SERVICE_ACCOUNT env var (service-account JSON from
# Firebase console → Project settings → Service accounts); without it every
# send is a logged no-op.

class PushRegisterRequest(BaseModel):
    token: str
    platform: str  # "ios" | "android"


@api_router.post("/push/register")
async def push_register(req: PushRegisterRequest, user: dict = Depends(get_current_user)):
    await db.push_tokens.update_one(
        {"token": req.token},
        {"$set": {
            "token": req.token,
            "platform": req.platform,
            "user_id": user["id"],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    return {"ok": True}


# Weekly prompts, brand voice: warm, intentional, never sales-y. Rotated by
# ISO week number so every device gets the same prompt in a given week.
WEEKLY_PROMPTS = [
    "Who taught you the dish everyone asks you to bring? Record them telling it — 60 seconds is enough.",
    "What's the recipe nobody has written down yet? Say it out loud before it slips away.",
    "Ask the eldest cook in your family how they learned. Press record first.",
    "What did your kitchen smell like on Sunday mornings? There's a recipe in that memory.",
    "Which dish means 'home' in your family? Add its story this week.",
    "Someone in your family measures by feel. Record them explaining 'until it looks right.'",
    "What's cooking for the next holiday? Save the recipe — and the voice that goes with it.",
    "Whose handwriting is on your oldest recipe card? Scan it before it fades.",
    "Which dish would you miss the most? Make sure it's at the table — record it this week.",
    "Ask about the recipe that traveled the farthest to reach your family. Save the journey too.",
    "What do the little ones always ask for? One day they'll want to make it themselves.",
    "Record someone you love explaining dinner. You'll be glad you did.",
]

_PUSH_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


def _fcm_credentials():
    """Sync (wrapped in to_thread): mint an OAuth2 token from the service account."""
    import google.auth.transport.requests
    from google.oauth2 import service_account

    info = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=[_PUSH_SCOPE])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token, info["project_id"]


async def send_push_to_all(title: str, body: str, data: Optional[dict] = None) -> dict:
    if not os.environ.get("FIREBASE_SERVICE_ACCOUNT"):
        logger.info("Push skipped: FIREBASE_SERVICE_ACCOUNT not configured")
        return {"sent": 0, "failed": 0, "skipped": True}

    docs = await db.push_tokens.find({}, {"_id": 0, "token": 1}).to_list(10000)
    tokens = sorted({d["token"] for d in docs})
    if not tokens:
        return {"sent": 0, "failed": 0}

    access_token, project_id = await asyncio.to_thread(_fcm_credentials)
    url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    headers = {"Authorization": f"Bearer {access_token}"}

    sent, failed, dead = 0, 0, []
    async with httpx.AsyncClient(timeout=10) as http:
        for token in tokens:
            message = {"message": {
                "token": token,
                "notification": {"title": title, "body": body},
                "data": {k: str(v) for k, v in (data or {}).items()},
            }}
            try:
                resp = await http.post(url, json=message, headers=headers)
                if resp.status_code == 200:
                    sent += 1
                else:
                    failed += 1
                    # UNREGISTERED / INVALID_ARGUMENT → token is dead, prune it.
                    if resp.status_code in (400, 404):
                        dead.append(token)
            except httpx.HTTPError:
                failed += 1

    if dead:
        await db.push_tokens.delete_many({"token": {"$in": dead}})
    logger.info("Push: sent=%d failed=%d pruned=%d", sent, failed, len(dead))
    return {"sent": sent, "failed": failed}


def _current_week_prompt(now: datetime) -> str:
    return WEEKLY_PROMPTS[int(now.strftime("%V")) % len(WEEKLY_PROMPTS)]


async def weekly_prompt_loop():
    """Fire the family prompt once per week: Sunday 16:00–17:00 UTC.

    Idempotent across restarts and multiple checks within the hour via the
    ISO-week marker in `app_state`.
    """
    while True:
        try:
            now = datetime.now(timezone.utc)
            if now.weekday() == 6 and now.hour == 16:  # Sunday
                week_key = now.strftime("%G-W%V")
                state = await db.app_state.find_one({"key": "weekly_prompt"})
                if not state or state.get("last_sent") != week_key:
                    result = await send_push_to_all(
                        "This week at the table",
                        _current_week_prompt(now),
                        {"route": "/voice-recipe"},
                    )
                    if not result.get("skipped"):
                        await db.app_state.update_one(
                            {"key": "weekly_prompt"},
                            {"$set": {"last_sent": week_key,
                                      "sent_at": now.isoformat(),
                                      "result": result}},
                            upsert=True,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("weekly prompt loop error")
        await asyncio.sleep(1800)


@api_router.post("/push/send-weekly-prompt")
async def send_weekly_prompt_now(user: dict = Depends(get_current_user)):
    """Manual trigger for testing. Restricted to PUSH_ADMIN_EMAILS."""
    admins = {e.strip().lower() for e in os.environ.get("PUSH_ADMIN_EMAILS", "").split(",") if e.strip()}
    if user.get("email", "").lower() not in admins:
        raise HTTPException(status_code=403, detail="Not authorized")
    now = datetime.now(timezone.utc)
    return await send_push_to_all(
        "This week at the table",
        _current_week_prompt(now),
        {"route": "/voice-recipe"},
    )


# ---- Cookbook print pipeline (Family Legacy physical payoff) ----
#
# Family's recipes -> interior PDF (QR voice pages) + wraparound cover ->
# Lulu Print API -> a book on grandma's shelf. Artifact PDFs live in
# GridFS and are served publicly by unguessable token so Lulu can fetch
# them. Sandbox/production selected via LULU_USE_SANDBOX.

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

import cookbook_print as cbp

_cookbook_artifacts = AsyncIOMotorGridFSBucket(db, bucket_name="cookbook_artifacts")

PUBLIC_WEB_BASE = os.environ.get("PUBLIC_WEB_BASE", "https://legacytable.app")
PUBLIC_API_BASE = os.environ.get("PUBLIC_API_BASE", "https://api.legacytable.app")


def _is_push_admin(user: dict) -> bool:
    admins = {e.strip().lower() for e in os.environ.get("PUSH_ADMIN_EMAILS", "").split(",") if e.strip()}
    return user.get("email", "").lower() in admins


async def _store_cookbook_artifact(pdf_bytes: bytes, filename: str) -> str:
    token = uuid.uuid4().hex
    await _cookbook_artifacts.upload_from_stream(
        token, pdf_bytes,
        metadata={"filename": filename,
                  "created_at": datetime.now(timezone.utc).isoformat()})
    return token


@api_router.get("/cookbook/artifact/{token}")
async def get_cookbook_artifact(token: str):
    """Public by token — this is the URL Lulu fetches the PDFs from, and
    the URL the family proofs their book at."""
    try:
        stream = await _cookbook_artifacts.open_download_stream_by_name(token)
        data = await stream.read()
    except Exception:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": "inline; filename=cookbook.pdf"})


async def _family_and_recipes_for_print(user: dict):
    family_id = user.get("family_id")
    if not family_id:
        raise HTTPException(status_code=400, detail="You need to be in a family first")
    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    recipes = await db.recipes.find(
        {"family_id": family_id}, {"_id": 0, "voice_note": 0}
    ).sort("created_at", 1).to_list(500)
    if not recipes:
        raise HTTPException(status_code=400, detail="No recipes to print yet")
    # cookbook_print renders the first photo from base64; hydrate it from
    # the bucket for bucket-backed recipes. A fetch failure just prints
    # that recipe photoless — a missing photo must never block the book.
    semaphore = asyncio.Semaphore(8)

    async def _hydrate(recipe):
        meta = recipe.get("photo_meta") or []
        if not meta:
            return
        try:
            async with semaphore:
                data = await get_photo(meta[0]["storage_key"])
            recipe["photos"] = [base64.b64encode(data).decode()]
        except (PhotoStorageError, PhotoStorageNotConfigured):
            logger.warning(
                "Cookbook photo fetch failed for key=%s", meta[0]["storage_key"])
            recipe["photos"] = []

    await asyncio.gather(*(_hydrate(r) for r in recipes))
    return family, recipes


class CookbookPreviewRequest(BaseModel):
    hardcover: bool = True


@api_router.post("/cookbook/print/preview")
async def cookbook_print_preview(body: CookbookPreviewRequest,
                                 user: dict = Depends(get_current_user)):
    """Generate the interior PDF so the family can proof their book."""
    family, recipes = await _family_and_recipes_for_print(user)
    pdf, pages = await asyncio.to_thread(
        cbp.generate_interior_pdf, family, recipes, PUBLIC_WEB_BASE,
        body.hardcover)
    token = await _store_cookbook_artifact(pdf, "interior-preview.pdf")
    return {
        "pages": pages,
        "artifact_url": f"{PUBLIC_API_BASE}/api/cookbook/artifact/{token}",
    }


class CookbookOrderRequest(BaseModel):
    name: str
    street1: str
    street2: Optional[str] = None
    city: str
    state_code: str
    postcode: str
    country_code: str = "US"
    phone_number: Optional[str] = None
    hardcover: bool = True
    # Lulu split ground into GROUND_HD/GROUND_BUS; plain GROUND is not
    # offered for US residential addresses (sandbox-verified 2026-07-08).
    shipping_level: str = "MAIL"


@api_router.post("/cookbook/print/order")
async def cookbook_print_order(body: CookbookOrderRequest,
                               user: dict = Depends(get_current_user)):
    """Order the printed book. Entitled by an unclaimed Family Legacy gift
    (cookbook_status not_started) — or push-admins, for sandbox testing."""
    gift = await db.gifts.find_one({
        "redeemed_by": user["id"], "status": "redeemed",
        "cookbook_status": "not_started"})
    if not gift and not _is_push_admin(user):
        raise HTTPException(
            status_code=403,
            detail="A printed cookbook comes with the Family Legacy gift")

    family, recipes = await _family_and_recipes_for_print(user)
    pod_package = (cbp.POD_PACKAGE_HARDCOVER if body.hardcover
                   else cbp.POD_PACKAGE_SOFTCOVER)

    interior_pdf, pages = await asyncio.to_thread(
        cbp.generate_interior_pdf, family, recipes, PUBLIC_WEB_BASE,
        body.hardcover)

    try:
        dims = await cbp.lulu_cover_dimensions(pod_package, pages,
                                               hardcover=body.hardcover)
    except Exception as e:
        logger.error("Lulu cover dimensions failed: %s", e)
        raise HTTPException(status_code=502, detail="Print service unavailable")

    cover_pdf = await asyncio.to_thread(
        cbp.generate_cover_pdf, family, dims["width"], dims["height"],
        dims["spine_width"])

    interior_token = await _store_cookbook_artifact(interior_pdf, "interior.pdf")
    cover_token = await _store_cookbook_artifact(cover_pdf, "cover.pdf")
    interior_url = f"{PUBLIC_API_BASE}/api/cookbook/artifact/{interior_token}"
    cover_url = f"{PUBLIC_API_BASE}/api/cookbook/artifact/{cover_token}"

    order_id = str(uuid.uuid4())
    shipping = {
        "name": body.name,
        "street1": body.street1,
        **({"street2": body.street2} if body.street2 else {}),
        "city": body.city,
        "state_code": body.state_code,
        "postcode": body.postcode,
        "country_code": body.country_code,
        **({"phone_number": body.phone_number} if body.phone_number else {}),
    }

    try:
        job = await cbp.lulu_create_print_job(
            pod_package_id=pod_package, page_count=pages,
            interior_url=interior_url, cover_url=cover_url,
            shipping=shipping, external_id=order_id,
            shipping_level=body.shipping_level)
    except Exception as e:
        logger.error("Lulu print job creation failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not place the print order")

    await db.cookbook_orders.insert_one({
        "id": order_id,
        "user_id": user["id"],
        "family_id": user.get("family_id"),
        "gift_id": gift["id"] if gift else None,
        "lulu_job_id": str(job.get("id")),
        "pod_package_id": pod_package,
        "pages": pages,
        "interior_url": interior_url,
        "cover_url": cover_url,
        "status": (job.get("status") or {}).get("name", "CREATED"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    if gift:
        await db.gifts.update_one(
            {"id": gift["id"]}, {"$set": {"cookbook_status": "ordered",
                                          "cookbook_order_id": order_id}})
    logger.info("Cookbook order %s placed (lulu job %s, %d pages)",
                order_id, job.get("id"), pages)
    return {"order_id": order_id, "pages": pages,
            "status": (job.get("status") or {}).get("name", "CREATED")}


@api_router.get("/cookbook/print/order/{order_id}")
async def cookbook_print_order_status(order_id: str,
                                      user: dict = Depends(get_current_user)):
    order = await db.cookbook_orders.find_one({"id": order_id}, {"_id": 0})
    if not order or (order["user_id"] != user["id"] and not _is_push_admin(user)):
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        live = await cbp.lulu_print_job_status(order["lulu_job_id"])
        status_name = (live.get("status") or {}).get("name", order["status"])
        if status_name != order["status"]:
            await db.cookbook_orders.update_one(
                {"id": order_id}, {"$set": {"status": status_name}})
        order["status"] = status_name
    except Exception:
        pass  # return last-known status if Lulu is unreachable
    return order


# ---- Family Legacy gift (third offering: $99 one-time, web-only) ----
#
# The Storyworth-shaped move: bought by the keeper's daughter as a gift,
# one payment (never a recurring charge on the buyer's card), the recipient
# redeems a code for one year of family_legacy + a printed cookbook credit.
# Existing Heritage/Legacy store tiers are untouched.

FAMILY_LEGACY_PRICE_CENTS = 9900
_GIFT_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L


def _generate_gift_code() -> str:
    import secrets
    raw = "".join(secrets.choice(_GIFT_CODE_ALPHABET) for _ in range(8))
    return f"GIFT-{raw[:4]}-{raw[4:]}"


class GiftCheckoutRequest(BaseModel):
    purchaser_email: EmailStr
    recipient_name: Optional[str] = None
    # Browser `_ga` cookie, forwarded so the gift purchase attributes to the
    # campaign that drove it.
    ga_client_id: Optional[str] = None
    success_url: str = "https://legacytable.app/gift/success"
    cancel_url: str = "https://legacytable.app/gift"


@api_router.post("/gift/checkout")
async def create_gift_checkout(body: GiftCheckoutRequest):
    """Public — the buyer usually has no Legacy Table account. One-time
    payment with inline price_data (no Stripe dashboard setup needed)."""
    stripe_secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not stripe_secret:
        raise HTTPException(status_code=500, detail="Stripe not configured")

    import stripe as stripe_lib
    stripe_lib.api_key = stripe_secret

    try:
        session = stripe_lib.checkout.Session.create(
            mode="payment",
            customer_email=body.purchaser_email,
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "unit_amount": FAMILY_LEGACY_PRICE_CENTS,
                    "product_data": {
                        "name": "Family Legacy — one year",
                        "description": (
                            "A year of Legacy Table for their whole family, "
                            "plus a printed heirloom cookbook whose pages "
                            "play the voices behind the recipes."
                        ),
                    },
                },
                "quantity": 1,
            }],
            metadata={
                "kind": "family_legacy_gift",
                "recipient_name": body.recipient_name or "",
                "ga_client_id": body.ga_client_id or "",
            },
            success_url=body.success_url + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=body.cancel_url,
            allow_promotion_codes=True,
        )
        return {"checkout_url": session.url}
    except Exception as e:
        logger.error("Failed to create gift checkout session: %s", e)
        raise HTTPException(status_code=500, detail="Could not create checkout session")


@api_router.get("/gift/by-session/{session_id}")
async def get_gift_by_session(session_id: str):
    """Success-page lookup. Knowledge of the Stripe session id (from the
    redirect URL) is the capability; returns 404 while the webhook is still
    minting so the page can poll briefly."""
    gift = await db.gifts.find_one(
        {"stripe_session_id": session_id},
        {"_id": 0, "code": 1, "status": 1, "recipient_name": 1})
    if not gift:
        raise HTTPException(status_code=404, detail="Gift not ready yet")
    return gift


class GiftRedeemRequest(BaseModel):
    code: str


@api_router.post("/gift/redeem")
async def redeem_gift(body: GiftRedeemRequest, user: dict = Depends(get_current_user)):
    code = body.code.strip().upper()
    gift = await db.gifts.find_one({"code": code})
    if not gift:
        raise HTTPException(status_code=404, detail="That gift code isn't valid")
    if gift.get("status") != "unredeemed":
        raise HTTPException(status_code=400, detail="This gift has already been redeemed")

    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=365)).isoformat()

    # Claim atomically so two simultaneous redemptions can't both win.
    claimed = await db.gifts.find_one_and_update(
        {"code": code, "status": "unredeemed"},
        {"$set": {
            "status": "redeemed",
            "redeemed_by": user["id"],
            "redeemed_at": now.isoformat(),
            "expires_at": expires_at,
        }})
    if not claimed:
        raise HTTPException(status_code=400, detail="This gift has already been redeemed")

    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {
            "subscription_tier": "family_legacy",
            "gift_expires_at": expires_at,
            "credits_balance": get_credits_for_tier("family_legacy"),
            "credits_refresh_at": next_refresh_date(),
        }})
    logger.info("Gift %s redeemed by user=%s", code, user["id"])
    return {"ok": True, "tier": "family_legacy", "expires_at": expires_at}


# ---- Marketing ----

class EmailSignupRequest(BaseModel):
    email: EmailStr
    source: Optional[str] = None
    # Honeypot: real users never fill this hidden field; bots do.
    website: Optional[str] = None


@api_router.post("/marketing/email-signup")
async def email_signup(req: EmailSignupRequest):
    """Public email capture from the landing page. Idempotent per email."""
    if req.website:
        return {"ok": True}  # honeypot tripped — pretend success, store nothing
    email = req.email.lower()
    existing = await db.email_signups.find_one({"email": email})
    if not existing:
        await db.email_signups.insert_one({
            "id": str(uuid.uuid4()),
            "email": email,
            "source": req.source or "landing",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
    return {"ok": True}


@api_router.get("/marketing/email-signups/export")
async def export_email_signups(user: dict = Depends(get_current_user)):
    """Admin-only export of the landing-page email list (was write-only).

    Reuses the PUSH_ADMIN_EMAILS allowlist. Returns JSON rows ready to
    paste into an ESP (Resend Audiences, a spreadsheet, etc.).
    """
    if not _is_push_admin(user):
        raise HTTPException(status_code=403, detail="Not authorized")
    rows = await db.email_signups.find({}, {"_id": 0}).sort("created_at", 1).to_list(50000)
    return {"count": len(rows), "signups": rows}


# ---- Credits API ----

class CreditsResponse(BaseModel):
    credits_balance: int
    credits_refresh_at: Optional[str] = None
    tier: Optional[str] = None
    monthly_allowance: int


@api_router.get("/credits", response_model=CreditsResponse)
async def get_credits(user: dict = Depends(get_current_user)):
    """Return current credit balance, next refresh date, and tier info."""
    user = await refresh_credits_if_needed(user)
    tier = user.get("subscription_tier")
    return CreditsResponse(
        credits_balance=user.get("credits_balance", 0),
        credits_refresh_at=user.get("credits_refresh_at"),
        tier=tier,
        monthly_allowance=get_credits_for_tier(tier),
    )


class UseCreditsRequest(BaseModel):
    feature: str  # e.g. "recipe_scan", "voice_to_recipe"


class UseCreditsResponse(BaseModel):
    success: bool
    credits_remaining: int
    credits_used: int


@api_router.post("/credits/use", response_model=UseCreditsResponse)
async def use_credits(body: UseCreditsRequest, user: dict = Depends(get_current_user)):
    """Consume credits for an AI feature. Returns updated balance."""
    if body.feature not in CREDIT_COSTS:
        raise HTTPException(status_code=400, detail=f"Unknown feature: {body.feature}")

    cost = CREDIT_COSTS[body.feature]
    user = await consume_credit(user, body.feature)
    return UseCreditsResponse(
        success=True,
        credits_remaining=user.get("credits_balance", 0),
        credits_used=cost,
    )


# ---- Backup & Export ----

@api_router.get("/export/recipes")
async def export_recipes(user: dict = Depends(get_current_user)):
    """
    Export all of the user's family recipes as a JSON backup.
    Includes recipe data, comments count, and family info.
    Strips base64 photo data to keep the export manageable.
    """
    family_id = user.get("family_id")
    if not family_id:
        raise HTTPException(status_code=400, detail="You need to be in a family to export recipes")

    family = await db.families.find_one({"id": family_id}, {"_id": 0})
    recipes_cursor = db.recipes.find({"family_id": family_id}, {"_id": 0})
    recipes = await recipes_cursor.to_list(length=1000)

    # Strip heavy base64 photo data, keep count
    for r in recipes:
        r["photo_count"] = _recipe_photo_count(r)
        r["photos"] = []  # Clear base64 data from export
        # Storage keys and photo tokens are operational state, not export data.
        r.pop("photo_meta", None)
        # Reconciliation metadata is operational state, never customer export data.
        r.pop("import_receipt_reference", None)

    export_data = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "exported_by": {
            "id": user["id"],
            "name": user.get("name"),
            "email": user.get("email"),
        },
        "family": {
            "id": family_id,
            "name": family.get("name") if family else None,
        },
        "recipe_count": len(recipes),
        "recipes": recipes,
        "app_version": "1.0.4",
        "format_version": "1.0",
    }

    logger.info("Exported %d recipes for user=%s family=%s", len(recipes), user["id"], family_id)
    return export_data


# ---- Founder Badge ----

# Users who signed up before this date get a Founder badge
FOUNDER_CUTOFF = "2026-06-01T00:00:00+00:00"


@api_router.get("/badges")
async def get_badges(user: dict = Depends(get_current_user)):
    """Return badges the user has earned."""
    badges = []

    # Founder badge — signed up before cutoff
    created_at = user.get("created_at", "")
    try:
        if created_at and created_at < FOUNDER_CUTOFF:
            badges.append({
                "id": "founder",
                "name": "Founding Family",
                "description": "Joined Legacy Table in its earliest days",
                "icon": "flame",
                "color": "#D97706",
            })
    except (TypeError, ValueError):
        pass

    # Recipe milestones
    family_id = user.get("family_id")
    if family_id:
        recipe_count = await db.recipes.count_documents({"family_id": family_id, "author_id": user["id"]})
        if recipe_count >= 1:
            badges.append({
                "id": "first_recipe",
                "name": "First Dish",
                "description": "Added your first family recipe",
                "icon": "chef-hat",
                "color": "#059669",
            })
        if recipe_count >= 10:
            badges.append({
                "id": "recipe_collector",
                "name": "Recipe Collector",
                "description": "Added 10 family recipes",
                "icon": "book-open",
                "color": "#7C3AED",
            })
        if recipe_count >= 50:
            badges.append({
                "id": "legacy_keeper",
                "name": "Legacy Keeper",
                "description": "Added 50 family recipes",
                "icon": "crown",
                "color": "#DC2626",
            })

    # Family keeper badge
    if user.get("role") == "keeper":
        badges.append({
            "id": "family_keeper",
            "name": "Family Keeper",
            "description": "You manage your family's recipe collection",
            "icon": "users",
            "color": "#2563EB",
        })

    return {"badges": badges}


# ===================== AI RECIPE SCANNER (Milestone 2.1) =====================

RECIPE_SCAN_PROMPT = """You are a recipe extraction assistant for a family recipe app called Legacy Table.
Analyze this image of a recipe (handwritten, printed, or from a book/card) and extract the following structured data.

Return ONLY valid JSON with these exact keys:
{
  "title": "Recipe title",
  "ingredients": ["ingredient 1 with quantity", "ingredient 2 with quantity", ...],
  "instructions": "Full cooking instructions as a single string with paragraph breaks",
  "cooking_time": 30,
  "servings": 4,
  "category": "Main Course",
  "difficulty": "easy",
  "story": "Any personal notes, history, or story visible on the recipe card (or null if none)"
}

Rules:
- cooking_time is in minutes (integer). Estimate if not stated.
- servings is an integer. Estimate if not stated (default 4).
- category must be one of: Main Course, Appetizer, Dessert, Soup, Salad, Breakfast, Snack, Beverage
- difficulty must be one of: easy, medium, hard (estimate based on complexity)
- Keep ingredients as a clean list with quantities
- Instructions should be clear, readable paragraphs
- If you see a story, family note, or dedication on the card, capture it in "story"
- Return ONLY the JSON object, no markdown, no explanation"""


@api_router.post("/ai/scan-recipe")
async def scan_recipe(request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Scan a photo of a recipe and extract structured data using GPT-4 Vision."""
    if not openai_client:
        raise HTTPException(status_code=503, detail="AI features are not configured")

    user = await get_current_user(credentials)

    # Consume credit
    user = await consume_credit(user, "recipe_scan")

    body = await request.json()
    image_data = body.get("image")  # Base64 data URL
    if not image_data:
        raise HTTPException(status_code=400, detail="No image provided")

    # Handle data URL format: strip prefix if present
    if image_data.startswith("data:"):
        # e.g., data:image/jpeg;base64,/9j/4AAQ...
        image_data_b64 = image_data.split(",", 1)[1] if "," in image_data else image_data
        media_type = image_data.split(";")[0].split(":")[1] if ";" in image_data else "image/jpeg"
    else:
        image_data_b64 = image_data
        media_type = "image/jpeg"

    try:
        response = await openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": RECIPE_SCAN_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{media_type};base64,{image_data_b64}",
                                "detail": "high",
                            },
                        },
                    ],
                }
            ],
            max_tokens=2000,
            temperature=0.1,
        )

        result_text = response.choices[0].message.content.strip()

        # Parse JSON — strip markdown fences if present
        if result_text.startswith("```"):
            result_text = result_text.split("\n", 1)[1] if "\n" in result_text else result_text[3:]
            if result_text.endswith("```"):
                result_text = result_text[:-3]
            result_text = result_text.strip()

        recipe_data = json.loads(result_text)

        # Validate required fields
        required = ["title", "ingredients", "instructions"]
        for field in required:
            if field not in recipe_data or not recipe_data[field]:
                raise ValueError(f"Missing required field: {field}")

        # Set defaults for optional fields
        recipe_data.setdefault("cooking_time", 30)
        recipe_data.setdefault("servings", 4)
        recipe_data.setdefault("category", "Main Course")
        recipe_data.setdefault("difficulty", "easy")
        recipe_data.setdefault("story", None)

        return {
            "success": True,
            "recipe": recipe_data,
            "credits_remaining": user.get("credits_balance", 0),
        }

    except json.JSONDecodeError as e:
        logger.error("AI recipe scan JSON parse error: %s", e)
        raise HTTPException(status_code=422, detail="AI could not parse this image into a recipe. Try a clearer photo.")
    except Exception as e:
        logger.error("AI recipe scan error: %s", e)
        raise HTTPException(status_code=500, detail=f"AI processing failed: {str(e)}")


# ===================== VOICE-TO-RECIPE (Milestone 2.2) =====================

VOICE_RECIPE_PROMPT = """You are a recipe structuring assistant for a family recipe app called Legacy Table.
The user dictated a recipe by voice. The transcription is below. Extract and structure it into a clean recipe.

Return ONLY valid JSON with these exact keys:
{
  "title": "Recipe title (infer from context if not stated)",
  "ingredients": ["ingredient 1 with quantity", "ingredient 2 with quantity", ...],
  "instructions": "Full cooking instructions as a single string with paragraph breaks",
  "cooking_time": 30,
  "servings": 4,
  "category": "Main Course",
  "difficulty": "easy",
  "story": "Any personal story or context the speaker mentioned (or null)"
}

Rules:
- Clean up filler words (um, uh, like, you know) from instructions
- Organize rambling narration into clear step-by-step instructions
- Extract ingredient quantities even if stated informally ("about two cups of flour" → "2 cups flour")
- cooking_time in minutes, servings as integer
- category: Main Course, Appetizer, Dessert, Soup, Salad, Breakfast, Snack, or Beverage
- difficulty: easy, medium, or hard
- If the speaker shares personal stories or memories, capture them in "story"
- Return ONLY the JSON object"""


@api_router.post("/ai/voice-to-recipe")
async def voice_to_recipe(request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Transcribe audio of a spoken recipe and extract structured data."""
    if not openai_client:
        raise HTTPException(status_code=503, detail="AI features are not configured")

    user = await get_current_user(credentials)

    # Consume credit (voice costs 2)
    user = await consume_credit(user, "voice_to_recipe")

    body = await request.json()
    audio_data = body.get("audio")  # Base64 encoded audio
    audio_format = body.get("format", "webm")  # webm, mp4, wav, etc.

    if not audio_data:
        raise HTTPException(status_code=400, detail="No audio provided")

    # Strip data URL prefix if present
    if audio_data.startswith("data:"):
        audio_data = audio_data.split(",", 1)[1] if "," in audio_data else audio_data

    try:
        # Step 1: Transcribe with Whisper
        import tempfile
        audio_bytes = base64.b64decode(audio_data)

        with tempfile.NamedTemporaryFile(suffix=f".{audio_format}", delete=True) as tmp:
            tmp.write(audio_bytes)
            tmp.flush()

            with open(tmp.name, "rb") as audio_file:
                transcript = await openai_client.audio.transcriptions.create(
                    model="whisper-1",
                    file=audio_file,
                    language="en",
                )

        transcription_text = transcript.text
        if not transcription_text or len(transcription_text.strip()) < 10:
            raise HTTPException(status_code=422, detail="Could not transcribe audio. Please speak clearly and try again.")

        # Step 2: Structure with GPT-4o
        response = await openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": VOICE_RECIPE_PROMPT},
                {"role": "user", "content": f"Here is the transcription of a spoken recipe:\n\n{transcription_text}"},
            ],
            max_tokens=2000,
            temperature=0.1,
        )

        result_text = response.choices[0].message.content.strip()

        # Parse JSON
        if result_text.startswith("```"):
            result_text = result_text.split("\n", 1)[1] if "\n" in result_text else result_text[3:]
            if result_text.endswith("```"):
                result_text = result_text[:-3]
            result_text = result_text.strip()

        recipe_data = json.loads(result_text)

        # Validate
        required = ["title", "ingredients", "instructions"]
        for field in required:
            if field not in recipe_data or not recipe_data[field]:
                raise ValueError(f"Missing required field: {field}")

        recipe_data.setdefault("cooking_time", 30)
        recipe_data.setdefault("servings", 4)
        recipe_data.setdefault("category", "Main Course")
        recipe_data.setdefault("difficulty", "easy")
        recipe_data.setdefault("story", None)

        return {
            "success": True,
            "transcription": transcription_text,
            "recipe": recipe_data,
            "credits_remaining": user.get("credits_balance", 0),
        }

    except json.JSONDecodeError as e:
        logger.error("Voice recipe JSON parse error: %s", e)
        raise HTTPException(status_code=422, detail="AI could not structure the transcription into a recipe. Try speaking more clearly.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Voice-to-recipe error: %s", e)
        raise HTTPException(status_code=500, detail=f"AI processing failed: {str(e)}")


# ===================== SAVE FROM SOCIAL MEDIA (Milestone 3.2) =====================

SOCIAL_RECIPE_PROMPT = """You are a recipe extraction assistant for Legacy Table, a family recipe app.
The user pasted a link to a cooking video or post from social media. Below is the metadata we extracted from the page (title, description, author, thumbnail).

Using this metadata, create a structured recipe. If the description doesn't contain a full recipe, do your best to infer reasonable ingredients and instructions from the title and description.

Return ONLY valid JSON:
{
  "title": "Recipe title",
  "ingredients": ["ingredient 1", "ingredient 2", ...],
  "instructions": "Step-by-step instructions",
  "cooking_time": 30,
  "servings": 4,
  "category": "Main Course",
  "difficulty": "easy",
  "story": "Saved from @username on TikTok/Instagram",
  "source_url": "original URL",
  "source_author": "creator name"
}

Rules:
- category: Main Course, Appetizer, Dessert, Soup, Salad, Breakfast, Snack, or Beverage
- difficulty: easy, medium, or hard
- If you can't determine full ingredients/instructions from the metadata, provide your best educated guess based on the recipe title and mark instructions with "(Adapted from video — adjust to taste)"
- Return ONLY JSON"""


@api_router.post("/ai/save-from-link")
async def save_from_link(request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Extract recipe from a TikTok/Instagram/YouTube link using oEmbed + AI."""
    if not openai_client:
        raise HTTPException(status_code=503, detail="AI features are not configured")

    user = await get_current_user(credentials)
    user = await consume_credit(user, "recipe_scan")  # 1 credit

    body = await request.json()
    url = body.get("url", "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="No URL provided")

    # Determine platform and fetch oEmbed metadata
    metadata = {"url": url, "title": "", "description": "", "author": "", "thumbnail": ""}

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            # Try oEmbed endpoints
            oembed_url = None
            if "tiktok.com" in url:
                oembed_url = f"https://www.tiktok.com/oembed?url={url}"
            elif "instagram.com" in url:
                oembed_url = f"https://api.instagram.com/oembed?url={url}"
            elif "youtube.com" in url or "youtu.be" in url:
                oembed_url = f"https://www.youtube.com/oembed?url={url}&format=json"

            if oembed_url:
                resp = await client.get(oembed_url)
                if resp.status_code == 200:
                    data = resp.json()
                    metadata["title"] = data.get("title", "")
                    metadata["author"] = data.get("author_name", "")
                    metadata["thumbnail"] = data.get("thumbnail_url", "")
                    metadata["description"] = data.get("title", "")  # oEmbed often puts description in title

            # Fallback: try to get Open Graph tags via a HEAD-like request
            if not metadata["title"]:
                resp = await client.get(url, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
                text = resp.text[:5000]  # Only scan first 5k chars
                import re
                og_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', text)
                og_desc = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)', text)
                og_image = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', text)
                if og_title:
                    metadata["title"] = og_title.group(1)
                if og_desc:
                    metadata["description"] = og_desc.group(1)
                if og_image:
                    metadata["thumbnail"] = og_image.group(1)

    except Exception as e:
        logger.warning("Failed to fetch social media metadata: %s", e)
        # Continue with whatever we have — AI can work with just the URL

    # Use GPT-4o to structure into a recipe
    try:
        meta_text = f"URL: {url}\nTitle: {metadata['title']}\nAuthor: {metadata['author']}\nDescription: {metadata['description']}"

        response = await openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": SOCIAL_RECIPE_PROMPT},
                {"role": "user", "content": meta_text},
            ],
            max_tokens=2000,
            temperature=0.2,
        )

        result_text = response.choices[0].message.content.strip()
        if result_text.startswith("```"):
            result_text = result_text.split("\n", 1)[1] if "\n" in result_text else result_text[3:]
            if result_text.endswith("```"):
                result_text = result_text[:-3]
            result_text = result_text.strip()

        recipe_data = json.loads(result_text)
        recipe_data.setdefault("cooking_time", 30)
        recipe_data.setdefault("servings", 4)
        recipe_data.setdefault("category", "Main Course")
        recipe_data.setdefault("difficulty", "easy")
        recipe_data["source_url"] = url
        recipe_data["source_author"] = metadata.get("author", "")

        return {
            "success": True,
            "recipe": recipe_data,
            "metadata": metadata,
            "credits_remaining": user.get("credits_balance", 0),
        }

    except json.JSONDecodeError:
        raise HTTPException(status_code=422, detail="Could not extract a recipe from this link. Try a different video.")
    except Exception as e:
        logger.error("Save from link error: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to process link: {str(e)}")


# ===================== LEGACY CLIPS (Milestone 3.3) =====================

@api_router.post("/recipes/{recipe_id}/clips")
async def add_legacy_clip(recipe_id: str, request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Add a short video clip (legacy clip) to a recipe. Max 16MB base64."""
    user = await get_current_user(credentials)

    recipe = await db.recipes.find_one({"_id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    if recipe.get("family_id") != user.get("family_id"):
        raise HTTPException(status_code=403, detail="You can only add clips to family recipes")

    body = await request.json()
    video_data = body.get("video")  # Base64 data URL
    caption = body.get("caption", "")
    duration = body.get("duration", 0)  # seconds

    if not video_data:
        raise HTTPException(status_code=400, detail="No video provided")

    # Check size (rough estimate: base64 is ~33% larger than binary)
    data_part = video_data.split(",", 1)[1] if "," in video_data else video_data
    estimated_size_mb = len(data_part) * 3 / 4 / (1024 * 1024)
    if estimated_size_mb > 16:
        raise HTTPException(status_code=413, detail="Video too large. Please record clips under 30 seconds.")

    clip = {
        "id": str(uuid.uuid4()),
        "video": video_data,
        "caption": caption[:200],
        "duration": min(duration, 60),
        "author_id": user["id"],
        "author_name": user.get("name", "Unknown"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    await db.recipes.update_one(
        {"_id": recipe_id},
        {"$push": {"legacy_clips": clip}}
    )

    return {"success": True, "clip": {k: v for k, v in clip.items() if k != "video"}}


@api_router.get("/recipes/{recipe_id}/clips")
async def get_legacy_clips(recipe_id: str, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get all legacy clips for a recipe (metadata only, no video data)."""
    user = await get_current_user(credentials)

    recipe = await db.recipes.find_one({"_id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")

    clips = recipe.get("legacy_clips", [])
    # Return metadata without the heavy video data
    clips_meta = [{k: v for k, v in c.items() if k != "video"} for c in clips]
    return {"clips": clips_meta}


@api_router.get("/recipes/{recipe_id}/clips/{clip_id}")
async def get_legacy_clip_video(recipe_id: str, clip_id: str, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get a single legacy clip with video data for playback."""
    user = await get_current_user(credentials)

    recipe = await db.recipes.find_one({"_id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")

    clips = recipe.get("legacy_clips", [])
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if not clip:
        raise HTTPException(status_code=404, detail="Clip not found")

    return {"clip": clip}


@api_router.delete("/recipes/{recipe_id}/clips/{clip_id}")
async def delete_legacy_clip(recipe_id: str, clip_id: str, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Delete a legacy clip from a recipe."""
    user = await get_current_user(credentials)

    recipe = await db.recipes.find_one({"_id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")

    # Must be clip author or family keeper
    clips = recipe.get("legacy_clips", [])
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if not clip:
        raise HTTPException(status_code=404, detail="Clip not found")

    if clip["author_id"] != user["id"] and user.get("role") != "keeper":
        raise HTTPException(status_code=403, detail="You can only delete your own clips")

    await db.recipes.update_one(
        {"_id": recipe_id},
        {"$pull": {"legacy_clips": {"id": clip_id}}}
    )

    return {"success": True}


# ===================== HOLIDAY HEADQUARTERS =====================

# Comprehensive food-centric holiday calendar
# Each holiday has: name, date (MM-DD), season, emoji, description, suggested categories
HOLIDAY_CALENDAR = [
    # January
    {"name": "New Year's Day", "month": 1, "day": 1, "season": "winter", "emoji": "🎆", "description": "Ring in the new year with family favorites", "suggested_categories": ["Appetizers", "Desserts", "Drinks"]},
    {"name": "MLK Day", "month": 1, "day": 20, "season": "winter", "emoji": "✊🏿", "description": "Honor the legacy with soul food traditions", "suggested_categories": ["Soul Food", "Main Dishes", "Sides"]},
    # February
    {"name": "Super Bowl Sunday", "month": 2, "day": 9, "season": "winter", "emoji": "🏈", "description": "Game day spreads and finger foods", "suggested_categories": ["Appetizers", "Snacks", "Dips"]},
    {"name": "Valentine's Day", "month": 2, "day": 14, "season": "winter", "emoji": "❤️", "description": "Cook something special for someone you love", "suggested_categories": ["Desserts", "Main Dishes", "Drinks"]},
    {"name": "Black History Month", "month": 2, "day": 1, "season": "winter", "emoji": "✊🏿", "description": "Celebrate heritage recipes all month long", "suggested_categories": ["Soul Food", "Heritage", "Main Dishes"]},
    # March
    {"name": "St. Patrick's Day", "month": 3, "day": 17, "season": "spring", "emoji": "☘️", "description": "Lucky dishes and green-themed recipes", "suggested_categories": ["Main Dishes", "Soups", "Desserts"]},
    # April
    {"name": "Easter", "month": 4, "day": 5, "season": "spring", "emoji": "🐣", "description": "Easter brunch and spring celebration dishes", "suggested_categories": ["Brunch", "Desserts", "Main Dishes"]},
    {"name": "Passover", "month": 4, "day": 12, "season": "spring", "emoji": "🕎", "description": "Traditional Seder dishes and matzo recipes", "suggested_categories": ["Main Dishes", "Sides", "Desserts"]},
    # May
    {"name": "Cinco de Mayo", "month": 5, "day": 5, "season": "spring", "emoji": "🇲🇽", "description": "Mexican-inspired family favorites", "suggested_categories": ["Main Dishes", "Appetizers", "Drinks"]},
    {"name": "Mother's Day", "month": 5, "day": 11, "season": "spring", "emoji": "💐", "description": "Make Mom's favorite dish — or the one she always made for you", "suggested_categories": ["Brunch", "Desserts", "Main Dishes"]},
    {"name": "Memorial Day", "month": 5, "day": 26, "season": "spring", "emoji": "🇺🇸", "description": "Kick off cookout season with the family", "suggested_categories": ["Grilling", "Sides", "Desserts"]},
    # June
    {"name": "Juneteenth", "month": 6, "day": 19, "season": "summer", "emoji": "✊🏿", "description": "Freedom celebration with red foods and heritage dishes", "suggested_categories": ["Soul Food", "Grilling", "Desserts"]},
    {"name": "Father's Day", "month": 6, "day": 15, "season": "summer", "emoji": "👔", "description": "Dad's grill secrets and his favorite dishes", "suggested_categories": ["Grilling", "Main Dishes", "Desserts"]},
    # July
    {"name": "4th of July", "month": 7, "day": 4, "season": "summer", "emoji": "🎇", "description": "Cookouts, fireworks, and family recipes", "suggested_categories": ["Grilling", "Sides", "Desserts"]},
    # August
    {"name": "Back to School", "month": 8, "day": 15, "season": "summer", "emoji": "📚", "description": "Easy weeknight meals for busy families", "suggested_categories": ["Quick Meals", "Lunch", "Snacks"]},
    # September
    {"name": "Labor Day", "month": 9, "day": 1, "season": "fall", "emoji": "🍔", "description": "Last cookout of summer", "suggested_categories": ["Grilling", "Sides", "Desserts"]},
    # October
    {"name": "Halloween", "month": 10, "day": 31, "season": "fall", "emoji": "🎃", "description": "Spooky treats and festive party food", "suggested_categories": ["Desserts", "Snacks", "Appetizers"]},
    # November
    {"name": "Thanksgiving", "month": 11, "day": 27, "season": "fall", "emoji": "🦃", "description": "The biggest food holiday — every family recipe matters", "suggested_categories": ["Main Dishes", "Sides", "Desserts"]},
    # December
    {"name": "Hanukkah", "month": 12, "day": 14, "season": "winter", "emoji": "🕎", "description": "Latkes, brisket, and family traditions", "suggested_categories": ["Main Dishes", "Sides", "Desserts"]},
    {"name": "Christmas", "month": 12, "day": 25, "season": "winter", "emoji": "🎄", "description": "Christmas dinner and holiday baking", "suggested_categories": ["Main Dishes", "Desserts", "Baking"]},
    {"name": "Kwanzaa", "month": 12, "day": 26, "season": "winter", "emoji": "🕯️", "description": "Seven days of heritage cooking and community", "suggested_categories": ["Soul Food", "Heritage", "Main Dishes"]},
    {"name": "New Year's Eve", "month": 12, "day": 31, "season": "winter", "emoji": "🥂", "description": "End the year with your best dishes", "suggested_categories": ["Appetizers", "Main Dishes", "Drinks"]},
]

SEASON_THEMES = {
    "spring": {"color": "#059669", "gradient": ["#D1FAE5", "#A7F3D0"], "label": "Spring Cooking"},
    "summer": {"color": "#D97706", "gradient": ["#FEF3C7", "#FDE68A"], "label": "Summer Grilling"},
    "fall": {"color": "#DC2626", "gradient": ["#FEE2E2", "#FECACA"], "label": "Fall Harvest"},
    "winter": {"color": "#7C3AED", "gradient": ["#EDE9FE", "#DDD6FE"], "label": "Winter Warmth"},
}


def get_current_season() -> str:
    """Return current season based on month."""
    month = datetime.now(timezone.utc).month
    if month in (3, 4, 5):
        return "spring"
    elif month in (6, 7, 8):
        return "summer"
    elif month in (9, 10, 11):
        return "fall"
    else:
        return "winter"


def get_upcoming_holidays(count: int = 5) -> list:
    """Return the next N upcoming holidays from today."""
    now = datetime.now(timezone.utc)
    current_month = now.month
    current_day = now.day

    # Sort holidays by how soon they come after today
    scored = []
    for h in HOLIDAY_CALENDAR:
        m, d = h["month"], h["day"]
        # Days until this holiday (wrapping around year)
        if (m, d) >= (current_month, current_day):
            days_away = (datetime(now.year, m, d) - datetime(now.year, current_month, current_day)).days
        else:
            days_away = (datetime(now.year + 1, m, d) - datetime(now.year, current_month, current_day)).days
        scored.append({**h, "days_away": days_away})

    scored.sort(key=lambda x: x["days_away"])
    return scored[:count]


@api_router.get("/holidays")
async def get_holidays(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get upcoming holidays and current season info for Celebration Headquarters."""
    user = await get_current_user(credentials)

    upcoming = get_upcoming_holidays(6)
    season = get_current_season()
    theme = SEASON_THEMES[season]

    # Get user's holiday-tagged recipes count
    family_id = user.get("family_id")
    holiday_recipe_counts = {}
    if family_id:
        pipeline = [
            {"$match": {"family_id": family_id, "holiday_tags": {"$exists": True, "$ne": []}}},
            {"$unwind": "$holiday_tags"},
            {"$group": {"_id": "$holiday_tags", "count": {"$sum": 1}}},
        ]
        async for doc in db.recipes.aggregate(pipeline):
            holiday_recipe_counts[doc["_id"]] = doc["count"]

    return {
        "upcoming": upcoming,
        "season": season,
        "season_theme": theme,
        "holiday_recipe_counts": holiday_recipe_counts,
        "all_holidays": HOLIDAY_CALENDAR,
    }


@api_router.get("/holidays/{holiday_name}/recipes")
async def get_holiday_recipes(holiday_name: str, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get all recipes tagged with a specific holiday."""
    user = await get_current_user(credentials)
    family_id = user.get("family_id")
    if not family_id:
        raise HTTPException(status_code=400, detail="Join a family first to see holiday recipes")

    recipes = []
    cursor = db.recipes.find({"family_id": family_id, "holiday_tags": holiday_name})
    async for recipe in cursor:
        recipe["id"] = recipe.pop("_id")
        recipes.append(RecipeResponse(**_with_photo_urls(recipe)).model_dump())

    return {"holiday": holiday_name, "recipes": recipes}


@api_router.post("/recipes/{recipe_id}/holiday-tags")
async def update_holiday_tags(recipe_id: str, request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Add or replace holiday tags on a recipe."""
    user = await get_current_user(credentials)
    body = await request.json()
    tags = body.get("tags", [])

    # Validate tags are real holiday names
    valid_names = {h["name"] for h in HOLIDAY_CALENDAR}
    invalid = [t for t in tags if t not in valid_names]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Invalid holiday names: {invalid}")

    recipe = await db.recipes.find_one({"_id": recipe_id})
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")

    # Must be in same family
    if recipe.get("family_id") != user.get("family_id"):
        raise HTTPException(status_code=403, detail="You can only tag recipes in your family")

    await db.recipes.update_one(
        {"_id": recipe_id},
        {"$set": {"holiday_tags": tags}}
    )

    return {"recipe_id": recipe_id, "holiday_tags": tags}


@api_router.get("/holidays/season/{season_name}")
async def get_season_recipes(season_name: str, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get recipes tagged with holidays in a specific season."""
    if season_name not in SEASON_THEMES:
        raise HTTPException(status_code=400, detail=f"Invalid season. Use: {list(SEASON_THEMES.keys())}")

    user = await get_current_user(credentials)
    family_id = user.get("family_id")
    if not family_id:
        raise HTTPException(status_code=400, detail="Join a family first")

    # Get holiday names for this season
    season_holidays = [h["name"] for h in HOLIDAY_CALENDAR if h["season"] == season_name]

    recipes = []
    cursor = db.recipes.find({
        "family_id": family_id,
        "holiday_tags": {"$in": season_holidays}
    })
    async for recipe in cursor:
        recipe["id"] = recipe.pop("_id")
        recipes.append(RecipeResponse(**_with_photo_urls(recipe)).model_dump())

    return {
        "season": season_name,
        "theme": SEASON_THEMES[season_name],
        "holidays": season_holidays,
        "recipes": recipes,
    }


@api_router.get("/")
async def root():
    return {"message": "Honor Touré Family Recipe API"}

@api_router.get("/health")
async def health():
    return {"status": "healthy"}

# ===================== INVITE LANDING PAGE =====================

INVITE_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Join {family_name} on Legacy Table</title>
  <meta property="og:title" content="Join {family_name} on Legacy Table" />
  <meta property="og:description" content="You've been invited to join a family on Legacy Table — the app for preserving recipes, photos, and food traditions across generations." />
  <meta property="og:type" content="website" />
  <meta property="og:url" content="https://api.legacytable.app/invite/{code}" />
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
           background: linear-gradient(135deg, #FFF7ED, #FEF3C7); min-height: 100vh;
           display: flex; align-items: center; justify-content: center; padding: 24px; }}
    .card {{ background: white; border-radius: 20px; padding: 40px 32px; max-width: 400px;
             width: 100%; text-align: center; box-shadow: 0 8px 30px rgba(0,0,0,0.08); }}
    .icon {{ width: 72px; height: 72px; background: #FFF7ED; border-radius: 50%;
             display: flex; align-items: center; justify-content: center; margin: 0 auto 24px;
             font-size: 32px; }}
    h1 {{ font-family: Georgia, 'Times New Roman', serif; font-size: 24px; color: #1a1a1a; margin-bottom: 8px; }}
    .family-name {{ font-size: 18px; color: #92400E; font-weight: 600; margin-bottom: 16px; }}
    p {{ color: #6b7280; font-size: 15px; line-height: 1.5; margin-bottom: 24px; }}
    .code-box {{ background: #F9FAFB; border: 2px dashed #D1D5DB; border-radius: 12px;
                 padding: 16px; margin-bottom: 24px; }}
    .code-label {{ font-size: 11px; color: #9CA3AF; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 4px; }}
    .code {{ font-size: 28px; font-weight: 700; letter-spacing: 3px; color: #1a1a1a; font-family: monospace; }}
    .btn {{ display: block; width: 100%; padding: 14px; border-radius: 12px; font-size: 16px;
            font-weight: 600; text-decoration: none; margin-bottom: 12px; transition: opacity 0.2s; }}
    .btn:hover {{ opacity: 0.9; }}
    .btn-ios {{ background: #000; color: #fff; }}
    .btn-android {{ background: #16A34A; color: #fff; }}
    .or {{ color: #9CA3AF; font-size: 13px; margin-bottom: 12px; }}
    .footer {{ color: #9CA3AF; font-size: 12px; margin-top: 20px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">&#127858;</div>
    <h1>You're Invited!</h1>
    <div class="family-name">{family_name}</div>
    <p>Join this family on Legacy Table to share recipes, photos, and food traditions across generations.</p>
    <div class="code-box">
      <div class="code-label">Invite Code</div>
      <div class="code">{code}</div>
    </div>
    <div class="or">Download the app and enter the code above</div>
    <a href="https://apps.apple.com/app/legacy-table/id6759821009" class="btn btn-ios">Download on App Store</a>
    <a href="https://play.google.com/store/apps/details?id=com.htrecipes.family_recipe_app" class="btn btn-android">Get on Google Play</a>
    <div class="footer">Legacy Table by Ubuntu Market LLC</div>
  </div>
  <script>
    // Try to open the app via deep link
    var code = "{code}";
    var isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent);
    var isAndroid = /Android/.test(navigator.userAgent);
    if (isIOS || isAndroid) {{
      var deepLink = "legacytable://invite/" + code;
      var timeout = setTimeout(function() {{ /* app not installed, stay on page */ }}, 1500);
      window.location.href = deepLink;
      window.addEventListener("blur", function() {{ clearTimeout(timeout); }});
    }}
  </script>
</body>
</html>"""

INVITE_NOT_FOUND_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Legacy Table</title>
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
           background: linear-gradient(135deg, #FFF7ED, #FEF3C7); min-height: 100vh;
           display: flex; align-items: center; justify-content: center; padding: 24px; }}
    .card {{ background: white; border-radius: 20px; padding: 40px 32px; max-width: 400px;
             width: 100%; text-align: center; box-shadow: 0 8px 30px rgba(0,0,0,0.08); }}
    h1 {{ font-family: Georgia, 'Times New Roman', serif; font-size: 24px; color: #1a1a1a; margin-bottom: 16px; }}
    p {{ color: #6b7280; font-size: 15px; line-height: 1.5; margin-bottom: 24px; }}
    .btn {{ display: block; width: 100%; padding: 14px; border-radius: 12px; font-size: 16px;
            font-weight: 600; text-decoration: none; background: #92400E; color: #fff; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Invite Not Found</h1>
    <p>This invite code doesn't match any family. It may have been changed or the family was removed.</p>
    <a href="https://legacytable.app" class="btn">Visit Legacy Table</a>
  </div>
</body>
</html>"""

@app.get("/invite/{code}", response_class=HTMLResponse)
async def invite_landing(code: str):
    """Public landing page for invite links — no auth required."""
    code = code.strip().upper()
    family = await db.families.find_one({"invite_code": code}, {"_id": 0, "name": 1, "invite_code": 1})
    if not family:
        return HTMLResponse(content=INVITE_NOT_FOUND_HTML, status_code=404)

    html = INVITE_HTML_TEMPLATE.replace("{family_name}", family["name"]).replace("{code}", family["invite_code"])
    return HTMLResponse(content=html)


@api_router.get("/invite/{code}/preview")
async def invite_preview(code: str):
    """Public JSON preview for an invite code — no auth required.

    Powers the web InviteLandingPage (legacytable.app/invite/{code}) so a
    recipient sees WHOSE table invited them before install/signup. Exposes
    exactly what the public HTML invite page above already shows (family
    name + code), nothing more.
    """
    code = code.strip().upper()
    family = await db.families.find_one({"invite_code": code}, {"_id": 0, "name": 1, "invite_code": 1})
    if not family:
        raise HTTPException(status_code=404, detail="Invite not found")
    return {"family_name": family["name"], "code": family["invite_code"]}


# Note: deep link well-known files (apple-app-site-association, assetlinks.json) used to be
# served from this API (api.legacytable.app). They were moved to the brand domain (legacytable.app),
# served by the Vercel-hosted frontend at frontend/public/.well-known/. The api.* subdomain now
# only handles API requests, as it should.


TERMS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Terms of Use — Legacy Table</title>
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
           background: #FFFBF5; color: #1a1a1a; padding: 32px 24px; max-width: 720px; margin: 0 auto; line-height: 1.7; }}
    h1 {{ font-family: Georgia, serif; font-size: 28px; margin-bottom: 8px; }}
    h2 {{ font-family: Georgia, serif; font-size: 20px; margin-top: 28px; margin-bottom: 8px; }}
    p, li {{ font-size: 15px; color: #374151; margin-bottom: 12px; }}
    ul {{ padding-left: 20px; }}
    .updated {{ font-size: 13px; color: #9CA3AF; margin-bottom: 24px; }}
  </style>
</head>
<body>
  <h1>Terms of Use</h1>
  <p class="updated">Last updated: April 2026</p>
  <p>Welcome to Legacy Table, a family recipe and memory-keeping app by Ubuntu Market LLC. By using Legacy Table you agree to the following terms.</p>
  <h2>Use of the App</h2>
  <p>Legacy Table lets you store, organize, and share family recipes and memories within private family groups. You may use the app for personal, non-commercial purposes. You are responsible for any content you upload, including recipes, photos, and stories.</p>
  <h2>Accounts</h2>
  <p>You may create an account using email and password, Google Sign-In, or Sign in with Apple. You are responsible for keeping your login credentials secure. We reserve the right to suspend accounts that violate these terms.</p>
  <h2>Subscriptions and Payments</h2>
  <p>Legacy Table offers optional paid subscriptions (Heritage Keeper) that unlock additional AI recipe credits. Subscriptions are billed through Apple's App Store or Google Play and renew automatically unless cancelled at least 24 hours before the end of the current period. Manage or cancel subscriptions in your device's account settings. Prices may vary by region.</p>
  <h2>Intellectual Property</h2>
  <p>You retain ownership of all recipes, photos, and content you upload. By uploading content you grant Legacy Table a limited license to display it within the app to the family members you have shared it with.</p>
  <h2>Termination</h2>
  <p>You may delete your account at any time from Settings. We may terminate accounts that violate these terms or are used for abusive purposes.</p>
  <h2>Limitation of Liability</h2>
  <p>Legacy Table is provided "as is." Ubuntu Market LLC is not liable for data loss, service interruptions, or damages arising from your use of the app.</p>
  <h2>Changes</h2>
  <p>We may update these terms from time to time. Continued use of the app after changes constitutes acceptance.</p>
  <h2>Contact</h2>
  <p>Questions? Reach us at support@ubuntumarket.com.</p>
</body>
</html>"""

PRIVACY_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Privacy Policy — Legacy Table</title>
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
           background: #FFFBF5; color: #1a1a1a; padding: 32px 24px; max-width: 720px; margin: 0 auto; line-height: 1.7; }}
    h1 {{ font-family: Georgia, serif; font-size: 28px; margin-bottom: 8px; }}
    h2 {{ font-family: Georgia, serif; font-size: 20px; margin-top: 28px; margin-bottom: 8px; }}
    p, li {{ font-size: 15px; color: #374151; margin-bottom: 12px; }}
    ul {{ padding-left: 20px; }}
    .updated {{ font-size: 13px; color: #9CA3AF; margin-bottom: 24px; }}
  </style>
</head>
<body>
  <h1>Privacy Policy</h1>
  <p class="updated">Last updated: April 2026</p>
  <p>Ubuntu Market LLC ("we") operates Legacy Table. This policy explains what data we collect and how we use it.</p>
  <h2>Data We Collect</h2>
  <p>We collect the information you provide when creating an account (name, email, profile photo) and content you upload (recipes, photos, stories). If you sign in with Google or Apple, we receive your name and email from the identity provider. We also collect basic usage analytics and device information to improve the app.</p>
  <h2>How We Use Your Data</h2>
  <p>Your data is used to operate the app, display your content to your family group, process subscription payments, and improve the service. We do not sell your personal information to third parties.</p>
  <h2>Data Storage</h2>
  <p>Your data is stored securely in cloud databases. Recipe photos and attachments are stored in encrypted cloud storage.</p>
  <h2>Third-Party Services</h2>
  <p>We use Stripe for payment processing, RevenueCat for subscription management, and Google/Apple for authentication. Each service has its own privacy policy.</p>
  <h2>Data Deletion</h2>
  <p>You can delete your account and all associated data from the Settings screen in the app, or by contacting us at support@ubuntumarket.com.</p>
  <h2>Children</h2>
  <p>Legacy Table is not directed at children under 13. We do not knowingly collect data from children under 13.</p>
  <h2>Changes</h2>
  <p>We may update this policy from time to time. We will notify you of material changes through the app.</p>
  <h2>Contact</h2>
  <p>Questions? Reach us at support@ubuntumarket.com.</p>
</body>
</html>"""


@app.get("/terms", response_class=HTMLResponse)
async def terms_of_use():
    return HTMLResponse(content=TERMS_HTML)


@app.get("/privacy-policy", response_class=HTMLResponse)
async def privacy_policy():
    return HTMLResponse(content=PRIVACY_HTML)


# Include router
app.include_router(api_router)

if __name__ == "__main__":
    import uvicorn
    # Configure uvicorn to handle larger request bodies
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8001,
        limit_concurrency=1000,
        limit_max_requests=1000,
        timeout_keep_alive=30,
    )
