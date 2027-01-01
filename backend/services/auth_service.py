import re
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
        lecturer = _parse(record)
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
        return _parse(record)

    def has_lecturers(self) -> bool:
        return bool(self.repo.get_records(self.COLLECTION))

    def _find_by_email(self, email: str) -> Lecturer | None:
        records = self.repo.get_records(self.COLLECTION, equals(email=email))
        return _parse(records[0]) if records else None


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _parse(record: dict) -> Lecturer:
    return Lecturer(
        id=record["id"],
        email=record.get("email", ""),
        name=record.get("name", ""),
        password_hash=record.get("password_hash", ""),
    )
