"""עזרים לבניית שאילתות ומזהים בצורה בטוחה."""
import hashlib
import re
import secrets
import string

from models.exceptions import ValidationError

ID_LENGTH = 15  # PocketBase דורש מזהה בן 15 תווים מתוך a-z0-9
_ID_ALPHABET = string.ascii_lowercase + string.digits
_RECORD_ID_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_UNSAFE_VALUE_RE = re.compile(r'["\\\x00-\x1f]')


def is_record_id(value: str) -> bool:
    return bool(_RECORD_ID_RE.fullmatch(value or ""))


def equals(**conditions: str) -> str:
    """
    בונה מסנן "שווה ל-" המחובר ב-&&.
    PocketBase אינו תומך ב-escaping מלא, ולכן ערך עם מרכאות או לוכסן הפוך נדחה:
    אחרת קלט משתמש יכול לפרוץ מהמסנן ולקרוא נתונים של מרצה אחר.
    """
    parts = []
    for field, value in conditions.items():
        text = str(value)
        if _UNSAFE_VALUE_RE.search(text):
            raise ValidationError("הקלט מכיל תווים שאינם מותרים.")
        parts.append(f'{field}="{text}"')
    return " && ".join(parts)


def new_record_id() -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(ID_LENGTH))


def stable_record_id(*parts: str) -> str:
    """
    מזהה דטרמיניסטי: אותו קלט נותן תמיד אותו מזהה.
    כך מסד הנתונים עצמו חוסם כפילויות (למשל אותו סטודנט באותו שיעור), וכתיבה חוזרת בטוחה.
    """
    number = int.from_bytes(hashlib.sha256("\x1f".join(parts).encode("utf-8")).digest(), "big")
    chars = []
    for _ in range(ID_LENGTH):
        number, index = divmod(number, len(_ID_ALPHABET))
        chars.append(_ID_ALPHABET[index])
    return "".join(chars)
