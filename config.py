"""
Configuration classes. Values come from the environment (or a .env file in
the project root). Operational settings - switcher IP, input counts, UDP
port - live in the Settings page / instance/settings.json, not here.

Security-related variables (all optional, all off by default so a fresh
install works on a closed show network; see README "Security"):

    PANEL_PASSWORD    HTTP Basic auth password for the web panel and /api/
    PANEL_USER        username for the above (default "setter")
    API_KEY           key required on the external /api/v1/ endpoints
    ALLOWED_NETWORKS  comma-separated IPs / CIDRs allowed to make HTTP requests

Family sign-in (same accounts and sessions as 321Theater and the other apps;
see README "Sign-in"). On when both are set:

    AUTH_DB_SCHEMA         schema with the shared users / app_sessions tables (normally shared)
    DATABASE_URL           postgresql://user:password@host:5432/dbname
    SESSION_COOKIE_SECURE  1 when served over HTTPS
    SESSION_COOKIE_DOMAIN  only to share sign-in across host names

Setter adds missing keys to .env on start-up. The installed service may not
write .env (systemd sandbox), so they may land in instance/signin.env instead,
which is read here too: a non-empty value in .env (or the environment) wins.
"""
import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from dotenv import dotenv_values, load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    dotenv_values = None


def _load_fallback(path):
    """Keys from instance/signin.env, only where .env / the environment left them empty."""
    if dotenv_values is None or not os.path.isfile(path):
        return
    try:
        values = dotenv_values(path)
    except (OSError, UnicodeDecodeError):
        return
    for key, value in values.items():
        if value and not (os.environ.get(key) or "").strip():
            os.environ[key] = value


_load_fallback(os.path.join(BASE_DIR, "instance", "signin.env"))

INSECURE_SECRET = "dev-insecure-change-me"


def _env(name, default=None):
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


class Config:
    SECRET_KEY = _env("SECRET_KEY", INSECURE_SECRET)
    LOG_LEVEL = _env("LOG_LEVEL", "INFO")
    SETTINGS_FILE = _env("SETTINGS_FILE")                # default: instance/settings.json
    API_KEY = _env("API_KEY")                            # for /api/v1/; unset = open on the LAN
    PANEL_USER = _env("PANEL_USER", "setter")
    PANEL_PASSWORD = _env("PANEL_PASSWORD")              # unset = panel and /api/ open on the LAN
    ALLOWED_NETWORKS = _env("ALLOWED_NETWORKS", "")      # "" = any address
    AUTH_DB_SCHEMA = _env("AUTH_DB_SCHEMA", "")          # family sign-in, with DATABASE_URL
    DATABASE_URL = _env("DATABASE_URL", "")
    SESSION_COOKIE_SECURE = _env("SESSION_COOKIE_SECURE", "")
    SESSION_COOKIE_DOMAIN = _env("SESSION_COOKIE_DOMAIN")
    SETTER_SEED_ENV = True                               # add new keys to .env on start-up
    MAX_CONTENT_LENGTH = 64 * 1024                       # no request body is anywhere near this
    SETTER_AUTOSTART = True
    JSON_SORT_KEYS = False


class DevelopmentConfig(Config):
    DEBUG = True


class ProductionConfig(Config):
    DEBUG = False
    # Nothing in Setter uses the session, but never run production on the
    # well-known default: use a fresh random key for this process instead.
    SECRET_KEY = Config.SECRET_KEY if Config.SECRET_KEY != INSECURE_SECRET else secrets.token_hex(32)
    SECRET_KEY_WAS_DEFAULT = Config.SECRET_KEY == INSECURE_SECRET


def get_config():
    env = os.environ.get("FLASK_ENV", "development").lower()
    return ProductionConfig if env == "production" else DevelopmentConfig
