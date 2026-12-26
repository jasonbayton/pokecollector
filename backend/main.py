from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import logging
import os
import time
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Before any request can be logged: Telegram puts its bot token in the URL.
from services.log_redaction import install_telegram_log_redaction  # noqa: E402

install_telegram_log_redaction()

# Rate limiter: uses client IP, default 60 requests/minute
limiter = Limiter(key_func=get_remote_address, default_limits=["60/minute"])


def read_fork_release() -> str:
    """The fork's own release tag, or "" when there is not one to read.

    VERSION belongs to upstream and this fork deliberately does not bump it,
    so it says 1.39.2 no matter which fork release is running. The annotated
    tag is what actually identifies a build.

    That matters beyond display: the version string is what decides whether a
    pre-upgrade backup is taken before startup migrations. While it never
    changed, that backup never fired for any fork release.
    """
    import subprocess

    try:
        described = subprocess.run(
            # Only an exact fork release tag identifies a deployed fork build.
            # Without the match, `git describe` may report a nearby upstream tag
            # (or append a commit distance), which would make the backup key lie.
            ["git", "describe", "--tags", "--exact-match", "--match", "bayton-v*"],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return described.stdout.strip() if described.returncode == 0 else ""


def read_app_version() -> str:
    """Read the release version, preferring the fork's own tag."""
    env_version = os.environ.get("APP_VERSION")
    if env_version:
        return env_version

    fork_release = read_fork_release()
    if fork_release:
        return fork_release

    for candidate in (
        Path(__file__).resolve().parent.parent / "VERSION",
        Path(__file__).resolve().parent / "VERSION",
        Path("/app/VERSION"),
    ):
        try:
            version = candidate.read_text(encoding="utf-8").strip()
            if version:
                return version
        except OSError:
            continue
    return "0.0.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("Starting Pokemon TCG Collection API...")
    from api.auth import env_user_mode
    _forced_mode = env_user_mode(warn_invalid=True)
    if _forced_mode == "single":
        logger.warning(
            "USER_MODE=single: single-user mode is forced and the login screen is disabled "
            "regardless of the stored setting. This is a local recovery hatch - unset it once "
            "you have regained access, and do not leave it set on a public install."
        )
    elif _forced_mode == "multi":
        logger.info("USER_MODE=multi: multi-user mode is forced; the in-app toggle is disabled.")
    current_version = read_app_version()
    from database import DATABASE_URL, SessionLocal, engine, init_db
    from services.auth import bootstrap_admin
    from services.pre_upgrade_backup import maybe_create_pre_upgrade_backup, record_successful_app_version
    maybe_create_pre_upgrade_backup(engine, DATABASE_URL, current_version)
    init_db()
    logger.info("Database initialized")

    db = SessionLocal()
    try:
        bootstrap_admin(db)
        from services.public_profile import migrate_public_profile_handles
        public_handle_migration = migrate_public_profile_handles(db)
        if public_handle_migration["migrated"] or public_handle_migration["disabled"]:
            logger.info(
                "Public trainer-name URL migration updated %s profiles and disabled %s invalid/conflicting profiles",
                public_handle_migration["migrated"],
                public_handle_migration["disabled"],
            )
        from models import Setting
        from services.debug_logging import configure_debug_logging
        debug_setting = db.query(Setting).filter(Setting.key == "debug_mode").first()
        configure_debug_logging(debug_setting is not None and debug_setting.value == "true")
        record_successful_app_version(engine, current_version)
    finally:
        db.close()

    from services.scheduler import start_scheduler
    start_scheduler()

    yield

    # Shutdown
    from services.scheduler import stop_scheduler
    stop_scheduler()
    logger.info("Shutdown complete")


app = FastAPI(
    title="Pokemon TCG Collection API",
    version=read_app_version(),
    description="Complete Pokemon TCG collection management system",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)


@app.middleware("http")
async def prevent_failed_public_response_caching(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/public") and response.status_code >= 400:
        response.headers["Cache-Control"] = "no-store"
    return response


def cors_origin_options(environ=None) -> dict:
    """Allowed origins from ``CORS_ORIGINS``, with credentials only for a list.

    Unset, blank or ``*`` allows every origin. Browsers refuse credentials
    alongside a wildcard, so that mode must not offer them.
    """
    configured = (os.environ if environ is None else environ).get("CORS_ORIGINS") or ""
    origins = [origin.strip() for origin in configured.split(",") if origin.strip()]
    if not origins or "*" in origins:
        return {"allow_origins": ["*"], "allow_credentials": False}
    return {"allow_origins": origins, "allow_credentials": True}


app.add_middleware(
    CORSMiddleware,
    **cors_origin_options(),
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)



@app.middleware("http")
async def debug_request_logging(request: Request, call_next):
    from services.debug_logging import is_debug_logging_enabled

    if not is_debug_logging_enabled():
        return await call_next(request)

    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Request failed: %s %s", request.method, request.url.path)
        raise

    duration_ms = (time.perf_counter() - started) * 1000
    logger.debug(
        "Request: %s %s -> %s %.1fms",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response

# Include routers
from api import auth, cards, collection, sets, wishlist, binders, dashboard, analytics, sync, products, trades, export, backup, settings, images, social, pokedex, public, profile, scan_jobs, community
from api.github import router as github_router
from api.recognize import router as recognize_router

app.include_router(auth.router, prefix="/api/auth", tags=["auth"])

# Strict rate limit on login: 5 attempts per minute per IP
@app.middleware("http")
async def login_rate_limit(request: Request, call_next):
    if request.url.path == "/api/auth/login" and request.method == "POST":
        client_ip = get_remote_address(request)
        # Use in-memory counter
        import time
        now = time.time()
        if not hasattr(app.state, "_login_attempts"):
            app.state._login_attempts = {}
        attempts = app.state._login_attempts
        # Clean old entries
        attempts = {k: v for k, v in attempts.items() if now - v[-1] < 60}
        app.state._login_attempts = attempts
        # Check this IP
        ip_attempts = attempts.get(client_ip, [])
        ip_attempts = [t for t in ip_attempts if now - t < 60]
        if len(ip_attempts) >= 5:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many login attempts. Try again in 1 minute."},
            )
        ip_attempts.append(now)
        attempts[client_ip] = ip_attempts
    return await call_next(request)
app.include_router(cards.router, prefix="/api/cards", tags=["cards"])
app.include_router(recognize_router, prefix="/api/cards", tags=["recognize"])
app.include_router(scan_jobs.router, prefix="/api/cards", tags=["scan-jobs"])
app.include_router(collection.router, prefix="/api/collection", tags=["collection"])
app.include_router(sets.router, prefix="/api/sets", tags=["sets"])
app.include_router(wishlist.router, prefix="/api/wishlist", tags=["wishlist"])
app.include_router(binders.router, prefix="/api/binders", tags=["binders"])
app.include_router(dashboard.router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(analytics.router, prefix="/api/analytics", tags=["analytics"])
app.include_router(sync.router, prefix="/api/sync", tags=["sync"])
app.include_router(products.router, prefix="/api/products", tags=["products"])
app.include_router(trades.router, prefix="/api/trades", tags=["trades"])
app.include_router(export.router, prefix="/api/export", tags=["export"])
app.include_router(backup.router, prefix="/api/backup", tags=["backup"])
app.include_router(settings.router, prefix="/api/settings", tags=["settings"])
app.include_router(images.router, prefix="/api/images", tags=["images"])
app.include_router(social.router, prefix="/api/social", tags=["social"])
app.include_router(pokedex.router, prefix="/api/pokedex", tags=["pokedex"])
app.include_router(public.router, prefix="/api/public", tags=["public"])
app.include_router(profile.router, prefix="/api/profile", tags=["profile"])
app.include_router(github_router, prefix="/api/github", tags=["github"])
app.include_router(community.router, prefix="/api/community", tags=["community"])


@app.get("/api/health")
def health_check():
    return {"status": "ok", "service": "pokemon-tcg-collection"}
