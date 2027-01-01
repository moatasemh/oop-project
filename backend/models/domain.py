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
    VERIFIED_LIVE = "VERIFIED_LIVE"            # עבר אתגר אימות חי
    FLAGGED_UNVERIFIED = "FLAGGED_UNVERIFIED"  # נכשל באתגר או לא ענה


class TrustStatus(str, Enum):
    TRUSTED = "trusted"
    SUSPICIOUS = "suspicious"
    FLAGGED = "flagged"
    VERIFIED_LIVE = "verified_live"
    FLAGGED_UNVERIFIED = "flagged_unverified"


MAX_TRUST = 100
TRUSTED_FROM = 70
SUSPICIOUS_FROM = 40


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
    course_scope: str = ""  # לא ריק רק בטוקן הדגמה: הגישה מוגבלת לקורס הזה. לא נשמר במסד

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
    confusion_timeline: dict = field(default_factory=dict)  # נשמר בסגירת השיעור. ראה ConfusionLog.summary
    checkin_seconds: float = 0  # נשמר בסגירת השיעור. ראה checkin_seconds ב-live_session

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
    trust_score: int = MAX_TRUST
    device_hash: str = ""
    checked_in_at: str = ""
    audit_evidence: list[dict] = field(default_factory=list)  # האותות שמהם הורכב הציון
    checkin_facts: dict = field(default_factory=dict)         # ראה CheckInFacts

    @property
    def trust_status(self) -> TrustStatus:
        """תוצאת אתגר חי גוברת על הציון."""
        if self.verification_level == VerificationLevel.VERIFIED_LIVE.value:
            return TrustStatus.VERIFIED_LIVE
        if self.verification_level == VerificationLevel.FLAGGED_UNVERIFIED.value:
            return TrustStatus.FLAGGED_UNVERIFIED
        if self.trust_score >= TRUSTED_FROM:
            return TrustStatus.TRUSTED
        return TrustStatus.SUSPICIOUS if self.trust_score >= SUSPICIOUS_FROM else TrustStatus.FLAGGED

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
