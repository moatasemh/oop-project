from dataclasses import asdict, dataclass, field, fields
from enum import Enum


class SuspicionLevel(str, Enum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class AntiCheatMode(str, Enum):
    STRICT = "strict"
    BALANCED = "balanced"
    FAST = "fast"


class SessionStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"


class VerificationLevel(str, Enum):
    REGISTERED = "REGISTERED"
    VERIFIED_ACTIVE = "VERIFIED_ACTIVE"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"


class Entity:
    """בסיס לישויות הנשמרות במסד הנתונים."""

    @classmethod
    def from_record(cls, record: dict):
        """לוקח רק שדות מוכרים, ומתעלם משדות פנימיים של PocketBase כמו collectionId."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in record.items() if k in known and v is not None})

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Lecturer(Entity):
    id: str
    email: str
    name: str
    password_hash: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        """ייצוג לשליחה ללקוח. גיבוב הסיסמה לעולם לא נכלל."""
        return {"id": self.id, "email": self.email, "name": self.name}


@dataclass
class Course(Entity):
    id: str
    lecturer_id: str
    name: str
    code: str = ""
    anti_cheat_mode: str = AntiCheatMode.BALANCED.value
    privacy_hash_devices: bool = True
    open_enrollment: bool = False
    created: str = ""


@dataclass
class Enrollment(Entity):
    """סטודנט הרשום לקורס מסוים (שורה ברשימת הקורס)."""
    id: str
    course_id: str
    student_name: str
    student_email: str = ""
    group: str = ""


@dataclass
class ClassSession(Entity):
    id: str
    title: str
    class_code: str
    status: str
    course_id: str = ""
    lecturer_id: str = ""
    ai_headcount: int = 0
    final_headcount: int = 0
    opened_at: str = ""
    closed_at: str = ""

    @property
    def is_open(self) -> bool:
        return self.status == SessionStatus.OPEN.value

    def to_public_dict(self) -> dict:
        """ייצוג למשתמש לא מזוהה. הקוד הכיתתי לעולם לא נכלל."""
        return {"id": self.id, "course_id": self.course_id, "title": self.title, "status": self.status}


@dataclass
class AttendanceRecord(Entity):
    id: str
    session_id: str
    student_id: str
    student_name: str
    status: str
    verification_level: str
    course_id: str = ""
    trust_score: int = 100
    device_hash: str = ""
    checked_in_at: str = ""

    def to_public_dict(self) -> dict:
        """מה שהסטודנט מקבל על עצמו, בלי ציון אמון וטביעת מכשיר."""
        return {
            "student_id": self.student_id,
            "student_name": self.student_name,
            "status": self.status,
            "checked_in_at": self.checked_in_at,
        }


@dataclass
class SuspicionReport:
    ai_headcount: int
    registered_count: int
    verified_active_count: int
    delta: int
    excess_ratio: float
    level: SuspicionLevel
    explanation: str

    def to_dict(self) -> dict:
        data = asdict(self)
        data["level"] = self.level.value
        return data
