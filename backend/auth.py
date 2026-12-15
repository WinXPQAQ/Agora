import asyncio
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, parse_authentication_credential_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .config import APP_NAME

COOKIE_NAME = "agora_session"
SESSION_SECONDS = 30 * 24 * 60 * 60
CHALLENGE_SECONDS = 120
LIMIT_SECONDS = 300
MAX_FAILURES = 5
ITERATIONS = 600_000
router = APIRouter(prefix="/api/auth")
PUBLIC_API = {
    ("GET", "/api/health"),
    ("GET", "/api/auth/status"),
    ("POST", "/api/auth/setup"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/passkey/login/options"),
    ("POST", "/api/auth/passkey/login/verify"),
}


class SetupBody(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=10, max_length=1024)


class LoginBody(BaseModel):
    password: str = Field(max_length=1024)


class CredentialBody(BaseModel):
    credential: dict


class RegistrationBody(CredentialBody):
    label: str = Field(default="Passkey", max_length=100)


@dataclass
class Challenge:
    value: bytes
    rp_id: str
    origin: str
    owner: str | None
    expires_at: float


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def session_token_from_request(request):
    cookie = request.cookies.get(COOKIE_NAME)
    if cookie:
        return cookie
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.query_params.get("session_token") or ""


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS).hex()


def forwarded(request, header):
    return request.headers.get(header, "").split(",", 1)[0].strip()


def is_secure(request):
    return request.url.scheme == "https" or forwarded(request, "x-forwarded-proto").lower() == "https"


def relying_party(request):
    scheme = "https" if is_secure(request) else "http"
    host = forwarded(request, "x-forwarded-host") or request.headers.get("host", "")
    value = request.headers.get("origin") or f"{scheme}://{host}"
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment or any(ch.isspace() for ch in value)):
            raise ValueError
        port = url.port
    except ValueError as exc:
        raise HTTPException(400, "Invalid WebAuthn origin") from exc
    rp_id = url.hostname
    origin_host = f"[{rp_id}]" if ":" in rp_id else rp_id
    default_port = 443 if url.scheme == "https" else 80
    origin_port = f":{port}" if port is not None and port != default_port else ""
    return rp_id, f"{url.scheme}://{origin_host}{origin_port}"


class Auth:
    def __init__(self, db):
        self.db = db
        self.failures = {}
        self.challenges = {}
        self.last_rate_cleanup = time.monotonic()

    def user(self, token):
        if not token:
            return None
        return self.db.one("""
            SELECT u.id, u.username FROM users u JOIN sessions s ON s.user_id = u.id
            WHERE s.token_hash = ? AND s.expires_at > ?
        """, (token_hash(token), time.time()))

    def new_session(self, request, response, connection, user_id):
        token = secrets.token_urlsafe(32)
        now = time.time()
        previous = request.cookies.get(COOKIE_NAME)
        if previous:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(previous),))
        connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            (token_hash(token), user_id, now, now + SESSION_SECONDS),
        )
        response.set_cookie(
            COOKIE_NAME, token, max_age=SESSION_SECONDS, httponly=True,
            samesite="lax", secure=is_secure(request),
        )
        return token

    def status(self, authenticated):
        user = self.db.one("""
            SELECT username, (SELECT count(*) FROM passkeys WHERE user_id = users.id) AS passkeys_count
            FROM users
        """)
        return {
            "initialized": user is not None,
            "authenticated": authenticated,
            "username": user["username"] if user else None,
            "passkeys_count": user["passkeys_count"] if user else 0,
            "app_name": APP_NAME,
        }

    def check_rate(self, ip):
        now = time.monotonic()
        cutoff = now - LIMIT_SECONDS
        if now - self.last_rate_cleanup >= LIMIT_SECONDS:
            self.failures = {key: values for key, values in self.failures.items() if values and values[-1] > cutoff}
            self.last_rate_cleanup = now
        values = self.failures.get(ip)
        if values:
            while values and values[0] <= cutoff:
                values.popleft()
            if len(values) >= MAX_FAILURES:
                retry = max(1, int(values[0] + LIMIT_SECONDS - now) + 1)
                raise HTTPException(429, "Too many login attempts", headers={"Retry-After": str(retry)})

    def issue_challenge(self, request, response, purpose, value, rp_id, origin, owner=None):
        now = time.monotonic()
        cookie = f"agora_passkey_{purpose}"
        self.challenges.pop((purpose, request.cookies.get(cookie)), None)
        self.challenges = {key: item for key, item in self.challenges.items() if item.expires_at > now}
        key = secrets.token_urlsafe(32)
        self.challenges[purpose, key] = Challenge(value, rp_id, origin, owner, now + CHALLENGE_SECONDS)
        response.set_cookie(cookie, key, max_age=CHALLENGE_SECONDS, httponly=True,
                            samesite="lax", secure=is_secure(request), path=f"/api/auth/passkey/{purpose}")

    def take_challenge(self, request, response, purpose, owner=None):
        cookie = f"agora_passkey_{purpose}"
        challenge = self.challenges.pop((purpose, request.cookies.get(cookie)), None)
        response.delete_cookie(cookie, path=f"/api/auth/passkey/{purpose}",
                               httponly=True, samesite="lax", secure=is_secure(request))
        if (not challenge or challenge.expires_at <= time.monotonic() or challenge.owner != owner
                or (challenge.rp_id, challenge.origin) != relying_party(request)):
            raise HTTPException(400, "Invalid or expired WebAuthn challenge")
        return challenge


@router.get("/status")
async def auth_status(request: Request):
    return request.app.state.auth.status(request.state.user is not None)


@router.post("/setup")
async def setup(body: SetupBody, request: Request, response: Response):
    auth = request.app.state.auth
    username = body.username.strip()
    if not username:
        raise HTTPException(422, "Username is required")
    if auth.db.one("SELECT 1 FROM users"):
        raise HTTPException(409, "Agora is already initialized")
    salt = secrets.token_bytes(32)
    digest = await asyncio.to_thread(password_hash, body.password, salt)
    with auth.db.connect(write=True) as connection:
        if connection.execute("SELECT 1 FROM users").fetchone():
            raise HTTPException(409, "Agora is already initialized")
        connection.execute("INSERT INTO users VALUES (1, ?, ?, ?, ?)", (username, digest, salt.hex(), time.time()))
        auth.new_session(request, response, connection, 1)
    return auth.status(True)


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response):
    auth = request.app.state.auth
    ip = request.client.host if request.client else ""
    auth.check_rate(ip)
    row = auth.db.one("SELECT id, password_hash, password_salt FROM users")
    if row is None:
        raise HTTPException(409, "Agora is not initialized")
    digest = await asyncio.to_thread(password_hash, body.password, bytes.fromhex(row["password_salt"]))
    auth.check_rate(ip)
    if not hmac.compare_digest(digest, row["password_hash"]):
        auth.failures.setdefault(ip, deque()).append(time.monotonic())
        raise HTTPException(401, "Unauthorized")
    auth.failures.pop(ip, None)
    with auth.db.connect(write=True) as connection:
        auth.new_session(request, response, connection, row["id"])
    return auth.status(True)


@router.get("/transport-token")
async def transport_token(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"session_token": session_token_from_request(request)}


@router.post("/logout")
async def logout(request: Request, response: Response):
    token = session_token_from_request(request)
    if token:
        with request.app.state.db.connect(write=True) as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
        request.app.state.hub.disconnect_session(token)
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="lax", secure=is_secure(request))
    return {"ok": True}


@router.post("/passkey/register/options")
async def register_options(request: Request, response: Response):
    auth = request.app.state.auth
    user = request.state.user
    rp_id, origin = relying_party(request)
    options = generate_registration_options(
        rp_id=rp_id, rp_name=APP_NAME, user_id=str(user["id"]).encode(), user_name=user["username"],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED, user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=credential_descriptors(auth, rp_id),
    )
    auth.issue_challenge(request, response, "register", options.challenge, rp_id, origin,
                         token_hash(session_token_from_request(request)))
    return json.loads(options_to_json(options))


@router.post("/passkey/register/verify")
async def register_verify(body: RegistrationBody, request: Request, response: Response):
    auth = request.app.state.auth
    challenge = auth.take_challenge(request, response, "register", token_hash(session_token_from_request(request)))
    try:
        result = verify_registration_response(
            credential=body.credential, expected_challenge=challenge.value, expected_rp_id=challenge.rp_id,
            expected_origin=challenge.origin, require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise HTTPException(400, "Invalid passkey registration") from exc

    credential_id = bytes_to_base64url(result.credential_id)
    with auth.db.connect(write=True) as connection:
        cursor = connection.execute("""
            INSERT INTO passkeys (id, user_id, rp_id, public_key, sign_count, label, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
        """, (credential_id, request.state.user["id"], challenge.rp_id, result.credential_public_key,
              result.sign_count, body.label.strip() or "Passkey", time.time()))
        if not cursor.rowcount:
            raise HTTPException(409, "Passkey is already registered")
    return {"ok": True, "id": credential_id}


@router.get("/passkeys")
async def list_passkeys(request: Request):
    return [dict(row) for row in request.app.state.db.all("""
        SELECT id, label, created_at, last_used_at FROM passkeys WHERE user_id = ? ORDER BY created_at, id
    """, (request.state.user["id"],))]


@router.delete("/passkeys/{credential_id}")
async def delete_passkey(credential_id: str, request: Request):
    with request.app.state.db.connect(write=True) as connection:
        cursor = connection.execute("DELETE FROM passkeys WHERE id = ? AND user_id = ?",
                                    (credential_id, request.state.user["id"]))
        if not cursor.rowcount:
            raise HTTPException(404, "Passkey not found")
    return {"ok": True}


def credential_descriptors(auth, rp_id):
    return [PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["id"])) for row in auth.db.all(
        "SELECT id FROM passkeys WHERE rp_id = ? ORDER BY created_at", (rp_id,),
    )]


@router.post("/passkey/login/options")
async def passkey_login_options(request: Request, response: Response):
    auth = request.app.state.auth
    rp_id, origin = relying_party(request)
    options = generate_authentication_options(
        rp_id=rp_id, allow_credentials=credential_descriptors(auth, rp_id),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    auth.issue_challenge(request, response, "login", options.challenge, rp_id, origin)
    return json.loads(options_to_json(options))


@router.post("/passkey/login/verify")
async def passkey_login_verify(body: CredentialBody, request: Request, response: Response):
    auth = request.app.state.auth
    challenge = auth.take_challenge(request, response, "login")
    try:
        credential = parse_authentication_credential_json(body.credential)
        credential_id = bytes_to_base64url(credential.raw_id)
        with auth.db.connect(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM passkeys WHERE id = ? AND rp_id = ?", (credential_id, challenge.rp_id)
            ).fetchone()
            if row is None:
                raise HTTPException(401, "Unauthorized")
            result = verify_authentication_response(
                credential=credential, expected_challenge=challenge.value, expected_rp_id=challenge.rp_id,
                expected_origin=challenge.origin, credential_public_key=row["public_key"],
                credential_current_sign_count=row["sign_count"], require_user_verification=True,
            )
            connection.execute("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
                               (result.new_sign_count, time.time(), credential_id))
            auth.new_session(request, response, connection, row["user_id"])
    except (WebAuthnException, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise HTTPException(401, "Unauthorized") from exc
    return auth.status(True)
