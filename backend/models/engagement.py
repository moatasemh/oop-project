"""מודלים של השתתפות ומשוב: תבניות סקר מוכנות, דופק הבלבול וכרטיס יציאה."""
import math
from dataclasses import dataclass

CUSTOM_POLL = "custom"


@dataclass(frozen=True)
class PollTemplate:
    """סקר שנשלח בלחיצה אחת, בלי להקליד דבר באמצע ההרצאה."""
    id: str
    question: str
    options: tuple[str, ...]
    correct_answer: str = ""  # התשובה שמעידה על הבנה, אם היא ידועה מראש


POLL_TEMPLATES = {template.id: template for template in (
    PollTemplate("understood", "האם החומר עד כה ברור?", ("הבנתי לגמרי", "קצת לא ברור", "איבדתי אותך"), "הבנתי לגמרי"),
    PollTemplate("board_abcd", "שאלה מהלוח — בחר תשובה", ("א", "ב", "ג", "ד")),
    PollTemplate("pace", "איך קצב השיעור?", ("אפשר להמשיך", "עוד דוגמה בבקשה", "מהיר מדי")),
)}
# רק בסקרים האלה יש תשובה נכונה שהמרצה יכול לסמן בדיעבד
MARKABLE_POLLS = {"board_abcd", CUSTOM_POLL}

FEEDBACK_WINDOW_S = 15 * 60  # אחרי סגירת השיעור
MAX_COMMENT_LENGTH = 400
PACE_RATINGS = ("too_slow", "just_right", "too_fast")
FEEDBACK_TAGS = ("דוגמאות טובות", "מהיר מדי", "חסר תרגול", "ברור ומסודר", "צריך חזרה")

PULSE_ACTIVE_S = 180    # כל לחיצה נחשבת 3 דקות ואז דועכת
PULSE_COOLDOWN_S = 60
CONFUSION_ALERT_PERCENT = 25
MAX_TIMELINE_POINTS = 120  # הגרף החי מציג עד שעתיים אחורה


class ConfusionLog:
    """
    לחיצות "איבדתי אותך" בשיעור אחד, עם חלון זמן נע.

    מי לחץ נשמר בזיכרון בלבד, כדי להגביל קצב ולספור כל סטודנט פעם אחת. החוצה יוצאים רק מספרים.
    הדעיכה מחושבת מהשעון בכל קריאה, ולכן אינה תלויה בטיימר.
    """

    def __init__(self, opened_at: float, buckets: list[dict] = ()):
        self._opened_at = opened_at
        self._last_press: dict[str, float] = {}
        self._buckets: dict[int, dict] = {b["minute"]: dict(b) for b in buckets}
        self._sampled_minute = 0

    def minute(self, now: float) -> int:
        return max(0, int((now - self._opened_at) // 60))

    def cooldown_left(self, student_id: str, now: float) -> int:
        """כמה שניות שלמות נותרו עד שמותר ללחוץ שוב."""
        last = self._last_press.get(student_id)
        return 0 if last is None else max(0, math.ceil(last + PULSE_COOLDOWN_S - now))

    def press(self, student_id: str, now: float, present: int) -> None:
        self._carry_over(now, present)
        self._last_press[student_id] = now
        self._sample(now, present)["presses"] += 1

    def active_count(self, now: float) -> int:
        return sum(1 for pressed_at in self._last_press.values() if now - pressed_at < PULSE_ACTIVE_S)

    def timeline(self, now: float, present: int) -> list[dict]:
        """נקודה לכל דקה, כולל דקות שקטות. הערך הוא השיא באותה דקה."""
        self._carry_over(now, present)
        last = self.minute(now)
        return [
            dict(self._buckets.get(minute) or _empty_bucket(minute))
            for minute in range(max(0, last - MAX_TIMELINE_POINTS + 1), last + 1)
        ]

    def summary(self, now: float, present: int) -> dict:
        """תקציר לשמירה עם השיעור: רק דקות שהיה בהן בלבול, ובלי פרטי סטודנטים."""
        self._carry_over(now, present)
        buckets = [dict(self._buckets[minute]) for minute in sorted(self._buckets)]
        return {"duration_minutes": self.minute(now), "buckets": buckets, "peaks": confusion_peaks(buckets)}

    def _carry_over(self, now: float, present: int) -> None:
        """לחיצה מדקה 3 פעילה גם בדקות 4 ו-5, גם אם איש לא לחץ בהן."""
        current = self.minute(now)
        for minute in range(self._sampled_minute + 1, current + 1):
            at = self._opened_at + minute * 60
            if not self.active_count(at):
                break  # בלי לחיצות חדשות, גם בדקות הבאות לא יהיה בלבול
            self._sample(at, present)
        self._sampled_minute = max(self._sampled_minute, current)

    def _sample(self, now: float, present: int) -> dict:
        bucket = self._buckets.setdefault(self.minute(now), _empty_bucket(self.minute(now)))
        active = self.active_count(now)
        bucket["active_count"] = max(bucket["active_count"], active)
        bucket["active_percent"] = max(bucket["active_percent"], confusion_percent(active, present))
        return bucket


def confusion_percent(active: int, present: int) -> int:
    """מעוגל כלפי מטה, כדי שהמספר על המסך לעולם לא יראה 25% בלי שההתראה פועלת."""
    return min(100, 100 * active // present) if present else 0


def confusion_peaks(buckets: list[dict], limit: int = 3, min_gap: int = 5) -> list[dict]:
    """הדקות הקשות ביותר, מהחמורה. דקות סמוכות שייכות לאותה קפיצה ונספרות פעם אחת."""
    peaks: list[dict] = []
    for bucket in sorted(buckets, key=lambda b: (-b["active_percent"], -b["active_count"], b["minute"])):
        if bucket["active_count"] and all(abs(bucket["minute"] - p["minute"]) >= min_gap for p in peaks):
            peaks.append({k: bucket[k] for k in ("minute", "active_count", "active_percent")})
    return peaks[:limit]


def _empty_bucket(minute: int) -> dict:
    return {"minute": minute, "presses": 0, "active_count": 0, "active_percent": 0}
