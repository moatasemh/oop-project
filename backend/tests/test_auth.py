"""בדיקות לאימות מרצים: גיבוב סיסמאות, JWT והרשמה / התחברות."""
import base64
import json

import pytest

from fakes import InMemoryRepository
from models.exceptions import ConflictError, InvalidCredentialsError, ValidationError
from services.auth_service import AuthService
from strategies.security_strategy import HmacJwtSigner, Pbkdf2PasswordHasher


@pytest.fixture
def auth():
    return AuthService(InMemoryRepository(), Pbkdf2PasswordHasher(iterations=10), HmacJwtSigner("k" * 32))


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def test_password_hash_is_salted_and_verifiable():
    hasher = Pbkdf2PasswordHasher(iterations=10)
    first, second = hasher.hash("סיסמה-123"), hasher.hash("סיסמה-123")
    assert first != second
    assert "סיסמה-123" not in first
    assert hasher.verify("סיסמה-123", first)
    assert not hasher.verify("other", first)
    assert not hasher.verify("x", "corrupt")


def test_default_hash_strength():
    assert Pbkdf2PasswordHasher().iterations >= 600_000


def test_register_then_login_and_authenticate(auth):
    _, created = auth.register(" Dana@Uni.ac.il ", "password1", "דנה")
    token, lecturer = auth.login("dana@uni.ac.il", "password1")
    assert lecturer.id == created.id
    assert auth.authenticate(token).email == "dana@uni.ac.il"
    assert "password_hash" not in lecturer.to_dict()
    assert auth.repo.rows("lecturers")[0]["password_hash"].startswith("pbkdf2_sha256$")


def test_duplicate_email_is_rejected(auth):
    auth.register("a@b.co", "password1", "A")
    with pytest.raises(ConflictError):
        auth.register("A@B.CO", "password2", "B")


@pytest.mark.parametrize("email,password,name", [
    ("not-an-email", "password1", "A"),
    ('a"||b@c.co', "password1", "A"),
    ("a@b.co", "short", "A"),
    ("a@b.co", "password1", "  "),
])
def test_register_validation(auth, email, password, name):
    with pytest.raises(ValidationError):
        auth.register(email, password, name)


@pytest.mark.parametrize("email,password", [("a@b.co", "wrong-pass"), ("x@b.co", "password1"), ('"', "password1")])
def test_login_failures_look_identical(auth, email, password):
    auth.register("a@b.co", "password1", "A")
    with pytest.raises(InvalidCredentialsError, match="אימייל או סיסמה שגויים"):
        auth.login(email, password)


def test_tampered_forged_and_expired_tokens_are_rejected():
    now = [1000.0]
    signer = HmacJwtSigner("k" * 32, ttl_s=60, clock=lambda: now[0])
    token = signer.issue("lec1")
    assert signer.verify(token) == "lec1"

    header, _, signature = token.split(".")
    forged_payload = b64({"sub": "lec2", "exp": 9999999999})
    bad_tokens = [
        f"{header}.{forged_payload}.{signature}",
        f"{b64({'alg': 'none', 'typ': 'JWT'})}.{forged_payload}.",
        HmacJwtSigner("other" * 8, clock=lambda: now[0]).issue("lec1"),
        "", "a.b", "a.b.c", "é.é.é",
    ]
    for bad in bad_tokens:
        with pytest.raises(InvalidCredentialsError):
            signer.verify(bad)

    now[0] += 61
    with pytest.raises(InvalidCredentialsError):
        signer.verify(token)


def test_deleted_lecturer_token_stops_working(auth):
    token, lecturer = auth.register("a@b.co", "password1", "A")
    auth.repo.delete_record("lecturers", lecturer.id)
    with pytest.raises(InvalidCredentialsError):
        auth.authenticate(token)
