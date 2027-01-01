"""מודלים של מנוע האמון: אות חשד, עובדות שנאספו ברישום, ותמונת מצב של שיעור."""
from dataclasses import asdict, dataclass, field, fields
from enum import Enum


class Severity(str, Enum):
    POSITIVE = "positive"  # זיכוי
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class QrStatus(str, Enum):
    FRESH = "fresh"
    STALE = "stale"                # פג, חסר או מזויף
    NOT_REQUIRED = "not_required"  # מצב מהיר


class ChallengeOutcome(str, Enum):
    PASSED = "passed"
    FAILED = "failed"  # בחר סמל שגוי
    MISSED = "missed"  # לא ענה בזמן


@dataclass(frozen=True)
class TrustSignal:
    """ראיה אחת. delta שלילי מוריד אמון, וחיובי מחזיר אמון."""
    strategy_name: str
    delta: int
    code: str
    reason_he: str
    severity: Severity
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {**asdict(self), "severity": self.severity.value}


@dataclass(frozen=True)
class RequestOrigin:
    """מאיפה הגיעה הבקשה. קיים רק בזמן הרישום ולא נשמר: כתובת IP היא מידע אישי."""
    peer_ip: str = ""
    forwarded_for: str = ""
    user_agent: str = ""


@dataclass(frozen=True)
class CheckInFacts:
    """
    העובדות שמהן מחושב הציון. נשמרות עם הרישום, ולכן הציון ניתן לחישוב מחדש בכל רגע
    (למשל כשמתגבשת רשת הכיתה) וגם אחרי הפעלה מחדש של השרת.
    """
    qr_status: str = ""
    network: str = ""  # גיבוב של תת-הרשת, לא הכתובת עצמה
    agent: str = ""    # גיבוב של ה-User-Agent
    absent_since: float | None = None  # רק אם הסטודנט נעלם סמוך לרישום ועדיין לא חזר
    challenge_results: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict | None) -> "CheckInFacts":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (data or {}).items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Attendee:
    """סטודנט שנרשם, כפי שהאסטרטגיות רואות אותו."""
    student_id: str
    student_name: str
    checked_in_at: float
    device_hash: str
    facts: CheckInFacts
    voted: bool = False
    asked: bool = False
    trust_score: int = 100
    is_verified: bool = False


@dataclass(frozen=True)
class SessionSnapshot:
    """תמונת מצב לקריאה בלבד. סימון ידני של המרצה אינו נכלל ב-attendees, כי המרצה הוא הסמכות."""
    now: float
    attendees: list[Attendee]
    checked_in_count: int = 0
    headcount: int | None = None  # None = עדיין לא נספרו ראשים
    device_history: dict[str, set[str]] = field(default_factory=dict)  # student_id -> מכשירים משיעורים קודמים
    names: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HeadcountAudit:
    """תוצאת ההשוואה בין ספירת הראשים למספר הנרשמים."""
    headcount: int | None
    checked_in: int
    delta: int
    suspect_ids: list[str]  # מהחשוד ביותר

    @property
    def audit_mode(self) -> bool:
        return self.delta > 0


@dataclass(frozen=True)
class ChallengeSymbol:
    id: str
    shape: str
    color: str
    label_he: str


CHALLENGE_SYMBOLS = (
    ChallengeSymbol("blue_triangle", "triangle", "#1565ff", "משולש כחול"),
    ChallengeSymbol("red_circle", "circle", "#e00022", "עיגול אדום"),
    ChallengeSymbol("green_square", "square", "#00963f", "ריבוע ירוק"),
    ChallengeSymbol("yellow_star", "star", "#ffc400", "כוכב צהוב"),
    ChallengeSymbol("purple_diamond", "diamond", "#8e24e8", "מעוין סגול"),
    ChallengeSymbol("orange_hexagon", "hexagon", "#ff6a00", "משושה כתום"),
)
