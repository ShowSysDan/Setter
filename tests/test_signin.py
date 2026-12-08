"""
Family sign-in: shared accounts and sessions (app/family_auth.py).

The database tests need a PostgreSQL with the family's shared tables; point
SETTER_TEST_DATABASE_URL at it (role with SELECT on users and row rights on
app_sessions) and create users alice (admin), bob (user), ro (read-only) and
nope (no access), password '<name>-pw'. Without it they are skipped.
Run with: python -m unittest
"""
import json
import os
import secrets
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app import create_app, family_auth

TEST_DSN = os.environ.get("SETTER_TEST_DATABASE_URL", "")


def make_app(**overrides):
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, "settings.json"), "w") as fh:
        json.dump({"auto_connect": False, "udp_enabled": False}, fh)

    class Cfg:
        TESTING = True
        SECRET_KEY = "test"
        LOG_LEVEL = "WARNING"
        API_KEY = None
        PANEL_USER = "setter"
        PANEL_PASSWORD = None
        ALLOWED_NETWORKS = ""
        MAX_CONTENT_LENGTH = 64 * 1024
        SETTER_AUTOSTART = False
        SETTINGS_FILE = os.path.join(tmp, "settings.json")
        AUTH_DB_SCHEMA = "shared"
        DATABASE_URL = TEST_DSN

    for k, v in overrides.items():
        setattr(Cfg, k, v)
    return create_app(Cfg, autostart=False)


class SeedEnv(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = os.path.join(self.dir, ".env")
        self.fallback = os.path.join(self.dir, "signin.env")

    def test_appends_missing_keys_once(self):
        with open(self.env, "w") as fh:
            fh.write("FLASK_ENV=production\nAPI_KEY=abc")          # no trailing newline
        os.chmod(self.env, 0o640)
        path, added = family_auth.seed_env(self.env, self.fallback)
        self.assertEqual(path, self.env)
        self.assertEqual(added, ["AUTH_DB_SCHEMA", "DATABASE_URL", "SESSION_COOKIE_SECURE", "SESSION_COOKIE_DOMAIN"])
        text = open(self.env).read()
        self.assertIn("API_KEY=abc\n", text)
        self.assertIn("\nAUTH_DB_SCHEMA=shared\n", text)
        self.assertIn("\nDATABASE_URL=\n", text)
        self.assertIn("\n# SESSION_COOKIE_DOMAIN=\n", text)
        self.assertEqual(os.stat(self.env).st_mode & 0o777, 0o640)
        self.assertEqual(family_auth.seed_env(self.env, self.fallback), (None, []))
        self.assertEqual(open(self.env).read(), text)
        self.assertFalse(os.path.exists(self.fallback))

    def test_existing_and_commented_keys_are_kept(self):
        with open(self.env, "w") as fh:
            fh.write("DATABASE_URL=postgresql://x@h/d\n# SESSION_COOKIE_SECURE=1\n# mentions AUTH_DB_SCHEMA=nope in a comment\n")
        path, added = family_auth.seed_env(self.env, self.fallback)
        self.assertEqual(added, ["AUTH_DB_SCHEMA", "SESSION_COOKIE_DOMAIN"])
        self.assertIn("DATABASE_URL=postgresql://x@h/d\n", open(self.env).read())

    def test_read_only_env_falls_back_to_instance_file(self):
        with open(self.env, "w") as fh:
            fh.write("AUTH_DB_SCHEMA=shared\n")
        real_append = family_auth._append

        def append(path, text, lines):
            if path == self.env:
                raise OSError(30, "Read-only file system")
            return real_append(path, text, lines)

        with mock.patch.object(family_auth, "_append", side_effect=append):
            path, added = family_auth.seed_env(self.env, self.fallback)
            self.assertEqual(path, self.fallback)
            self.assertEqual(added, ["DATABASE_URL", "SESSION_COOKIE_SECURE", "SESSION_COOKIE_DOMAIN"])
            self.assertEqual(family_auth.seed_env(self.env, self.fallback), (None, []))
        text = open(self.fallback).read()
        self.assertIn("\nDATABASE_URL=\n", text)
        self.assertNotIn("AUTH_DB_SCHEMA=", text)
        self.assertEqual(open(self.env).read(), "AUTH_DB_SCHEMA=shared\n")

    def test_config_reads_fallback_only_for_empty_keys(self):
        import config
        with open(self.fallback, "w") as fh:
            fh.write("DATABASE_URL=postgresql://from-fallback@h/d\nSETTER_T_KEPT=fallback\n")
        with mock.patch.dict(os.environ, {"DATABASE_URL": "", "SETTER_T_KEPT": "env"}):
            config._load_fallback(self.fallback)
            self.assertEqual(os.environ["DATABASE_URL"], "postgresql://from-fallback@h/d")
            self.assertEqual(os.environ["SETTER_T_KEPT"], "env")


class SignInOffOrBroken(unittest.TestCase):
    def test_off_without_database_url(self):
        app = make_app(DATABASE_URL="")
        self.assertFalse(family_auth.enabled())
        c = app.test_client()
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/login").status_code, 302)

    def test_bad_config_fails_closed(self):
        app = make_app(DATABASE_URL="mysql://x", AUTH_DB_SCHEMA="shared")
        c = app.test_client()
        self.assertEqual(c.get("/api/status").status_code, 503)
        self.assertEqual(c.get("/").status_code, 503)
        self.assertEqual(c.get("/healthz").status_code, 200)

    def test_unreachable_database_fails_closed(self):
        app = make_app(DATABASE_URL="postgresql://u:p@127.0.0.1:1/none")
        c = app.test_client()
        c.set_cookie("session", secrets.token_urlsafe(32))
        self.assertEqual(c.get("/api/status").status_code, 503)
        r = c.post("/login", data={"username": "bob", "password": "bob-pw"})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(c.get("/healthz").status_code, 200)


@unittest.skipUnless(TEST_DSN, "set SETTER_TEST_DATABASE_URL to run the database sign-in tests")
class SignIn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        cls.db = psycopg2.connect(TEST_DSN)
        cls.db.autocommit = True
        cls.sids = []

    @classmethod
    def tearDownClass(cls):
        with cls.db.cursor() as cur:
            cur.execute("DELETE FROM shared.app_sessions WHERE sid = ANY(%s)", (cls.sids,))
        cls.db.close()

    def setUp(self):
        family_auth._attempts.clear()
        self.app = make_app()
        self.assertTrue(family_auth.enabled())
        deadline = time.time() + 120
        while family_auth._state["driver"] == "installing" and time.time() < deadline:
            time.sleep(0.2)
        self.c = self.app.test_client()

    def uid(self, name):
        with self.db.cursor() as cur:
            cur.execute("SELECT id FROM shared.users WHERE username = %s", (name,))
            return cur.fetchone()[0]

    def row(self, sid):
        with self.db.cursor() as cur:
            cur.execute("SELECT data, expires_at FROM shared.app_sessions WHERE sid = %s", (sid,))
            return cur.fetchone()

    def sister_session(self, name, **data):
        sid = secrets.token_urlsafe(32)
        self.sids.append(sid)
        payload = {"user_id": self.uid(name), "username": name, **data}
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO shared.app_sessions (sid, user_id, data, expires_at) VALUES (%s, %s, %s, %s)",
                        (sid, payload["user_id"], json.dumps(payload),
                         datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)))
        self.c.set_cookie("session", sid)
        return sid

    def login(self, name, password=None):
        r = self.c.post("/login", data={"username": name, "password": password or f"{name}-pw", "next": "/"},
                        headers={"Origin": "http://localhost"})
        cookie = self.c.get_cookie("session")
        if cookie:
            self.sids.append(cookie.value)
        return r

    def test_signed_out(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login?next=/", r.headers["Location"])
        self.assertEqual(self.c.get("/api/status").status_code, 401)
        self.assertIsNone(self.c.get_cookie("session"))          # no row, no cookie for a visit
        self.assertEqual(self.c.get("/healthz").status_code, 200)
        self.assertEqual(self.c.get("/api/v1/status").status_code != 401, True)
        page = self.c.get("/login")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Same account as 321Theater", page.data)
        self.assertNotIn(b"<script>", page.data)

    def test_login_and_session_contract(self):
        self.c.set_cookie("session", "planted-" + "x" * 30)
        r = self.login("alice")
        self.assertEqual(r.status_code, 302)
        sid = self.c.get_cookie("session").value
        self.assertNotEqual(sid, "planted-" + "x" * 30)
        set_cookie = r.headers.get("Set-Cookie")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        data, expires = self.row(sid)
        data = json.loads(data)
        for key in ("user_id", "username", "display_name", "user_role", "role", "is_readonly",
                    "is_app_user", "is_app_admin", "_role_checked_at", "setter"):
            self.assertIn(key, data)
        hours = (expires - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() / 3600
        self.assertTrue(11.9 < hours < 12.1, hours)
        page = self.c.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Sign out", page.data)
        self.assertIn(b"/settings", page.data)
        self.assertEqual(self.c.get("/settings").status_code, 200)
        self.assertEqual(self.c.get("/login").status_code, 302)

    def test_bad_password_unknown_user_and_no_access(self):
        a = self.login("bob", "wrong")
        b = self.login("nobody-here", "wrong")
        self.assertEqual((a.status_code, b.status_code), (401, 401))
        self.assertIn(b"Invalid username or password.", a.data)
        self.assertIn(b"Invalid username or password.", b.data)
        r = self.login("nope")
        self.assertEqual(r.status_code, 403)
        self.assertIn(b"does not have access to Setter", r.data)

    def test_cross_site_login_refused(self):
        r = self.c.post("/login", data={"username": "alice", "password": "alice-pw"},
                        headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_rate_limit(self):
        codes = [self.login("bob", "wrong").status_code for _ in range(16)]
        self.assertEqual(codes[-1], 429)

    def test_sister_app_session_is_adopted_but_not_trusted(self):
        sid = self.sister_session("bob", is_app_admin=True, other_app={"keep": 1})
        self.assertEqual(self.c.get("/").status_code, 200)
        self.assertEqual(self.c.get("/settings").status_code, 403)
        r = self.c.put("/api/settings", json={"udp_port": 9999})
        self.assertEqual(r.status_code, 403)
        data = json.loads(self.row(sid)[0])
        self.assertEqual(data["other_app"], {"keep": 1})
        self.assertFalse(data["setter"]["admin"])
        r = self.c.post("/logout", headers={"Origin": "http://localhost"})
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(self.row(sid))
        self.assertEqual(self.c.get("/api/status").status_code, 401)

    def test_operator_and_read_only(self):
        self.sister_session("bob")
        r = self.c.post("/api/command", json={"text": "CUT"})
        self.assertNotIn(r.status_code, (401, 403))
        self.c.delete_cookie("session")
        self.sister_session("ro")
        self.assertEqual(self.c.get("/").status_code, 200)
        self.assertEqual(self.c.get("/api/status").status_code, 200)
        r = self.c.post("/api/command", json={"text": "CUT"})
        self.assertEqual(r.status_code, 403)
        self.assertIn("read-only", r.get_json()["error"])

    def test_admin_can_change_settings_and_raw(self):
        self.sister_session("alice")
        r = self.c.put("/api/settings", json={"auto_connect": False})
        self.assertEqual(r.status_code, 200, r.data)

    def test_no_access_user_keeps_shared_session(self):
        sid = self.sister_session("nope", is_app_user=True)
        r = self.c.get("/")
        self.assertEqual(r.status_code, 403)
        self.assertIn(b"Sign out", r.data)
        self.assertEqual(self.c.get("/api/status").status_code, 403)
        self.assertIsNotNone(self.row(sid))

    def test_expired_and_unknown_sessions(self):
        sid = self.sister_session("bob")
        with self.db.cursor() as cur:
            cur.execute("UPDATE shared.app_sessions SET expires_at = expires_at - interval '2 hours' WHERE sid = %s", (sid,))
        self.assertEqual(self.c.get("/api/status").status_code, 401)
        self.assertIsNone(self.row(sid))
        self.c.set_cookie("session", secrets.token_urlsafe(32))
        self.assertEqual(self.c.get("/api/status").status_code, 401)

    def test_signin_events_reach_the_audit_log(self):
        audit = self.app.extensions["setter"].audit
        self.login("bob", "wrong")
        self.login("bob")
        self.c.post("/logout", headers={"Origin": "http://localhost"})
        messages = [(e["message"], e["fields"]) for e in audit.since(0)]
        names = [m for m, _ in messages]
        for expected in ("Family sign-in is ON", "Sign-in failed", "Sign-in", "Sign-out"):
            self.assertIn(expected, names)
        self.assertNotIn("bob-pw", json.dumps(messages))
        self.assertNotIn("wrong", json.dumps(messages))


if __name__ == "__main__":
    unittest.main()
