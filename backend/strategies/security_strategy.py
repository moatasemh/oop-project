import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time

from interfaces.security import IPasswordHasher, IStudentPassSigner, ITokenSigner
from models.exceptions import InvalidCredentialsError

PBKDF2_ITERATIONS = 600_000  # המלצת OWASP עבור PBKDF2-HMAC-SHA256
SALT_BYTES = 16
TOKEN_TTL_S = 12 * 60 * 60


class Pbkdf2PasswordHasher(IPasswordHasher):
    """PBKDF2-HMAC-SHA256 עם salt אקראי לכל משתמש. פורמט: algorithm$iterations$salt$hash."""

    ALGORITHM = "pbkdf2_sha256"

    def __init__(self, iterations: int = PBKDF2_ITERATIONS):
        self.iterations = iterations

    def hash(self, password: str) -> str:
        salt = secrets.token_bytes(SALT_BYTES)
        digest = self._derive(password, salt, self.iterations)
        return f"{self.ALGORITHM}${self.iterations}${salt.hex()}${digest.hex()}"

    def verify(self, password: str, stored_hash: str) -> bool:
        try:
            algorithm, iterations, salt, digest = stored_hash.split("$")
            if algorithm != self.ALGORITHM:
                return False
            actual = self._derive(password, bytes.fromhex(salt), int(iterations))
            return hmac.compare_digest(actual, bytes.fromhex(digest))
        except ValueError:
            return False

    @staticmethod
    def _derive(password: str, salt: bytes, iterations: int) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


class HmacJwtSigner(ITokenSigner):
    """
    JWT חתום ב-HS256. האלגוריתם קבוע בקוד ואינו נקרא מהטוקן,
    ולכן התקפות "alg: none" והחלפת אלגוריתם אינן אפשריות.
    """

    HEADER = {"alg": "HS256", "typ": "JWT"}

    def __init__(self, secret: str, ttl_s: int = TOKEN_TTL_S, clock=time.time):
        if not secret:
            raise ValueError("JWT secret must not be empty")
        self._secret = secret.encode("utf-8")
        self._ttl_s = ttl_s
        self._clock = clock

    def issue(self, subject: str) -> str:
        now = int(self._clock())
        payload = {"sub": subject, "iat": now, "exp": now + self._ttl_s}
        signed = f"{_encode_json(self.HEADER)}.{_encode_json(payload)}"
        return f"{signed}.{_b64encode(self._sign(signed))}"

    def verify(self, token: str) -> str:
        invalid = InvalidCredentialsError("ההתחברות אינה תקפה. יש להתחבר מחדש.")
        try:
            signed, signature = token.rsplit(".", 1)
            if not hmac.compare_digest(self._sign(signed), _b64decode(signature)):
                raise invalid
            header, payload = (json.loads(_b64decode(part)) for part in signed.split("."))
            if header.get("alg") != self.HEADER["alg"] or payload["exp"] <= self._clock():
                raise invalid
            return str(payload["sub"])
        except (ValueError, KeyError, TypeError, AttributeError, binascii.Error) as exc:
            raise invalid from exc

    def _sign(self, signed: str) -> bytes:
        return hmac.new(self._secret, signed.encode("utf-8"), hashlib.sha256).digest()


class HmacStudentPassSigner(IStudentPassSigner):
    """אישור כניסה חתום לשיעור אחד, בפורמט student_id.signature. אינו תקף בשיעור אחר."""

    def __init__(self, secret: str):
        self._secret = secret.encode("utf-8")

    def issue(self, session_id: str, student_id: str) -> str:
        return f"{student_id}.{self._sign(session_id, student_id)}"

    def verify(self, session_id: str, token: str) -> str:
        student_id, _, signature = (token or "").rpartition(".")
        if not hmac.compare_digest(signature.encode("utf-8"), self._sign(session_id, student_id).encode("ascii")):
            raise InvalidCredentialsError("הזיהוי אינו תקף. יש להירשם שוב מאותו מכשיר.")
        return student_id

    def _sign(self, session_id: str, student_id: str) -> str:
        message = f"student-pass:{session_id}:{student_id}".encode("utf-8")
        return _b64encode(hmac.new(self._secret, message, hashlib.sha256).digest())


def _encode_json(data: dict) -> str:
    return _b64encode(json.dumps(data, separators=(",", ":")).encode("utf-8"))


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
