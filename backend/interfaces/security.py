from abc import ABC, abstractmethod


class IPasswordHasher(ABC):
    """חוזה לגיבוב סיסמאות (מאפשר החלפת אלגוריתם בלי לגעת בשירות האימות)."""

    @abstractmethod
    def hash(self, password: str) -> str:
        pass

    @abstractmethod
    def verify(self, password: str, stored_hash: str) -> bool:
        pass


class ITokenSigner(ABC):
    """חוזה להנפקה ואימות של טוקנים חתומים."""

    @abstractmethod
    def issue(self, subject: str) -> str:
        pass

    @abstractmethod
    def verify(self, token: str) -> str:
        """מחזיר את נושא הטוקן, או זורק InvalidCredentialsError."""


class IStudentPassSigner(ABC):
    """
    חוזה לאישור כניסה של סטודנט לשיעור אחד. מזהה הסטודנט אינו סודי מחבריו לכיתה,
    ולכן לבדו אינו מספיק כדי לענות על אתגר או לדווח נוכחות בשמו.
    """

    @abstractmethod
    def issue(self, session_id: str, student_id: str) -> str:
        pass

    @abstractmethod
    def verify(self, session_id: str, token: str) -> str:
        """מחזיר את מזהה הסטודנט, או זורק InvalidCredentialsError."""
