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
from db_models import AuthThrottle, EmailVerification, User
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

    def test_unverified_password_and_csrf_blocked(self):
        self.db.add(User(username="Legacy", email="legacy@example.com", password_hash=auth_routes.hasher.hash("legacy-password")))
        self.db.commit()
        response = self.client.post("/api/auth/login", headers=self.headers, json={"email": "legacy@example.com", "password": "legacy-password"})
        self.assertEqual(response.status_code, 401)
        for endpoint, body in (("google", {"credential": "token"}), ("register", self.registration()),
                               ("verify-email", {"challenge_id": "x" * 43, "code": "000042"})):
            self.assertEqual(self.client.post("/api/auth/" + endpoint, json=body).status_code, 403)
        with patch("routes.GOOGLE_CLIENT_ID", ""):
            self.assertEqual(self.client.post("/api/auth/google", headers=self.headers, json={"credential": "token"}).status_code, 503)

    def registration(self):
        return {"username": "Email Reader", "email": "reader@example.com", "password": "a-long-password-123"}

    def post(self, endpoint, body):
        return self.client.post("/api/auth/" + endpoint, headers=self.headers, json=body)

    def begin_registration(self):
        with patch("routes.send_verification_code") as send, patch("routes.secrets.randbelow", return_value=42):
            response = self.post("register", self.registration())
            self.assertEqual(response.status_code, 202, response.text)
            send.assert_called_once_with("reader@example.com", "000042")
        self.assertNotIn("000042", response.text)
        return response.json()["challenge_id"]

    def test_email_registration_password_login_and_replay(self):
        challenge_id = self.begin_registration()
        self.assertEqual(self.db.query(User).count(), 0)
        pending = self.db.get(EmailVerification, challenge_id)
        self.assertNotEqual(pending.code_hash, "000042")
        self.assertTrue(pending.password_hash.startswith("$argon2id$"))
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.post("login", self.registration()).status_code, 401)
        body = {"challenge_id": challenge_id, "code": "000042"}
        self.assertEqual(self.post("verify-email", {**body, "code": "123456"}).status_code, 400)
        verified = self.post("verify-email", body)
        self.assertEqual(verified.status_code, 201, verified.text)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        self.assertEqual(self.post("verify-email", body).status_code, 400)
        self.assertEqual(self.db.query(EmailVerification).count(), 0)
        self.post("logout", {})
        self.assertEqual(self.post("login", {**self.registration(), "password": "incorrect"}).status_code, 401)
        self.assertEqual(self.post("login", self.registration()).status_code, 200)

    def test_expiry_attempt_limit_and_resend(self):
        challenge_id = self.begin_registration()
        body = {"challenge_id": challenge_id, "code": "123456"}
        for _ in range(5):
            self.assertEqual(self.post("verify-email", body).status_code, 400)
        self.assertEqual(self.post("verify-email", {**body, "code": "000042"}).status_code, 429)
        self.assertEqual(self.post("resend", {"challenge_id": challenge_id}).status_code, 429)
        future = auth_routes.utcnow() + timedelta(seconds=65)
        with patch("routes.utcnow", return_value=future), patch("routes.send_verification_code") as send, patch("routes.secrets.randbelow", return_value=123):
            self.assertEqual(self.post("resend", {"challenge_id": challenge_id}).status_code, 202)
            send.assert_called_once_with("reader@example.com", "000123")
            self.assertEqual(self.post("verify-email", {**body, "code": "000042"}).status_code, 400)
        with patch("routes.utcnow", return_value=future + timedelta(minutes=11)):
            self.assertEqual(self.post("verify-email", {**body, "code": "000123"}).status_code, 400)
        self.assertEqual(self.db.query(User).count(), 0)

    def test_delivery_failure_does_not_create_account(self):
        from fastapi import HTTPException
        with patch("routes.send_verification_code", side_effect=HTTPException(503, "Email unavailable")):
            self.assertEqual(self.post("register", self.registration()).status_code, 503)
        self.assertEqual(self.db.query(User).count(), 0)
        self.assertEqual(self.db.query(EmailVerification).count(), 0)
        # Failed sends still consume the budget to prevent provider abuse.
        self.assertEqual(self.post("register", self.registration()).status_code, 429)

    def test_google_link_preserves_verified_password(self):
        challenge_id = self.begin_registration()
        verified = self.post("verify-email", {"challenge_id": challenge_id, "code": "000042"})
        claims = {**self.claims, "email": "reader@example.com", "hd": "example.com"}
        linked = self.login(claims)
        self.assertEqual(linked.status_code, 200)
        self.assertEqual(linked.json()["id"], verified.json()["id"])
        self.post("logout", {})
        self.assertEqual(self.post("login", self.registration()).status_code, 200)

    def test_legacy_email_recovery_replaces_unverified_password(self):
        self.db.add(User(username="Legacy", email="reader@example.com", password_hash=auth_routes.hasher.hash("attacker-password")))
        self.db.commit()
        old_id = self.db.query(User).one().id
        challenge_id = self.begin_registration()
        response = self.post("verify-email", {"challenge_id": challenge_id, "code": "000042"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["id"], old_id)
        self.post("logout", {})
        self.assertEqual(self.post("login", {**self.registration(), "password": "attacker-password"}).status_code, 401)
        self.assertEqual(self.post("login", self.registration()).status_code, 200)

    def test_code_consumed_after_success_and_resend_limits(self):
        challenge_id = self.begin_registration()
        self.assertEqual(self.post("verify-email", {"challenge_id": "z" * 43, "code": "000042"}).status_code, 400)
        base = auth_routes.utcnow()
        for i in range(1, 5):
            with patch("routes.utcnow", return_value=base + timedelta(seconds=65 * i)), patch("routes.send_verification_code"):
                self.assertEqual(self.post("resend", {"challenge_id": challenge_id}).status_code, 202)
        with patch("routes.utcnow", return_value=base + timedelta(seconds=65 * 5)), patch("routes.send_verification_code") as send:
            self.assertEqual(self.post("resend", {"challenge_id": challenge_id}).status_code, 429)
            send.assert_not_called()

    def test_email_sender_configuration_and_provider_failure(self):
        import os
        import httpx
        from email_delivery import send_verification_code
        from fastapi import HTTPException
        with patch.dict(os.environ, {"RESEND_API_KEY": "", "EMAIL_FROM": ""}):
            with self.assertRaises(HTTPException) as caught:
                send_verification_code("reader@example.com", "000042")
            self.assertEqual(caught.exception.status_code, 503)
        with patch.dict(os.environ, {"RESEND_API_KEY": "test-key", "EMAIL_FROM": "NextChapter <test@example.com>"}), patch("email_delivery.httpx.post") as post:
            send_verification_code("reader@example.com", "000042")
            self.assertEqual(post.call_args.kwargs["json"]["to"], ["reader@example.com"])
            self.assertIn("000042", post.call_args.kwargs["json"]["text"])
            post.side_effect = httpx.ConnectError("Provider connection failed")
            with self.assertRaises(HTTPException) as caught:
                send_verification_code("reader@example.com", "000042")
            self.assertEqual(caught.exception.status_code, 503)

    def test_registration_validation_and_code_format(self):
        self.assertEqual(self.post("register", {**self.registration(), "password": "short"}).status_code, 422)
        self.assertEqual(self.post("register", {**self.registration(), "email": "invalid"}).status_code, 422)
        self.assertEqual(self.post("verify-email", {"challenge_id": "x" * 43, "code": "12345"}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
