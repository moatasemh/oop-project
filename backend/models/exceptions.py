class DomainError(Exception):
    """שגיאת בסיס בשכבת הלוגיקה העסקית (ללא תלות ב-HTTP)."""


class ValidationError(DomainError):
    """נזרקת כאשר קלט המשתמש אינו תקין."""


class ConflictError(DomainError):
    """נזרקת כאשר הפעולה מתנגשת במצב הקיים (למשל אימייל תפוס)."""


class SessionClosedError(DomainError):
    """נזרקת כאשר אין סשן נוכחות פתוח לרישום."""


class InvalidCredentialsError(DomainError):
    """נזרקת כאשר קוד כיתתי, סיסמה או טוקן שגויים."""


class StaleQrError(DomainError):
    """נזרקת במצב מחמיר כאשר קוד ה-QR המתחלף פג, חסר או מזויף."""


class PermissionDeniedError(DomainError):
    """המשתמש מזוהה, אבל הפעולה אינה מותרת לטוקן שלו (למשל טוקן של מצב הדגמה)."""


class RateLimitedError(DomainError):
    """נזרקת כאשר אותו סטודנט חוזר על פעולה מוקדם מדי."""

    def __init__(self, message: str, retry_after_s: int):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ResourceNotFoundError(DomainError):
    """נזרקת כאשר ישות מבוקשת לא נמצאה, או שאינה שייכת למרצה המבקש."""


class ExternalServiceError(DomainError):
    """נזרקת בעת כשל בתקשורת מול שירות חיצוני (Gemini / PocketBase)."""

    def __init__(self, message: str = "", status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def is_transient(self) -> bool:
        """האם יש טעם לנסות שוב: תקלת רשת, עומס או שגיאת שרת, בניגוד לבקשה שנדחתה."""
        return self.status_code is None or self.status_code in (401, 403, 408, 429) or self.status_code >= 500
