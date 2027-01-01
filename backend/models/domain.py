from dataclasses import asdict, dataclass, field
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


@dataclass
class Lecturer:
    id: str
    email: str
    name: str
    password_hash: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        """ייצוג לשליחה ללקוח. גיבוב הסיסמה לעולם לא נכלל."""
        return {"id": self.id, "email": self.email, "name": self.name}


@dataclass
class Course:
    id: str
    lecturer_id: str
    name: str
    code: str = ""
    anti_cheat_mode: str = AntiCheatMode.BALANCED.value
    privacy_hash_devices: bool = True
    open_enrollment: bool = False
    created: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Enrollment:
    """סטודנט הרשום לקורס מסוים (שורה ברשימת הקורס)."""
    id: str
    course_id: str
    student_name: str
    student_email: str = ""
    group: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Student:
    id: str
    name: str
    pin: str
    email: str = ""
    group: str = ""


@dataclass
class ClassSession:
    id: str
    title: str
    class_code: str
    status: str
    ai_headcount: int = 0
    final_headcount: int = 0
    created: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AttendanceRecord:
    id: str
    session_id: str
    student_id: str
    student_name: str
    status: str
    verification_level: str
    created: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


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
