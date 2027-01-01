import re
import secrets
import threading

from interfaces.repository import IDataRepository
from interfaces.security import IPasswordHasher, ITokenSigner
from models.domain import Lecturer
from models.exceptions import ConflictError, InvalidCredentialsError, ValidationError
from repositories.query import equals, stable_record_id

EMAIL_RE = re.compile(r"[^@\s\"\\]+@[^@\s\"\\]+\.[^@\s\"\\]+")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
MAX_NAME_LENGTH = 100
# חשבונות שהמערכת יוצרת לעצמה. אי אפשר להירשם אליהם, ואיש אינו יודע את סיסמתם
SERVICE_DOMAIN = "@sandbox.classpulse.invalid"


class AuthService:
    """הרשמה והתחברות של מרצים. מרצה הוא רשומה בטבלת lecturers, ולעולם לא superuser."""

    COLLECTION = "lecturers"

    def __init__(self, repo: IDataRepository, hasher: IPasswordHasher, tokens: ITokenSigner):
        self.repo = repo
        self.hasher = hasher
        self.tokens = tokens
        self._register_lock = threading.Lock()
        # גיבוב דמה: התחברות עם אימייל לא קיים אורכת אותו זמן, ולא חושפת אילו אימיילים רשומים
        self._dummy_hash = hasher.hash("timing-equalizer")

    def register(self, email: str, password: str, name: str) -> tuple[str, Lecturer]:
        email, name = _normalize_email(email), (name or "").strip()
        if not EMAIL_RE.fullmatch(email):
            raise ValidationError("כתובת האימייל אינה תקינה.")
        if email.endswith(SERVICE_DOMAIN):
            raise ValidationError("כתובת האימייל שמורה למערכת.")
        if not name or len(name) > MAX_NAME_LENGTH:
            raise ValidationError("יש להזין שם.")
        if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
            raise ValidationError(f"הסיסמה חייבת להכיל לפחות {MIN_PASSWORD_LENGTH} תווים.")

        password_hash = self.hasher.hash(password)
        with self._register_lock:
            if self._find_by_email(email):
                raise ConflictError("קיים כבר חשבון עם האימייל הזה.")
            record = self.repo.create_record(self.COLLECTION, {
                "id": stable_record_id(self.COLLECTION, email),
                "email": email,
                "name": name,
                "password_hash": password_hash,
            })
        lecturer = Lecturer.from_record(record)
        return self.tokens.issue(lecturer.id), lecturer

    def login(self, email: str, password: str) -> tuple[str, Lecturer]:
        email = _normalize_email(email)
        lecturer = self._find_by_email(email) if EMAIL_RE.fullmatch(email) else None
        stored_hash = lecturer.password_hash if lecturer else self._dummy_hash
        password_ok = self.hasher.verify(password[:MAX_PASSWORD_LENGTH + 1], stored_hash)
        if not lecturer or not password_ok:
            raise InvalidCredentialsError("אימייל או סיסמה שגויים.")
        return self.tokens.issue(lecturer.id), lecturer

    def authenticate(self, token: str) -> Lecturer:
        record = self.repo.get_record(self.COLLECTION, self.tokens.verify(token))
        if not record:
            raise InvalidCredentialsError("החשבון אינו קיים יותר.")
        return Lecturer.from_record(record)

    def has_lecturers(self) -> bool:
        """האם נרשם מרצה אמיתי. חשבונות שירות אינם נספרים."""
        return any(
            not r.get("email", "").endswith(SERVICE_DOMAIN) for r in self.repo.get_records(self.COLLECTION)
        )

    def ensure_service_account(self, email: str, name: str) -> Lecturer:
        """חשבון פנימי עם סיסמה אקראית שאיש אינו יודע. נוצר פעם אחת."""
        with self._register_lock:
            existing = self._find_by_email(email)
            if existing:
                return existing
            return Lecturer.from_record(self.repo.create_record(self.COLLECTION, {
                "id": stable_record_id(self.COLLECTION, email),
                "email": email,
                "name": name,
                "password_hash": self.hasher.hash(secrets.token_hex(32)),
            }))

    def _find_by_email(self, email: str) -> Lecturer | None:
        records = self.repo.get_records(self.COLLECTION, equals(email=email))
        return Lecturer.from_record(records[0]) if records else None


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()

