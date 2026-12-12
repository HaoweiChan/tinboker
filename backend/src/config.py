"""
Configuration management for TinBoker Backend.

This module handles:
- System/application configuration (with defaults)
- Secret tokens (loaded from .env file)
- Environment-based settings

Best Practices:
- Secrets: Stored in .env file (never committed to git)
- System config: Can be set via environment variables or use defaults
- All config is type-safe and validated
"""

from typing import Optional, Union, Tuple, Type
from dotenv import load_dotenv
from pydantic import field_validator, model_validator, Field
from pydantic_settings import BaseSettings, SettingsConfigDict, PydanticBaseSettingsSource
from src.config_loader import GCPSecretManagerSource

load_dotenv()


class Settings(BaseSettings):
    """
    Application settings with type safety and validation.
    
    Secrets are loaded from .env file.
    System config can be overridden via environment variables.
    """
    
    # ==================== Secrets (from .env) ====================
    # These should NEVER have defaults and should be in .env
    finmind_api_key: Optional[str] = None
    # Optional pool of FinMind free-tier keys (comma-separated) → GSM secret FINMIND_API_KEYS.
    # Each key has its own hourly quota, so a pool multiplies our ceiling. Falls back to the
    # single finmind_api_key when unset.
    finmind_api_keys: Optional[str] = None
    # Self-imposed FinMind hourly request cap (see finmind_budget). Default suits the free
    # tier (~600/hr); our Backer account allows ~1600/hr (dashboard-confirmed 2026-07-05),
    # raised in prod via GSM secret FINMIND_HOURLY_CAP (VPS runs ~1500 — sane headroom
    # under 1600). Since the /topics money-flow leg moved to Postgres (TWSE/TPEx daily
    # feeds via tw_daily_ohlc_refresh), the old ~1,740-call recompute storm is gone;
    # FinMind now serves only market caps (1 bulk/day), per-stock chart metadata, and the
    # daily-close warmer — well within any tier. yfinance is emergency-only (warmer
    # fallback in stock_close_refresh), not a primary source.
    finmind_hourly_cap: int = 280
    massive_api_key: Optional[str] = None
    # Optional pool of Massive/Polygon keys (comma-separated) → GSM secret MASSIVE_API_KEYS.
    # Massive (Polygon) rate-limits PER KEY (~5/min), so a pool genuinely multiplies the
    # ceiling. Falls back to the single massive_api_key when unset.
    massive_api_keys: Optional[str] = None
    usd_twd_rate: float = 32.0
    podcast_api_key: Optional[str] = None  # API key for external podcast API (Netcup server)
    openrouter_api_key: Optional[str] = None  # OpenRouter key (comment triage, pipeline trial runs)
    
    # Google OAuth Configuration
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    
    
    # JWT Configuration
    jwt_secret_key: Optional[str] = None
    jwt_algorithm: str = "HS256"
    jwt_expiration_hours: Optional[int] = 24
    # Long-lived refresh token lifetime. The frontend silently exchanges a valid
    # refresh token for a fresh access token (see /api/auth/refresh), so users
    # only need to log in again once the refresh token itself expires.
    jwt_refresh_expiration_days: Optional[int] = 60

    # Admin Authentication (from GSM: ADMIN_EMAILS)
    admin_emails: list[str] = []  # Comma-separated list of admin email addresses

    # Dev bypass token for automated browser testing (e.g. Cursor browser MCP)
    dev_bypass_token: Optional[str] = None

    # Non-expiring service token for the headless translation backfill agent
    # (env var: TINBOKER_WRITE_TOKEN — same name the agent's MCP uses). Grants access
    # to the translation list + bulk-write endpoints ONLY (not full admin). Generate
    # with `openssl rand -hex 32`; store in GSM. Unset = disabled.
    tinboker_write_token: Optional[str] = None

    # Service token for the article authoring MCP / headless agent.
    # Scoped to article CRUD endpoints only.
    tinboker_article_token: Optional[str] = None
    tinboker_article_author_id: Optional[str] = None
    tinboker_article_author_name: Optional[str] = None
    tinboker_article_author_avatar: Optional[str] = None

    # Shared secret guarding internal, machine-only endpoints (whole-market data
    # exports #449 + the screener candidates read). Callers pass it as the
    # ``X-Internal-Key`` header; unset (None) means every internal endpoint 401s.
    # Store in GSM as INTERNAL_API_KEY. Generate with `openssl rand -hex 32`.
    internal_api_key: Optional[str] = None

    # ==================== Social / Threads publishing ====================
    # Meta Threads Graph API credentials. Generate a long-lived access token for
    # the brand's Threads account + its numeric user id; store both in GSM.
    # Unset = posting disabled (the publisher runs in dry-run only).
    threads_access_token: Optional[str] = None
    threads_user_id: Optional[str] = None
    threads_api_base: str = "https://graph.threads.net/v1.0"
    # Service token that lets the agents pipeline (post-ingest) trigger a Threads
    # publish run without an admin JWT. Scoped to the threads publish endpoint only.
    # Generate with `openssl rand -hex 32`; store in GSM. Unset = disabled.
    tinboker_social_token: Optional[str] = None
    # Only auto-post episodes published within this many days (recency guard that
    # caps blast radius even if the idempotency store is reset). 0 = no cap.
    threads_max_age_days: int = 4

    # Meta Facebook Page Graph API credentials. A long-lived Page access token
    # (pages_manage_posts) + the numeric Page id; store both in GSM. Unset =
    # Facebook posting disabled (its publisher runs in dry-run only).
    facebook_page_id: Optional[str] = None
    facebook_page_access_token: Optional[str] = None
    facebook_api_base: str = "https://graph.facebook.com/v21.0"

    # Auto-posting slots, TW time (Asia/Taipei), comma-separated "HH:MM". Empty (the
    # default) means this env never auto-posts — set it on EXACTLY ONE environment,
    # since dev/staging/prod all load the same publishing tokens.
    #
    # Posting used to piggyback on the ingest timer (02/08/14/20:10), so a third of
    # the output landed at 01:00-03:00 TW — the worst-performing window by a wide
    # margin (median 376 views vs 762 at 20:00, Aug 2026). Ingest stays on its own
    # schedule for site freshness; posting now waits for a slot people are awake for.
    social_publish_slots: str = ""
    # How many recent episodes each slot scans (the ledger decides what actually posts).
    social_publish_scan_limit: int = 10
    # How many of them each slot actually posts. Four episodes landing at once used to
    # mean four carousels in a row — the same skeleton back to back is the fatigue
    # readers reported. The rest wait for the next slot (and age out of the window if
    # the day is too busy, which is the intended volume cut).
    social_publish_per_slot: int = 1
    # Empty string disables ranking and restores newest-first; needs OPENROUTER_API_KEY; fails open.
    social_slot_ranker_model: str = "typesafe/jev-1.13"

    # Where the pipeline's prompt YAMLs live. Unset resolves to the sibling pipelines/
    # tier in a repo checkout, which is right for local dev and wrong in the container —
    # the image carries only backend/, so the deployed envs bind-mount the pipelines
    # checkout and point this at it.
    pipeline_prompts_dir: Optional[str] = None

    # How often to pull new Threads comments, in minutes. 0 (the default) = never.
    # Same rule as the slots: set it on EXACTLY ONE environment.
    social_comment_sync_minutes: int = 0
    # How many recent threads to walk for new comments on each sync.
    social_comment_scan_posts: int = 25
    # Model used to triage a comment and draft a reply.
    social_comment_model: str = "google/gemini-3.1-flash-lite"

    # Intraday market-move flash posts (services/market_moves.py). Comma-separated market
    # ids from market_moves.MARKETS (TW,US,JP,KR); empty (the default) = off. Same rule
    # as the slots: set it on EXACTLY ONE environment.
    market_move_markets: str = ""
    # Detection opens this long after the local open and stays open this long; the
    # first tick inside it that sees a big, holding move posts — once per market per day.
    market_move_delay_minutes: int = 30
    market_move_window_minutes: int = 90
    # "Big": at least this many daily standard deviations AND at least this many percent.
    market_move_sigma: float = 1.5
    market_move_min_pct: float = 1.0
    # The giants lane (台積電, 輝達, … — market_moves.MARKETS[*].stocks): a stock needs at least
    # this many percent as well as the sigma multiple, and at most this many stocks post
    # per market per day, most unusual first.
    market_move_stock_min_pct: float = 3.0
    market_move_max_stock_posts: int = 2
    # The theme lane (tag_registry themes as baskets of their TW / US members): a theme
    # moves when the median member does at least this many percent with most members
    # agreeing; at most this many themes post per market per day.
    market_move_theme_min_pct: float = 3.0
    market_move_max_theme_posts: int = 1
    # Extracts the one-line reason from headlines; the hedge wording is decided in code.
    market_move_model: str = "google/gemini-3.1-flash-lite"

    # ==================== 方格子 (vocus) syndication ====================
    # vocus publishes no developer API; we drive the endpoints its own editor uses.
    # VOCUS_ID_TOKEN is a vocus-signed JWT read from localStorage after signing in —
    # it lives only 7 DAYS and has no refresh endpoint, so it must be replaced by hand
    # roughly weekly. Store it in GSM (never a .env — see src/config_loader.py).
    # The user/salon ids are public identifiers, not secrets.
    vocus_id_token: Optional[str] = None
    vocus_user_id: Optional[str] = None
    vocus_salon_id: Optional[str] = None

    # ==================== Syndication policy ====================
    # Per-episode summary syndication is OFF by default since 2026-09-13: four weeks of
    # pushing every summary to vocus made 870 articles at ~7 pageviews each. What goes
    # out instead is the nightly 每日一集 (services/daily_pick.py). Set a comma list
    # ("vocus,substack") to turn per-episode syndication back on for those platforms.
    episode_syndication_platforms: str = ""
    # The endpoint refuses episodes released more than this many days ago unless the
    # caller passes allow_old=true. The pipeline has its own SYNDICATE_MAX_AGE_DAYS, but
    # on 2026-09-04 a backfill reached this endpoint before that gate existed and 817
    # articles from 2021–2025 went out as new; the backend must not trust its callers.
    # 0 turns the gate off.
    syndicate_max_age_days: int = 7
    # 每日一集: at most this many episode summaries a day go to vocus, chosen by show
    # priority (first wins) then by how many ticker observations the episode produced.
    # The order is the measured vocus pageview ranking as of 2026-09-13 (medians 6-9,
    # so it is a tie-break more than a verdict). Only the environment that owns
    # syndication runs the nightly loop; the shared ledger makes a second one a no-op.
    daily_pick_autopublish: bool = False
    daily_pick_limit: int = 1
    daily_pick_shows: str = (
        "Gooaye 股癌,游庭皓的財經皓角,曲博科技教室,兆華與股惑仔,財女珍妮,財報狗,財經一路發,韭菜畢業班,M觀點,財經M平方"
    )

    # ==================== Substack syndication ====================
    # Also undocumented; we drive the endpoints Substack's own editor uses. SUBSTACK_SID
    # is the substack.sid session cookie, which lasts months — unlike the vocus token it
    # needs no live re-read. Publishing is deliberately NOT automated: it emails the
    # subscriber list irreversibly, so the pipeline stops at a draft.
    substack_sid: Optional[str] = None
    substack_subdomain: Optional[str] = None
    substack_user_id: Optional[int] = None

    # Bucket for ad-hoc promo media (admin "promo" composer uploads). Stored private;
    # Meta fetches each file via a short-lived V4 signed URL at publish time.
    promo_media_bucket: str = "graphfolio-articles"

    # ==================== SEO ====================
    # Public site origin — used to build episode permalinks in Threads posts and
    # the dynamic sitemap. No trailing slash.
    site_url: str = "https://tinboker.com"
    # Public origin of THIS API. Syndication platforms fetch the generated cover image
    # from here, so it has to be the externally reachable host, not localhost. Per-env:
    # api / dev-api / staging-api .tinboker.com.
    public_api_url: str = "https://api.tinboker.com"
    # Google Search Console property to read analytics for. Domain properties use
    # the "sc-domain:tinboker.com" form; URL-prefix properties use the full URL.
    # Unset = SEO monitoring disabled.
    gsc_site_url: Optional[str] = None
    # Path to a Google service-account JSON with Search Console read access. Falls
    # back to GOOGLE_APPLICATION_CREDENTIALS / ADC when unset (the same credentials
    # firebase-admin already uses on the VPS, once added as a GSC property user).
    google_application_credentials: Optional[str] = None

    @field_validator("admin_emails", mode="before")
    @classmethod
    def parse_admin_emails(cls, v: Union[str, list, None]) -> list[str]:
        """Parse admin emails from comma-separated string or list"""
        if v is None or v == "":
            return []
        if isinstance(v, str):
            if v.strip().startswith("["):
                import json
                return json.loads(v)
            return [email.strip().lower() for email in v.split(",") if email.strip()]
        return [email.lower() for email in v]

    # Cloudflare Analytics (from GSM: CLOUDFLARE_API_TOKEN, CLOUDFLARE_ZONE_TAG)
    cloudflare_api_token: Optional[str] = None  # Cloudflare API token for analytics
    cloudflare_zone_tag: Optional[str] = None  # Cloudflare zone ID for tinboker.com

    # Google AdSense monetization reporting (from GSM: ADSENSE_OAUTH_JSON).
    # AdSense has no service-account support, so this is an *authorized-user* OAuth
    # JSON (client_id/client_secret/refresh_token) with the adsense.readonly scope —
    # see src/services/adsense_service.py for how to mint it. Unset = falls back to
    # local ADC on a dev box, and to "not connected" in the admin UI everywhere else.
    adsense_oauth_json: Optional[str] = None
    # AdSense publisher id ("pub-..."). Unset = use the first account the credential
    # can see (we only have one).
    adsense_account_id: Optional[str] = None
    
    @field_validator("jwt_expiration_hours", mode="before")
    @classmethod
    def parse_jwt_expiration_hours(cls, v: Union[str, int, None]) -> Optional[int]:
        """Parse JWT expiration hours, handling empty strings"""
        if v is None or v == "":
            return 24  # Default
        if isinstance(v, str):
            if v.strip() == "":
                return 24  # Default
            return int(v)
        return int(v) if v else 24

    @field_validator("jwt_refresh_expiration_days", mode="before")
    @classmethod
    def parse_jwt_refresh_expiration_days(cls, v: Union[str, int, None]) -> Optional[int]:
        """Parse JWT refresh expiration days, handling empty strings"""
        if v is None or v == "":
            return 60  # Default
        if isinstance(v, str):
            if v.strip() == "":
                return 60  # Default
            return int(v)
        return int(v) if v else 60

    @model_validator(mode='after')
    def enforce_production_postgres(self):
        """Enforce PostgreSQL usage in production environment"""
        if self.environment.lower() == "production" and not self.use_postgres:
            # Force enable Postgres in production to prevent data loss
            self.use_postgres = True
        return self
    
    # ==================== System Configuration ====================
    # These have sensible defaults but can be overridden via env vars
    
    # Data source configuration
    use_finmind: bool = True  # Use FinMind API instead of mock data
    
    # Server configuration
    host: str = "0.0.0.0"
    port: int = 5174  # Default port for local development. Render sets PORT env var which is automatically read (case-insensitive)
    
    # CORS configuration
    # Can be set as comma-separated string in env: "http://localhost:5173,https://tinboker.com"
    # Or as JSON array: '["http://localhost:5173","https://tinboker.com"]'
    # Note: Vercel preview URLs (https://*.vercel.app) are automatically allowed via regex pattern
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:5175",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://127.0.0.1:5175",
        "https://tinboker.com",
        "https://www.tinboker.com",
        "https://dev.tinboker.com",
        "https://staging.tinboker.com",
    ]
    
    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Union[str, list]) -> list[str]:
        """Parse CORS origins from string or list"""
        if isinstance(v, str):
            # Try JSON first (pydantic will handle it)
            # If not JSON, treat as comma-separated
            if v.strip().startswith("["):
                # JSON array - let pydantic parse it
                import json
                return json.loads(v)
            else:
                # Comma-separated string
                return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v
    
    # API configuration
    api_title: str = "TinBoker Backend API"
    # Shown on the admin dashboard. Keep in sync with the latest release tag
    # (see `git tag`) and pyproject — we are pre-1.0 (v0.x) until stable.
    api_version: str = "0.4.14"
    
    # Environment
    environment: str = "development"  # development, staging, production

    # Root log level. Nothing configured logging before, so the root logger sat at its
    # WARNING default and every logger.info() in this codebase was invisible: on
    # 2026-09-18 the US OHLC warmer's own "grouped <date> → N rows" lines never appeared
    # and the only way to tell whether it ran was to query Postgres. WARNING stays the
    # default; LOG_LEVEL=INFO on a container turns the warmers' own reporting back on.
    log_level: str = "WARNING"

    # ==================== Membership billing (NewebPay 藍新金流) ====================
    # PR 3a — billing foundation only, no checkout endpoint exists yet (see
    # src/routers/billing.py). Two full credential sets, both GCP Secret Manager
    # backed (never a repo file, sandbox or not — see CLAUDE.md "Do Not"): dev/
    # staging/prod share one Postgres but NOT one NewebPay merchant account, and GSM
    # itself is a flat namespace with no per-env suffix, so "one field + an env
    # label" could silently point prod at sandbox credentials (or vice versa) the
    # moment someone forgets to set the label. Keeping both sets as separate fields
    # and deriving which one applies from `is_production` (below) makes that
    # particular mistake structurally impossible.
    newebpay_merchant_id: str = ""  # GSM: NEWEBPAY_MERCHANT_ID (production)
    newebpay_hash_key: str = ""  # GSM: NEWEBPAY_HASH_KEY (production)
    newebpay_hash_iv: str = ""  # GSM: NEWEBPAY_HASH_IV (production)
    newebpay_sandbox_merchant_id: str = ""  # GSM: NEWEBPAY_SANDBOX_MERCHANT_ID
    newebpay_sandbox_hash_key: str = ""  # GSM: NEWEBPAY_SANDBOX_HASH_KEY
    newebpay_sandbox_hash_iv: str = ""  # GSM: NEWEBPAY_SANDBOX_HASH_IV
    # List price, NT$/month. Discounts come from promo codes (promo_codes table), never
    # from a second hardcoded price — always read from Settings / /api/billing/plans.
    membership_list_price: int = 199
    # A promo code worth the whole list price skips the gateway and grants this long.
    membership_free_months: int = 12
    newebpay_checkout_enabled: bool = False

    @property
    def newebpay_env(self) -> str:
        """Which NewebPay merchant environment applies here — derived from
        `is_production`, never configured separately, so it can't disagree with
        itself (staging counts as sandbox: it has no NewebPay account of its own).
        Every billing row records this so a sandbox mandate can never be mistaken
        for a real one."""
        return "production" if self.is_production else "sandbox"

    @property
    def newebpay_credentials(self) -> Tuple[str, str, str]:
        """(merchant_id, hash_key, hash_iv) for `newebpay_env`."""
        if self.newebpay_env == "production":
            return (self.newebpay_merchant_id, self.newebpay_hash_key, self.newebpay_hash_iv)
        return (self.newebpay_sandbox_merchant_id, self.newebpay_sandbox_hash_key, self.newebpay_sandbox_hash_iv)

    @property
    def newebpay_configured(self) -> bool:
        """True once all three NewebPay credentials for THIS env are set."""
        return all(self.newebpay_credentials)

    # ==================== Release scoping ====================
    # Restrict the public podcast catalog to a launch subset. Each value is a
    # content_sources.language code (e.g. "zh-TW"). Empty list = no language
    # restriction (show every followed show). Only ACTIVE content_sources count, so
    # "en" serves just the English shows switched on in admin (CNBC's Fast Money,
    # 2026-10-16), not the whole dormant English roster.
    # Override via env RELEASE_PODCAST_LANGUAGES="zh-TW" or "" to disable.
    release_podcast_languages: list[str] = ["zh-TW", "en"]
    # Hide episodes whose publish time (released_at_ms) is older than this many
    # days. 0 = no recency cap. Keep 0 until the agents pipeline backfills a
    # reliable released_at_ms (created_time is ingestion time, not publish time);
    # then flip RELEASE_EPISODE_MAX_AGE_DAYS=30 to enable the 1-month window.
    release_episode_max_age_days: int = 0
    # Picks (/picks 走勢, stock-page 觀點, podcaster picks) track forward 7/30/90-day
    # returns, so they read the full ticker_insights history regardless of the
    # episode window above. 0 = no cap. Rows still flag `episode_public` so the UI
    # only links to episodes the window actually serves.
    release_picks_max_age_days: int = 0

    @field_validator("release_podcast_languages", mode="before")
    @classmethod
    def parse_release_podcast_languages(cls, v: Union[str, list, None]) -> list[str]:
        """Parse release language allowlist from comma-separated string or list."""
        if v is None:
            return []
        if isinstance(v, str):
            s = v.strip()
            if s == "":
                return []
            if s.startswith("["):
                import json
                return json.loads(s)
            return [lang.strip() for lang in s.split(",") if lang.strip()]
        return list(v)

    # Database configuration
    database_path: str = "data/tinboker.db"  # SQLite database file path
    use_postgres: bool = False  # Toggle between SQLite and PostgreSQL
    postgres_url: Optional[str] = None  # PostgreSQL connection URL
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "podcast_db"
    postgres_user: str = "podcast_user"
    postgres_password: Optional[str] = None
    # Echo every SQL statement to stdout. Debugging only — set SQL_ECHO=true for a
    # session and turn it back off. Left on permanently in dev it wrote ~1.5 GB/day of
    # container logs (18 GB before the container was recycled), and the containers have
    # no log rotation configured.
    sql_echo: bool = False
    # Serve episode / ticker-insight / trending content reads from the VPS-local
    # Postgres content store (schema `firestore_mirror`, same podcast_db) instead
    # of Firestore — the Firestore egress bill is the reason.
    # ON by default since P4 (contract § 11.5): the pipelines stopped writing
    # Firestore, so the Postgres copy is the only current one and the Firestore
    # read path survives one release purely as a rollback lever.
    # Users and notifications are unaffected: P3 moved them to first-class Postgres
    # tables (`users`, `user_notifications`), so they never consult this flag.
    content_reads_from_postgres: bool = True

    @property
    def postgres_connection_string(self) -> Optional[str]:
        """Get PostgreSQL connection string from DATABASE_URL or individual settings."""
        import os
        from urllib.parse import quote
        # Render provides DATABASE_URL automatically
        if "DATABASE_URL" in os.environ:
            return os.environ["DATABASE_URL"]

        if self.postgres_url:
            return self.postgres_url

        # Build from individual settings; URL-encode the password so special chars
        # like '#' and '@' don't corrupt the connection URL.
        if self.postgres_password:
            pw = quote(self.postgres_password, safe='')
            return f"postgresql://{self.postgres_user}:{pw}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

        return None

    # Redis configuration
    redis_url: Optional[str] = None  # Redis connection URL (Render provides REDIS_URL)
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: Optional[str] = None
    
    @property
    def redis_connection_string(self) -> Optional[str]:
        """Get Redis connection string from REDIS_URL or individual settings."""
        import os
        # Render provides REDIS_URL automatically
        if "REDIS_URL" in os.environ:
            return os.environ["REDIS_URL"]
        
        if self.redis_url:
            return self.redis_url
        
        # Build from individual settings
        if self.redis_password:
            return f"redis://:{self.redis_password}@{self.redis_host}:{self.redis_port}/{self.redis_db}"
        else:
            return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"
    
    # WebSocket configuration
    websocket_update_interval: int = 5  # seconds
    intraday_snapshot_retention_days: int = 30
    
    # Podcast pipeline service (LangGraph + Wiki API) — runs as podcast-api.service
    # on the same VPS, uvicorn bound to 127.0.0.1:8003. The backend proxies a few
    # endpoints to it (episode regenerate, social-copy generation).
    #
    # Go through Caddy, NOT the host's own IP: uvicorn listens on loopback only, so
    # http://152.53.136.182:8003 (the previous default) has no listener and every
    # call from inside the backend container died with ConnectError — silently, since
    # each caller treats a dead pipeline as "no material". That is what kept the
    # post-hoc / ticker-story Threads formats from ever posting (2026-09-17 → 09-22).
    # The podcast-api vhost proxies to localhost:8003 and allows /api/* from
    # private_ranges, which covers the docker bridge. Verified from the prod
    # container: /health 200, POST route reachable (405 on GET).
    #
    # NOTE: this field has a validation_alias, so the GSM secret source (keyed by
    # field name) can't set it — only the NETCUP_IP env var or this default apply.
    # From a workstation Caddy answers /api/* with 403 (not a private range); use
    # `ssh -L 8003:localhost:8003 root@<vps>` and NETCUP_IP=http://localhost:8003.
    netcup_api_url: str = Field(
        default="https://podcast-api.tinboker.com",
        validation_alias="NETCUP_IP"
    )

    # Marp render service (Flask, co-located on the VPS) — renders social-card PNGs
    # on demand (admin button + auto-on-publish) instead of pre-rendering every episode.
    marp_service_url: str = Field(
        default="http://localhost:5004",
        validation_alias="MARP_SERVICE_URL",
    )

    model_config = SettingsConfigDict(
        # Load from .env file
        env_file=".env",
        env_file_encoding="utf-8",
        # Allow case-insensitive env var names
        case_sensitive=False,
        # Allow extra fields (for flexibility)
        extra="ignore"
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        """
        Define priority of settings sources.
        Priority (Highest to Lowest):
        1. Constructor arguments (init_settings)
        2. Environment variables (env_settings)
        3. .env file (dotenv_settings)
        4. GCP Secret Manager (GCPSecretManagerSource) — the home for real secrets

        The GSM source is told up front which fields (2) and (3) already supply,
        so it skips them entirely; when the environment is complete it never
        constructs a Secret Manager client. Note the consequence: an .env entry
        shadows GSM silently, so real secrets must be left out of .env files
        entirely. See the policy note in src/config_loader.py.
        """
        resolved = set(dotenv_settings()) | set(env_settings())
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            GCPSecretManagerSource(settings_cls, resolved=resolved),
        )
    
    @property
    def finmind_api_key_pool(self) -> list[str]:
        """
        Ordered list of FinMind API keys to rotate across.

        Prefers the comma-separated FINMIND_API_KEYS pool; falls back to the single
        FINMIND_API_KEY. De-duplicates while preserving order.
        """
        raw = self.finmind_api_keys or self.finmind_api_key or ""
        seen: set[str] = set()
        pool: list[str] = []
        for k in raw.split(","):
            k = k.strip()
            if k and k not in seen:
                seen.add(k)
                pool.append(k)
        return pool

    @property
    def massive_api_key_pool(self) -> list[str]:
        """
        Ordered list of Massive/Polygon API keys to rotate across.

        Prefers the comma-separated MASSIVE_API_KEYS pool; falls back to the single
        MASSIVE_API_KEY. De-duplicates while preserving order.
        """
        raw = self.massive_api_keys or self.massive_api_key or ""
        seen: set[str] = set()
        pool: list[str] = []
        for k in raw.split(","):
            k = k.strip()
            if k and k not in seen:
                seen.add(k)
                pool.append(k)
        return pool

    @property
    def is_production(self) -> bool:
        """Check if running in production environment"""
        return self.environment.lower() == "production"


# Global settings instance
# This will be initialized when the module is imported
settings = Settings()
