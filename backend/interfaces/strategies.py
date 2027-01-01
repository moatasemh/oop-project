from abc import ABC, abstractmethod
from models.anti_cheat import SessionSnapshot, TrustSignal
from models.domain import AttendanceRecord, Enrollment, SuspicionReport

class IHeadcountStrategy(ABC):
    @abstractmethod
    def count_heads(self, image_bytes: bytes, mime_type: str) -> int:
        pass

class ISuspicionStrategy(ABC):
    @abstractmethod
    def calculate(self, registered_count: int, ai_headcount: int, verified_active_count: int = 0) -> SuspicionReport:
        pass
    @abstractmethod
    def classify_student(self, is_active: bool, delta: int, ai_headcount: int):
        pass

class IExportStrategy(ABC):
    @property
    @abstractmethod
    def media_type(self) -> str:
        pass

    @property
    @abstractmethod
    def file_extension(self) -> str:
        pass

    @abstractmethod
    def export(self, students: list[Enrollment], records: list[AttendanceRecord], session_id: str = None) -> bytes:
        pass


class ISimilarityStrategy(ABC):
    """חוזה לאלגוריתם השוואת דמיון בין קבצי קוד (Strategy Pattern)."""

    @abstractmethod
    def fingerprint(self, sources: dict[str, str]) -> set[int]:
        pass

    @abstractmethod
    def score(self, a: set[int], b: set[int]) -> float:
        pass


class IBriefStrategy(ABC):
    """חוזה ליצירת תדריך הכנה לשיעור הבא מתוך נתוני השיעור (ראה FeedbackService.summary)."""

    source: str

    @abstractmethod
    def generate(self, evidence: dict) -> dict:
        """מחזיר headline, findings ו-recommendations, או זורק ExternalServiceError."""


class IAntiCheatSignalStrategy(ABC):
    """
    אות אחד במנוע האמון. כל אסטרטגיה בוחנת את השיעור כולו, כי רוב האותות הם יחסיים
    (מכשיר משותף, רשת חריגה), ומחזירה ראיות לפי סטודנט.
    חייבת להיות פונקציה טהורה של תמונת המצב: הציון מחושב מחדש מאפס בכל שינוי.
    """

    name: str

    @abstractmethod
    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        """student_id -> אותות. סטודנט ללא אותות אינו חייב להופיע."""
