from datetime import datetime, timedelta, timezone
from typing import Annotated

import secrets
import hashlib
import hmac

import jwt
from google.oauth2 import id_token
from google.auth.transport.requests import Request as GoogleRequest
from google.auth.exceptions import GoogleAuthError
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select, delete
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from database import COOKIE_SECURE, JWT_SECRET, GOOGLE_CLIENT_ID, ORIGINS, get_db
from db_models import AuthThrottle, EmailVerification, ReadingEntry, User
from email_delivery import send_verification_code
from recommender import book_exists, get_book_info
from schemas import (Account, GoogleLogin, Login, Register, VerificationRequest, VerifyEmail,
                     ReadingItem, SaveBook, ReadingUpdate)
from surprise import draw_surprise

router = APIRouter(prefix="/api")
Db = Annotated[Session, Depends(get_db)]
hasher = PasswordHasher()
dummy_hash = hasher.hash(secrets.token_urlsafe(32))
COOKIE = "__Host-nextchapter" if COOKIE_SECURE else "nextchapter_session"
SURPRISE_COOKIE = "nextchapter_last_surprise"


def require_origin(request: Request):
    if request.headers.get("origin") not in ORIGINS or request.headers.get("x-nextchapter") != "1":
        raise HTTPException(403, "Request origin is not allowed.")


def signing_key():
    if len(JWT_SECRET.encode()) < 32:
        raise HTTPException(503, "Authentication is not configured. Set JWT_SECRET on the server.")
    return JWT_SECRET


def start_session(response, user, key):
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {"sub": str(user.id), "iat": now, "exp": now + timedelta(hours=2), "iss": "nextchapter", "google_sub": user.google_sub, "verified_session": 1},
        key, algorithm="HS256",
    )
    response.set_cookie(COOKIE, token, httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/")


def current_user(request: Request, db: Db):
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    key = signing_key()
    try:
        claims = jwt.decode(token, key, algorithms=["HS256"], issuer="nextchapter",
                            options={"require": ["sub", "iat", "exp", "iss"]})
        user_id = int(claims["sub"])
    except (jwt.InvalidTokenError, ValueError):
        raise HTTPException(401, "Your session has expired or is invalid. Sign in again.")
    user = db.get(User, user_id)
    if user is None or not user.email_verified:
        raise HTTPException(401, "Verify your email and sign in to continue.")
    if claims.get("verified_session") != 1 and not (
        user.google_sub and claims.get("google_sub") == user.google_sub
    ):
        raise HTTPException(401, "Sign in again to continue.")
    return user


CurrentUser = Annotated[User, Depends(current_user)]
csrf = [Depends(require_origin)]


def commit(db, conflict):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        mysql_duplicate = exc.orig.args and exc.orig.args[0] == 1062
        if mysql_duplicate or getattr(exc.orig, "sqlstate", None) == "23505":
            raise HTTPException(409, conflict) from exc
        raise


def utcnow():
    # Store UTC without offsets consistently across MySQL/PostgreSQL/SQLite.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def secret_digest(value):
    return hmac.new(signing_key().encode(), value.encode(), hashlib.sha256).hexdigest()


def throttle(db, scopes):
    now = utcnow()
    rows = []
    for scope, limit, seconds in sorted(scopes):
        bucket = int(now.replace(tzinfo=timezone.utc).timestamp()) // seconds
        key = secret_digest(f"rate:{scope}:{seconds}:{bucket}")
        row = db.scalar(select(AuthThrottle).where(AuthThrottle.key == key).with_for_update())
        if row is None:
            try:
                with db.begin_nested():
                    row = AuthThrottle(key=key, count=0, expires_at=now + timedelta(seconds=seconds))
                    db.add(row)
                    db.flush()
            except IntegrityError:
                row = db.scalar(select(AuthThrottle).where(AuthThrottle.key == key).with_for_update())
        if row.count >= limit:
            db.rollback()
            raise HTTPException(429, "Too many attempts. Please wait before trying again.")
        rows.append(row)
    for row in rows:
        row.count += 1
    db.execute(delete(AuthThrottle).where(AuthThrottle.expires_at < now))
    db.commit()


def email_budget(db, email, request):
    ip = request.client.host if request.client else "unknown"
    throttle(db, [(f"send-email:{email}", 1, 60), (f"send-email:{email}", 5, 3600),
                  (f"send-ip:{ip}", 30, 3600)])


def new_code(challenge):
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge.code_hash = secret_digest(f"otp:{challenge.id}:{code}")
    challenge.sent_at = utcnow()
    challenge.expires_at = challenge.sent_at + timedelta(minutes=10)
    challenge.attempts = 0
    return code


@router.post("/auth/register", status_code=202, dependencies=csrf)
def register(body: Register, request: Request, db: Db):
    signing_key()
    email = body.email.lower()
    email_budget(db, email, request)
    user = db.scalar(select(User).where(User.email == email))
    if user and user.email_verified:
        raise HTTPException(409, "An account with this email already exists. Please sign in.")
    # Pending registrations have no account and cannot access a reading list.
    challenge = EmailVerification(id=secrets.token_urlsafe(32), email=email,
                                  username=body.username, password_hash=hasher.hash(body.password))
    code = new_code(challenge)
    try:
        db.add(challenge)
        db.execute(delete(EmailVerification).where(EmailVerification.expires_at < utcnow() - timedelta(days=1)))
        db.flush()
        send_verification_code(email, code)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"challenge_id": challenge.id, "expires_in": 600, "resend_after": 60}


@router.post("/auth/resend", status_code=202, dependencies=csrf)
def resend(body: VerificationRequest, request: Request, db: Db):
    challenge = db.get(EmailVerification, body.challenge_id)
    if challenge is None:
        raise HTTPException(400, "Start registration again to request a code.")
    email = challenge.email
    email_budget(db, email, request)
    challenge = db.scalar(select(EmailVerification).where(
        EmailVerification.id == body.challenge_id).with_for_update().execution_options(populate_existing=True))
    if challenge is None or challenge.sent_at < utcnow() - timedelta(days=1):
        raise HTTPException(400, "Start registration again to request a code.")
    if challenge.sent_at > utcnow() - timedelta(seconds=60):
        raise HTTPException(429, "Wait 60 seconds before requesting another code.")
    code = new_code(challenge)
    try:
        send_verification_code(challenge.email, code)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"expires_in": 600, "resend_after": 60}


@router.post("/auth/verify-email", response_model=Account, status_code=201, dependencies=csrf)
def verify_email(body: VerifyEmail, request: Request, response: Response, db: Db):
    key = signing_key()
    ip = request.client.host if request.client else "unknown"
    throttle(db, [(f"verify-ip:{ip}", 60, 3600)])
    challenge = db.scalar(select(EmailVerification).where(
        EmailVerification.id == body.challenge_id).with_for_update().execution_options(populate_existing=True))
    if challenge is None or challenge.expires_at <= utcnow():
        raise HTTPException(400, "Code expired or already used. Request a new code.")
    if challenge.attempts >= 5:
        raise HTTPException(429, "Too many incorrect codes. Request a new code.")
    if not secrets.compare_digest(challenge.code_hash, secret_digest(f"otp:{challenge.id}:{body.code}")):
        challenge.attempts += 1
        db.commit()
        raise HTTPException(400, "Incorrect verification code. Please try again.")
    user = db.scalar(select(User).where(User.email == challenge.email).with_for_update())
    if user and user.email_verified:
        raise HTTPException(409, "This account already exists. Please sign in.")
    if user is None:
        user = User(email=challenge.email)
        db.add(user)
    user.username = challenge.username
    user.password_hash = challenge.password_hash
    user.email_verified = True
    user.password_enabled = True
    db.execute(delete(EmailVerification).where(EmailVerification.email == challenge.email))
    commit(db, "This account already exists. Please sign in.")
    start_session(response, user, key)
    return user


@router.post("/auth/login", response_model=Account, dependencies=csrf)
def password_login(body: Login, request: Request, response: Response, db: Db):
    key = signing_key()
    email = body.email.lower()
    ip = request.client.host if request.client else "unknown"
    throttle(db, [(f"login-email:{email}", 15, 900), (f"login-ip:{ip}", 100, 900)])
    user = db.scalar(select(User).where(User.email == email))
    eligible = user is not None and user.email_verified and user.password_enabled
    try:
        hasher.verify(user.password_hash if eligible else dummy_hash, body.password)
    except (VerificationError, InvalidHashError):
        raise HTTPException(401, "Email or password is incorrect. For Google accounts, continue with Google.")
    if not eligible:
        raise HTTPException(401, "Email or password is incorrect.")
    if hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hasher.hash(body.password)
        db.commit()
    start_session(response, user, key)
    return user


@router.post("/auth/google", response_model=Account, dependencies=csrf)
def google_login(body: GoogleLogin, response: Response, db: Db):
    key = signing_key()
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(503, "Google sign-in is not configured on the server.")
    try:
        claims = id_token.verify_oauth2_token(body.credential, GoogleRequest(), GOOGLE_CLIENT_ID)
    except ValueError as exc:
        raise HTTPException(401, "Google verification failed. Please sign in again.") from exc
    except GoogleAuthError as exc:
        raise HTTPException(503, "Google verification is temporarily unavailable. Try again.") from exc
    email = claims.get("email", "").lower()
    subject = claims.get("sub")
    # Google is authoritative only for Gmail and verified Workspace addresses.
    if (claims.get("email_verified") is not True or not subject or not email
            or not (email.endswith("@gmail.com") or claims.get("hd"))):
        raise HTTPException(403, "Use a verified Gmail or Google Workspace account.")
    user = db.scalar(select(User).where(User.google_sub == subject))
    if user is None:
        user = db.scalar(select(User).where(User.email == email).with_for_update())
        if user is not None and user.google_sub not in (None, subject):
            raise HTTPException(409, "This email is linked to another Google account.")
        if user is None:
            user = User(email=email, username=(claims.get("name") or email.split("@")[0])[:40],
                        password_hash="")
            db.add(user)
        user.google_sub = subject
        # Keep passwords only when they were set through email verification.
        if not user.password_enabled:
            user.password_hash = hasher.hash(secrets.token_urlsafe(48))
        user.email_verified = True
        commit(db, "Account changed during sign-in. Please try again.")
    start_session(response, user, key)
    return user


@router.post("/auth/logout", status_code=204, dependencies=csrf)
def logout(response: Response):
    response.delete_cookie(COOKIE, httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/")


@router.get("/auth/me", response_model=Account)
def me(user: CurrentUser):
    return user


@router.get("/books/surprise")
def surprise_book(
    request: Request, response: Response, db: Db,
    exclude_isbn: str | None = Query(default=None, max_length=64),
):
    saved = []
    if request.cookies.get(COOKIE):
        try:
            user = current_user(request, db)
            saved = db.scalars(select(ReadingEntry.isbn).where(ReadingEntry.user_id == user.id)).all()
        except HTTPException as exc:
            if exc.status_code not in (401, 503):
                raise
        except (OperationalError, ProgrammingError):
            # The public draw can still work while the database is unavailable.
            pass

    previous = filter(None, (exclude_isbn, request.cookies.get(SURPRISE_COOKIE)))
    try:
        result = draw_surprise(previous, saved)
    except FileNotFoundError as exc:
        raise HTTPException(503, "Surprise picks are temporarily unavailable.") from exc
    if result is None:
        raise HTTPException(503, "No new surprise picks are available right now.")

    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(SURPRISE_COOKIE, result["book"]["isbn"], httponly=True,
                        secure=COOKIE_SECURE, samesite="lax", path="/api/books/surprise")
    return result


def reading_item(row):
    return ReadingItem(
        id=row.id, isbn=row.isbn, reading_status=row.reading_status, note=row.note,
        created_at=row.created_at, updated_at=row.updated_at, book=get_book_info(row.isbn),
    )


def owned_entry(entry_id, user, db):
    row = db.scalar(select(ReadingEntry).where(
        ReadingEntry.id == entry_id, ReadingEntry.user_id == user.id
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Saved book not found.")
    return row


@router.get("/reading-list", response_model=list[ReadingItem])
def reading_list(user: CurrentUser, db: Db):
    rows = db.scalars(select(ReadingEntry).where(ReadingEntry.user_id == user.id)
                      .order_by(ReadingEntry.created_at.desc(), ReadingEntry.id.desc()))
    return [reading_item(row) for row in rows]


@router.post("/reading-list", response_model=ReadingItem, status_code=201, dependencies=csrf)
def save(body: SaveBook, user: CurrentUser, db: Db):
    if not book_exists(body.isbn):
        raise HTTPException(404, "Book ISBN was not found in the catalog.")
    row = ReadingEntry(user_id=user.id, isbn=body.isbn, reading_status=body.reading_status)
    db.add(row)
    commit(db, "This edition is already in your reading list.")
    db.refresh(row)
    return reading_item(row)


@router.patch("/reading-list/{entry_id}", response_model=ReadingItem, dependencies=csrf)
def update(entry_id: int, body: ReadingUpdate, user: CurrentUser, db: Db):
    row = owned_entry(entry_id, user, db)
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    db.flush()
    db.refresh(row)
    result = reading_item(row)
    db.commit()
    return result


@router.delete("/reading-list/{entry_id}", status_code=204, dependencies=csrf)
def remove(entry_id: int, user: CurrentUser, db: Db):
    db.delete(owned_entry(entry_id, user, db))
    db.commit()
