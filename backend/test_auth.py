"""Isolated authentication regressions; no external database or Google calls."""
import unittest
from unittest.mock import patch
import sys
from types import ModuleType
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from database import Base, get_db, ORIGINS
from db_models import User
# Authentication does not use catalog inference; avoid loading large model files.
catalog = ModuleType("recommender")
catalog.book_exists = lambda isbn: True
catalog.get_book_info = lambda isbn: {}
surprise = ModuleType("surprise")
surprise.draw_surprise = lambda *args: None
with patch.dict(sys.modules, {"recommender": catalog, "surprise": surprise}):
    import routes as auth_routes
sys.modules["routes"] = auth_routes
router, COOKIE = auth_routes.router, auth_routes.COOKIE


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app, base_url="https://testserver")
        self.headers = {"Origin": ORIGINS[0], "X-NextChapter": "1"}
        self.claims = {"sub": "google-owner", "email": "owner@gmail.com", "email_verified": True, "name": "Owner"}
        self.key = patch("routes.JWT_SECRET", "test-secret-" * 5)
        self.config = patch("routes.GOOGLE_CLIENT_ID", "expected-client")
        self.key.start()
        self.config.start()

    def tearDown(self):
        self.key.stop()
        self.config.stop()
        self.db.close()
        self.engine.dispose()

    def login(self, claims=None):
        with patch("routes.id_token.verify_oauth2_token", return_value=claims or self.claims) as verify:
            response = self.client.post("/api/auth/google", headers=self.headers, json={"credential": "token"})
            verify.assert_called_once()
            self.assertEqual(verify.call_args.args[2], "expected-client")
            return response

    def test_login_session_and_logout(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("password_hash", response.json())
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        self.assertEqual(self.login().json()["id"], response.json()["id"])
        self.client.post("/api/auth/logout", headers=self.headers)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_invalid_and_unverified_credentials(self):
        with patch("routes.id_token.verify_oauth2_token", side_effect=ValueError("bad token")):
            self.assertEqual(self.client.post("/api/auth/google", headers=self.headers, json={"credential": "forged"}).status_code, 401)
        self.assertEqual(self.login({**self.claims, "email_verified": False}).status_code, 403)
        self.assertEqual(self.login({**self.claims, "email": "owner@example.com"}).status_code, 403)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_legacy_account_recovery_and_session_rejection(self):
        user = User(username="Old", email=self.claims["email"], password_hash="legacy-password")
        self.db.add(user)
        self.db.commit()
        now = datetime.now(timezone.utc)
        token = jwt.encode({"sub": str(user.id), "iat": now, "exp": now + timedelta(hours=1), "iss": "nextchapter"}, "test-secret-" * 5, algorithm="HS256")
        self.client.cookies.set(COOKIE, token)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.client.cookies.clear()
        self.assertEqual(self.login().json()["id"], user.id)
        self.assertNotEqual(user.password_hash, "legacy-password")
        self.assertEqual(self.login({**self.claims, "sub": "different-google-account"}).status_code, 409)

    def test_password_bypass_and_csrf_blocked(self):
        for endpoint in ("login", "register"):
            self.assertEqual(self.client.post("/api/auth/" + endpoint, headers=self.headers, json={"email": "owner@gmail.com", "password": "anything"}).status_code, 410)
        self.assertEqual(self.client.post("/api/auth/google", json={"credential": "token"}).status_code, 403)
        with patch("routes.GOOGLE_CLIENT_ID", ""):
            self.assertEqual(self.client.post("/api/auth/google", headers=self.headers, json={"credential": "token"}).status_code, 503)


if __name__ == "__main__":
    unittest.main()
