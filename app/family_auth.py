"""
Family sign-in: the same accounts and sessions as 321Theater, Leash, QSYSRadio,
Spot and the other apps.

* Users are READ from <AUTH_DB_SCHEMA>.users (321Theater owns writes);
  passwords are Werkzeug hashes.
* Sessions live in <AUTH_DB_SCHEMA>.app_sessions; the `session` cookie holds
  only a random id, so signing in to any family app on this host signs you in
  here, and signing out here signs you out of all of them.
* Setter never creates or alters anything in the shared schema. If the tables
  are missing or not granted, sign-in answers 503 and the log names the GRANT.
* A session may have been made by a sister app, so Setter keeps its own
  verdict under the session key 'setter', re-read from users every 5 minutes:

    sign in   is_app_user OR is_app_admin OR role 'admin' (no pending password change)
    view      everyone allowed in
    operate   allowed in and not is_readonly  (commands, connect / disconnect)
    admin     is_app_admin OR role 'admin'    (Settings, RAW, syslog test)

On when AUTH_DB_SCHEMA and DATABASE_URL are both set; otherwise Setter works as
before (optional PANEL_PASSWORD Basic auth). Fails closed: when sign-in is
configured but the database or the driver is not there, protected requests get
503, never a free pass.

Updates are `git pull` + restart, and the systemd sandbox lets the service
write only instance/: so seed_env() falls back to instance/signin.env when .env
is read-only, and a missing PostgreSQL driver is installed into
instance/pydeps in the background (sign-in answers 503 until it is there).
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import g, jsonify, redirect, render_template, request, session, url_for
from flask.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict
from werkzeug.security import check_password_hash

log = logging.getLogger("setter.auth")

_SID_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_DUMMY_HASH = "scrypt:32768:8:1$dummy$" + "0" * 64      # same work as a real check
RECHECK_S = 300
LIFETIME = timedelta(hours=12)
LOGIN_LIMIT, LOGIN_WINDOW_S = 15, 60
VERDICT_KEY = "setter"
DRIVER = "psycopg2-binary==2.9.10"
_USER_COLS = ("id, username, password_hash, display_name, role, must_change_password, "
              "is_readonly, is_app_user, is_app_admin")

# Public without a sign-in: monitoring, static files, the key-protected
# external API, and the sign-in pages themselves.
PUBLIC_PREFIXES = ("/static/", "/api/v1/")
PUBLIC_PATHS = ("/healthz", "/login", "/logout")
# Level needed for a request, first match wins; anything else needs 'view'
# for GET/HEAD and 'operate' for any other method.
ADMIN_PATHS = ("/settings", "/api/settings", "/api/syslog/test", "/api/raw")

SIGNIN_UNAVAILABLE = ("Sign-in is not available right now: Setter cannot reach the shared user "
                      "database. An administrator should check the service log.")

psycopg2 = None          # imported by load_driver()
_state = {"enabled": False, "broken": None, "driver": "not needed", "schema": "", "dsn": ""}
_audit = None
_pool = None
_pool_lock = threading.Lock()
_problems = {"at": -1e9, "list": []}
_last_unavailable = {}
_attempts, _attempts_lock = {}, threading.Lock()


class Unavailable(RuntimeError):
    pass


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)    # app_sessions stores naive UTC


def enabled() -> bool:
    return _state["enabled"]


def _event(level, message, **fields):
    if _audit is not None:
        _audit.log(level, message, via="signin", **fields)
    else:
        log.log(level, "%s %s", message, fields)


def _unavailable(reason, detail=""):
    """Throttled: this can hit every request while the database is down."""
    now = time.monotonic()
    if now - _last_unavailable.get(reason, -1e9) > 60:
        _last_unavailable[reason] = now
        _event(logging.ERROR, "Sign-in unavailable", reason=reason, detail=detail or None)


# ── .env keys for updates done with a plain `git pull` + restart ─────────────

ENV_KEYS = (
    ("AUTH_DB_SCHEMA", "shared",
     "# Family sign-in (same accounts as 321Theater and the other apps): schema with users and app_sessions"),
    ("DATABASE_URL", "",
     "# Family sign-in: PostgreSQL URL, e.g. postgresql://user:password@dbhost:5432/family"
     "  (sign-in turns on once this is filled in)"),
    ("SESSION_COOKIE_SECURE", None,
     "# Family sign-in: 1 when Setter is served over HTTPS"),
    ("SESSION_COOKIE_DOMAIN", None,
     "# Family sign-in: cookie domain, only to share sign-in across host names, e.g. .venue.lan"),
)
ENV_HEADER = "# ---- family sign-in (added by Setter on start-up) ----"


def _has_key(text, key):
    return re.search(rf"^[ \t]*#?[ \t]*{key}[ \t]*=", text, re.M) is not None


def _block(text):
    lines, added = [], []
    for key, default, comment in ENV_KEYS:
        if _has_key(text, key):
            continue
        lines += [comment, f"{key}={default}" if default is not None else f"# {key}="]
        added.append(key)
    if lines and ENV_HEADER not in text:
        lines.insert(0, ENV_HEADER)
    return lines, added


def _append(path, text, lines):
    prefix = ("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(prefix + "\n".join(lines) + "\n")


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def seed_env(env_path, fallback_path):
    """Add the sign-in keys .env lacks (append only, never change a line).
    The installed systemd unit makes the checkout read-only to the service, so
    when .env can't be written the keys go to instance/signin.env, which
    config.py also reads (a non-empty value in .env wins). install.sh moves
    them into .env. Returns (path written, keys added)."""
    env_text = _read(env_path)
    lines, added = _block(env_text)
    if not added:
        return None, []
    try:
        _append(env_path, env_text, lines)
        _event(logging.INFO, "Settings added to .env", keys=",".join(added), file=env_path)
        return env_path, added
    except OSError as exc:
        reason = exc.strerror or str(exc)
    fb_text = _read(fallback_path)
    lines, added = _block(env_text + "\n" + fb_text)
    if not added:
        return None, []
    try:
        if not fb_text:
            lines = ["# Read by Setter after .env (a non-empty value in .env wins).",
                     "# The service may not write .env (systemd sandbox): fill these in here,",
                     "# or run `sudo bash install.sh` once, which moves them into .env."] + lines
        _append(fallback_path, fb_text, lines)
    except OSError as exc:
        _event(logging.ERROR, "Could not add sign-in settings", keys=",".join(added),
               error=exc.strerror or str(exc), env_error=reason)
        return None, []
    _event(logging.WARNING, "Settings added to instance/signin.env (.env is read-only to the service)",
           keys=",".join(added), file=fallback_path, env_error=reason)
    return fallback_path, added


# ── PostgreSQL driver ────────────────────────────────────────────────────────

def _import_driver():
    global psycopg2
    importlib.invalidate_caches()
    mod = importlib.import_module("psycopg2")
    importlib.import_module("psycopg2.extras")
    importlib.import_module("psycopg2.pool")
    importlib.import_module("psycopg2.errors")
    psycopg2 = mod


def load_driver(target_dir):
    """Import psycopg2. After a plain `git pull` it is not in the (read-only)
    venv yet: install it into instance/pydeps in a background thread, so the
    service starts at once; sign-in answers 503 until the install is done."""
    if os.path.isdir(target_dir) and target_dir not in sys.path:
        sys.path.append(target_dir)
    try:
        _import_driver()
        _state["driver"] = "ok"
        return
    except ImportError:
        pass
    _state["driver"] = "installing"
    _event(logging.WARNING, "PostgreSQL driver missing: installing it", package=DRIVER, target=target_dir)

    def install():
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir",
               "--disable-pip-version-check", "--target", target_dir, DRIVER]
        error = None
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                                 env={**os.environ, "PIP_NO_INPUT": "1"})
            if res.returncode != 0:
                error = (res.stderr or res.stdout or "").strip().splitlines()[-1:] or ["pip failed"]
                error = error[0][:300]
        except (OSError, subprocess.TimeoutExpired) as exc:
            error = str(exc)[:300]
        if target_dir not in sys.path:
            sys.path.append(target_dir)
        try:
            _import_driver()
            _state["driver"] = "ok"
            _event(logging.INFO, "PostgreSQL driver installed", package=DRIVER)
        except ImportError as exc:
            _state["driver"] = "failed"
            _event(logging.ERROR, "PostgreSQL driver install failed", package=DRIVER,
                   error=error or str(exc),
                   fix="sudo bash install.sh  (or: venv/bin/pip install -r requirements.txt)")

    threading.Thread(target=install, name="setter-driver-install", daemon=True).start()


# ── Database ─────────────────────────────────────────────────────────────────

def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _get_pool():
    global _pool
    if _state["driver"] != "ok":
        raise Unavailable(f"driver {_state['driver']}")
    with _pool_lock:
        if _pool is None:
            try:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    0, 4, _state["dsn"], connect_timeout=5, application_name="setter",
                    options="-c statement_timeout=5000")
            except psycopg2.Error as exc:
                raise Unavailable(str(exc).strip().splitlines()[0] if str(exc).strip() else "connect failed")
        return _pool


class _Conn:
    """A pooled connection for one query block; broken ones are thrown away."""

    def __enter__(self):
        self.pool = _get_pool()
        try:
            self.conn = self.pool.getconn()
        except psycopg2.Error as exc:
            raise Unavailable(str(exc).strip().splitlines()[0] if str(exc).strip() else "connect failed")
        except psycopg2.pool.PoolError:
            raise Unavailable("all database connections busy")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        broken = exc is not None and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
        try:
            if exc is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        except psycopg2.Error:
            broken = True
        self.pool.putconn(self.conn, close=broken or bool(self.conn.closed))
        if exc is not None and isinstance(exc, psycopg2.Error):
            if isinstance(exc, (psycopg2.errors.UndefinedTable, psycopg2.errors.InsufficientPrivilege,
                                psycopg2.errors.InvalidSchemaName)):
                _problems["at"] = -1e9
                _unavailable("shared_tables", "; ".join(shared_problems()) or str(exc).splitlines()[0])
                raise Unavailable("shared tables missing or not granted") from exc
            _unavailable("database", str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
            raise Unavailable("database error") from exc
        return False


def _run(sql, params=(), fetch=False):
    with _Conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql.replace("{s}", _q(_state["schema"])), params)
        return cur.fetchone() if fetch else None


def shared_problems():
    """What sign-in is missing in the shared schema, as readable lines (cached a minute)."""
    if time.monotonic() - _problems["at"] < 60:
        return _problems["list"]
    schema, problems = _state["schema"], []
    needs = {"users": ("SELECT",), "app_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE")}
    try:
        with _Conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT current_user")
            role = cur.fetchone()[0]
            cur.execute("SELECT has_schema_privilege(%s, %s, 'USAGE') FROM pg_namespace WHERE nspname = %s",
                        (role, schema, schema))
            row = cur.fetchone()
            if row is None:
                problems.append(f'schema "{schema}" does not exist (321Theater creates it; check AUTH_DB_SCHEMA)')
            elif not row[0]:
                problems.append(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}";')
            else:
                for table, privs in needs.items():
                    cur.execute("SELECT to_regclass(%s)", (f"{_q(schema)}.{table}",))
                    if cur.fetchone()[0] is None:
                        problems.append(f'"{schema}".{table} does not exist (321Theater creates it)')
                        continue
                    missing = []
                    for p in privs:
                        cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"{_q(schema)}.{table}", p))
                        if not cur.fetchone()[0]:
                            missing.append(p)
                    if missing:
                        problems.append(f'GRANT {", ".join(missing)} ON "{schema}".{table} TO "{role}";')
    except Unavailable:
        return _problems["list"]
    _problems.update(at=time.monotonic(), list=problems)
    return problems


# ── Server-side sessions in <schema>.app_sessions ────────────────────────────

class DBSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, sid=None, new=False, skip=False):
        def _on_update(s):
            s.modified = True
        CallbackDict.__init__(self, initial, _on_update)
        self.sid, self.new, self.modified, self.skip = sid, new, False, skip
        self.unavailable = None


class DBSessionInterface(SessionInterface):
    def open_session(self, app, req):
        if req.path.startswith(PUBLIC_PREFIXES) or req.path == "/healthz":
            return DBSession(skip=True)
        sid = req.cookies.get(app.config.get("SESSION_COOKIE_NAME", "session"))
        if not sid or not _SID_RE.match(sid):
            return DBSession(sid=secrets.token_urlsafe(32), new=True)
        try:
            row = _run("SELECT data, expires_at FROM {s}.app_sessions WHERE sid = %s", (sid,), fetch=True)
            if row and row["expires_at"] < utcnow():
                _run("DELETE FROM {s}.app_sessions WHERE sid = %s", (sid,))
                row = None
        except Unavailable as exc:
            s = DBSession(skip=True)
            s.unavailable = str(exc)
            return s
        if not row:      # never adopt an unknown client-supplied sid (session fixation)
            return DBSession(sid=secrets.token_urlsafe(32), new=True)
        try:
            data = json.loads(row["data"] or "{}")
        except ValueError:
            data = {}
        return DBSession(data if isinstance(data, dict) else {}, sid=sid)

    def save_session(self, app, sess, response):
        if sess is None or getattr(sess, "skip", True):
            return
        name = app.config.get("SESSION_COOKIE_NAME", "session")
        domain, path = self.get_cookie_domain(app), self.get_cookie_path(app)
        try:
            if not sess:
                if sess.modified:          # cleared (sign-out): drop the shared row and the cookie
                    _run("DELETE FROM {s}.app_sessions WHERE sid = %s", (sess.sid,))
                    response.delete_cookie(name, domain=domain, path=path)
                return
            if not sess.modified and not sess.new:
                return
            if sess.new and "user_id" not in sess:
                return                     # nothing worth a row (anonymous visit)
            expires = utcnow() + LIFETIME
            _run("""INSERT INTO {s}.app_sessions (sid, user_id, data, last_seen, expires_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (sid) DO UPDATE SET user_id = EXCLUDED.user_id, data = EXCLUDED.data,
                        last_seen = EXCLUDED.last_seen, expires_at = EXCLUDED.expires_at""",
                 (sess.sid, sess.get("user_id"), json.dumps(dict(sess), default=str), utcnow(), expires))
        except Unavailable:
            if not sess:
                response.delete_cookie(name, domain=domain, path=path)
            return
        response.set_cookie(name, sess.sid, expires=expires.replace(tzinfo=timezone.utc),
                            httponly=True, domain=domain, path=path,
                            secure=self.get_cookie_secure(app), samesite="Lax")


# ── Users and Setter's own verdict ───────────────────────────────────────────

def _get_user(where, value):
    return _run(f"SELECT {_USER_COLS} FROM {{s}}.users WHERE {where} = %s LIMIT 1", (value,), fetch=True)


def _verdict(u):
    allowed = bool(u.get("is_app_user") or u.get("is_app_admin") or u.get("role") == "admin")
    deny = None
    if not allowed:
        deny = "Your account does not have access to Setter. Ask an administrator to enable it."
    elif u.get("must_change_password"):
        deny = "You must change your password in 321Theater before using Setter."
    return {"uid": u["id"], "at": time.time(), "deny": deny,
            "name": u.get("display_name") or u["username"],
            "operate": allowed and not u.get("is_readonly"),
            "admin": bool(u.get("is_app_admin") or u.get("role") == "admin")}


def current_user():
    """The signed-in user with Setter's permissions, or None. Raises Unavailable."""
    if "setter_user" in g:
        return g.setter_user
    user = None
    if "user_id" in session:
        v = session.get(VERDICT_KEY)
        if (not isinstance(v, dict) or v.get("uid") != session["user_id"]
                or time.time() - float(v.get("at", 0)) > RECHECK_S):
            u = _get_user("id", session["user_id"])
            if u is None:               # account deleted: the shared session is void everywhere
                session.clear()
                v = None
            else:
                v = session[VERDICT_KEY] = _verdict(u)
        if v is not None:
            user = {"user_id": session["user_id"], "username": session.get("username"),
                    "name": v["name"], "deny": v["deny"],
                    "can_operate": bool(v["operate"]), "is_admin": bool(v["admin"])}
    g.setter_user = user
    return user


def _rate_limited(ip):
    t = time.monotonic()
    with _attempts_lock:
        if len(_attempts) > 5000:
            _attempts.clear()
        recent = [x for x in _attempts.get(ip, []) if t - x < LOGIN_WINDOW_S] + [t]
        _attempts[ip] = recent
        return len(recent) > LOGIN_LIMIT


def _ip():
    return request.remote_addr or "-"


def attempt_login(username, password):
    """(status, message). On success the session holds the family keys."""
    if _rate_limited(_ip()):
        _event(logging.WARNING, "Sign-in rate-limited", ip=_ip())
        return 429, "Too many sign-in attempts. Wait a minute and try again."
    user = _get_user("username", username)            # Unavailable -> 503 in the view
    ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password) and user is not None
    if not ok:
        _event(logging.WARNING, "Sign-in failed", user=username[:100], ip=_ip())
        return 401, "Invalid username or password."
    v = _verdict(user)
    if v["deny"]:
        _event(logging.WARNING, "Sign-in refused", user=username, ip=_ip(),
               reason="must change password" if user.get("must_change_password") else "no access")
        return 403, v["deny"]
    session.clear()                                   # session fixation: fresh sid, nothing kept
    session.sid, session.new = secrets.token_urlsafe(32), True
    session.update(user_id=user["id"], username=user["username"], display_name=v["name"],
                   user_role=user["role"], role=user["role"],     # the family reads either key
                   is_readonly=bool(user.get("is_readonly")), is_app_user=bool(user.get("is_app_user")),
                   is_app_admin=bool(user.get("is_app_admin")), _role_checked_at=time.time())
    session[VERDICT_KEY] = v
    session.permanent = True
    _event(logging.INFO, "Sign-in", user=user["username"], ip=_ip(), admin=v["admin"],
           readonly=not v["operate"])
    return 200, ""


# ── Request gate (called from security.gate) ─────────────────────────────────

def _is_api():
    return request.path.startswith("/api/")


def _level():
    path = request.path
    if any(path == p or path.startswith(p + "/") for p in ADMIN_PATHS):
        if path in ("/settings", "/api/settings") and request.method in ("GET", "HEAD"):
            return "admin" if path == "/settings" else "view"
        return "admin"
    return "view" if request.method in ("GET", "HEAD", "OPTIONS") else "operate"


def _refuse(status, message, reason=None):
    if reason:
        _event(logging.WARNING, "Access refused", user=session.get("username"), ip=_ip(),
               reason=reason, method=request.method, path=request.path)
    if _is_api():
        return jsonify({"ok": False, "error": message}), status
    return render_template("signin_message.html", message=message, status=status), status


def check():
    """None to let the request through, else the response to send."""
    if request.path.startswith(PUBLIC_PREFIXES) or request.path in PUBLIC_PATHS:
        return None
    if _state["broken"]:
        _unavailable("config", _state["broken"])
        return _refuse(503, SIGNIN_UNAVAILABLE)
    if getattr(session, "unavailable", None):
        return _refuse(503, SIGNIN_UNAVAILABLE)
    try:
        u = current_user()
    except Unavailable:
        return _refuse(503, SIGNIN_UNAVAILABLE)
    if u is None:
        if _is_api():
            return jsonify({"ok": False, "error": "sign in required"}), 401
        return redirect(url_for("signin.login", next=request.full_path.rstrip("?")))
    if u["deny"]:
        return _refuse(403, u["deny"], "no access")
    level = _level()
    if level == "operate" and not u["can_operate"]:
        return _refuse(403, "Your account is read-only.", "read-only")
    if level == "admin" and not u["is_admin"]:
        return _refuse(403, "Administrators only.", "admin only")
    return None


def view_user():
    """For templates: the signed-in user, or None (never raises)."""
    if not enabled():
        return None
    try:
        return g.get("setter_user") or (current_user() if "user_id" in session else None)
    except Unavailable:
        return None


# ── Sign-in pages ────────────────────────────────────────────────────────────

def _same_host(url):
    return bool(url) and url != "null" and urlsplit(url).netloc.lower() == request.host.lower()


def _safe_next(nxt):
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


def register(app):
    from flask import Blueprint
    bp = Blueprint("signin", __name__)

    @bp.route("/login", methods=["GET", "POST"])
    def login():
        if not enabled():
            return redirect(url_for("main.index"))
        nxt = _safe_next(request.values.get("next", ""))
        username, error, status = "", None, 200
        if request.method == "POST":
            origin = request.headers.get("Origin") or request.headers.get("Referer")
            if origin and not _same_host(origin):
                _event(logging.WARNING, "Access refused", ip=_ip(), reason="cross-site sign-in", origin=origin[:200])
                return _refuse(403, "Sign-in from another site is not accepted.")
            username = request.form.get("username", "").strip()[:150]
            password = request.form.get("password", "")
            if _state["broken"] or getattr(session, "unavailable", None):
                status, error = 503, SIGNIN_UNAVAILABLE
            elif not username or not password:
                status, error = 400, "Enter your username and password."
            else:
                try:
                    status, error = attempt_login(username, password)
                except Unavailable:
                    status, error = 503, SIGNIN_UNAVAILABLE
                if status == 200:
                    return redirect(nxt)
        else:
            try:
                u = current_user() if not getattr(session, "unavailable", None) else None
            except Unavailable:
                u = None
            if u and not u["deny"]:
                return redirect(nxt)
        return render_template("login.html", error=error, username=username, next=nxt), status

    @bp.route("/logout", methods=["GET", "POST"])
    def logout():
        origin = request.headers.get("Origin") or (request.headers.get("Referer") if request.method == "POST" else None)
        if origin and not _same_host(origin):
            _event(logging.WARNING, "Access refused", ip=_ip(), reason="cross-site sign-out", origin=origin[:200])
            return _refuse(403, "Sign-out from another site is not accepted.")
        who = session.get("username")
        session.clear()               # deletes the shared row: signs out of the sister apps too
        if who:
            _event(logging.INFO, "Sign-out", user=who, ip=_ip())
        return redirect(url_for("signin.login") if enabled() else url_for("main.index"))

    app.register_blueprint(bp)


# ── Turning it on ────────────────────────────────────────────────────────────

def _check_dsn(dsn):
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres") or not parts.hostname or len(parts.path) < 2:
        raise ValueError("DATABASE_URL must look like postgresql://user:password@host:5432/dbname")


def init_app(app, audit):
    """Wire sign-in onto the app. Returns a list of start-up warnings."""
    global _audit, _pool
    _audit, _pool = audit, None
    cfg = app.config
    project = os.path.dirname(app.root_path)
    if cfg.get("SETTER_SEED_ENV"):
        written, added = seed_env(os.path.join(project, ".env"), os.path.join(app.instance_path, "signin.env"))
        if written:                       # use what was just added without another restart
            try:
                from dotenv import dotenv_values
                values = dotenv_values(written)
            except (ImportError, OSError):
                values = {}
            for key in added:
                if not (cfg.get(key) or os.environ.get(key)) and values.get(key):
                    cfg[key] = values[key]
                elif not cfg.get(key) and os.environ.get(key):
                    cfg[key] = os.environ[key]
    schema = (cfg.get("AUTH_DB_SCHEMA") or "").strip()
    dsn = (cfg.get("DATABASE_URL") or "").strip()
    _state.update(enabled=False, broken=None, schema=schema, dsn=dsn, driver="not needed")
    register(app)

    @app.context_processor
    def _inject_user():
        return {"signin_on": enabled(), "signed_in_user": view_user()}

    if not schema or not dsn:
        if schema and not dsn:
            return ["Family sign-in is OFF: fill in DATABASE_URL in .env (or instance/signin.env) to turn it on"]
        return []
    _state["enabled"] = True
    app.session_interface = DBSessionInterface()
    app.config.update(SESSION_COOKIE_NAME="session", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=LIFETIME,
                      SESSION_COOKIE_SECURE=str(cfg.get("SESSION_COOKIE_SECURE") or "").lower() in ("1", "true", "yes"),
                      SESSION_COOKIE_DOMAIN=cfg.get("SESSION_COOKIE_DOMAIN") or None)
    try:
        if not _SCHEMA_RE.match(schema):
            raise ValueError(f"AUTH_DB_SCHEMA {schema!r} is not a valid schema name")
        _check_dsn(dsn)
    except ValueError as exc:
        _state["broken"] = str(exc)
        _event(logging.ERROR, "Sign-in unavailable", reason="config", detail=str(exc))
        return []
    load_driver(os.path.join(app.instance_path, "pydeps"))
    host = urlsplit(dsn).hostname
    _event(logging.INFO, "Family sign-in is ON", schema=schema, db_host=host, driver=_state["driver"])
    warnings = []
    if cfg.get("PANEL_PASSWORD"):
        warnings.append("PANEL_PASSWORD is ignored: the family sign-in protects the panel")
    return warnings
