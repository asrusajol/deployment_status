from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Deployment Tracker"
    # Postgres by default now, matching production and avoiding SQLite/Postgres dialect
    # drift in migrations. Run `docker compose up -d db` for a local instance matching
    # these credentials (docker-compose.yml).
    database_url: str = "postgresql+psycopg2://deploy_tracker:changeme@localhost:5432/deploy_tracker"

    # In-house task API (Phase 3): POST {base_url}/login with
    # {username, password, ignorePermissions} returns a bearer token.
    task_api_base_url: str | None = None
    task_api_username: str | None = None
    task_api_password: str | None = None
    # The API's /login accepts an ignorePermissions flag for service-style logins — it comes
    # back with an empty `permissions` list on the user object when set. Kept configurable
    # (not hardcoded true) since bypassing permission scoping is worth confirming with
    # whoever owns the CRM API rather than assuming it's fine long-term.
    task_api_ignore_permissions: bool = True

    # Daily User/Client sync job (Phase 3) — hour of day, 24h clock, local time
    task_api_sync_hour: int = 6

    # /get-orders (deployable-tasks import) is scoped to this team's hall + machine group
    # (confirmed by the user: hall 5 / machine group 13 = "Team Rajib") — configurable
    # rather than hardcoded since this is specific to this DevOps team's CRM setup, not
    # a fixed value of the API itself.
    task_api_deployable_hall_id: int = 5
    task_api_deployable_machine_group_id: int = 13

    # /planvisu/orders/list (the orders import) is scoped by plant, not by team — every
    # team's orders are imported. plantId=1 is what the CRM's own PlanVisu page sends.
    task_api_plant_id: int = 1

    # Time booking on Deployed (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md).
    # Path of the CRM's booking endpoint under task_api_base_url: /time-visu/registered-times.
    # Unset = booking is off.
    task_api_time_booking_path: str | None = None
    # The CRM's StandardValueKeyActivityTypes.id for every booking: 1 is "RGM" (checked
    # 2026-12-23).
    crm_time_booking_activity_type_id: str = "1"
    # Project number (custom_id) for requests without any project: DB dump, test.local, and
    # standard requests whose orders have none. P009 is "CRM - Internal" (the user's decision).
    crm_time_booking_default_project: str = "P009"
    # A deployment left open overnight must not book a day's worth of hours unseen: over this,
    # the booking is held and flagged until someone confirms it.
    crm_time_booking_max_hours: float = 8
    # The container runs in UTC; the booking's date is the team's local day.
    crm_time_booking_timezone: str = "Asia/Dhaka"

    # Bitbucket Cloud REST API — backs the Release Tracker's "current version at
    # main" snapshot (docs/superpowers/specs/2026-08-27-release-tracker-design.md).
    # A Repository or Workspace Access Token (bearer, no username) — confirmed
    # with the user. Real value only ever lives in .env (gitignored), never here.
    bitbucket_api_token: str | None = None
    # Confirmed against the real repo URL: https://bitbucket.org/SCT/shopfloor-suite/src/main/
    bitbucket_workspace: str = "SCT"
    bitbucket_repo_slug: str = "shopfloor-suite"
    bitbucket_release_path: str = "frontend-sap/src/assets/release.json"
    bitbucket_branch: str = "main"

    # Signs the login session cookie (Starlette SessionMiddleware). The default below is
    # fine for local dev only — anyone who reads it could forge a session cookie, so every
    # real deployment must override this in its own .env with a long random value (e.g.
    # `python -c "import secrets; print(secrets.token_hex(32))"`).
    session_secret_key: str = "dev-only-insecure-secret-change-me"

    # Marks the session cookie Secure (browser only ever sends it back over HTTPS) once
    # this deployment is actually behind TLS (see README's "Production deployment" —
    # nginx terminates TLS and reverse-proxies to the app over plain HTTP on localhost,
    # so this only needs to be true/false based on what the *browser* sees, regardless of
    # that internal hop). Defaults False so local dev (`uvicorn --reload` over plain
    # http://localhost) and any deployment not yet behind TLS keep working unchanged.
    session_cookie_https_only: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
