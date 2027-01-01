import asyncio
import re
from datetime import datetime, timezone

from models.domain import AttendanceRecord, ClassSession, Course, Enrollment, VerificationLevel
from models.exceptions import ConflictError


def utc_now() -> str:
    """זמן נוכחי בפורמט של PocketBase, למשל 2027-01-01 10:00:00.123Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def name_key(name: str) -> str:
    """שם להשוואה: בלי רווחים כפולים ובלי הבדל בין אותיות גדולות לקטנות."""
    return re.sub(r"\s+", " ", name or "").strip().casefold()


class LiveSession:
    """
    מצב חי של שיעור אחד בזיכרון: הקורס, הרשימה, הנוכחות והפעילות.
    זהו מקור האמת בזמן השיעור, ומסד הנתונים מתעדכן ממנו דרך ה-WriteQueue.
    כל שינוי מתבצע ב-event loop תחת lock, ולכן בדיקת "כבר נרשם?" והרישום הם פעולה אחת.
    """

    def __init__(
        self,
        session: ClassSession,
        course: Course,
        roster: list[Enrollment],
        records: list[AttendanceRecord] = (),
    ):
        self.lock = asyncio.Lock()
        self.session = session
        self.course = course
        self.records: dict[str, AttendanceRecord] = {r.student_id: r for r in records}
        self.messages: list[dict] = []
        self.votes: dict[str, dict[str, dict]] = {}  # poll_id -> student_id -> הצבעה
        self.active_poll: dict | None = None
        self.roster: dict[str, Enrollment] = {}
        self._by_name: dict[str, list[Enrollment]] = {}
        known = {e.id for e in roster}
        self.merge_roster(list(roster) + [
            # נוכח שאינו ברשימה עדיין חייב להופיע בדשבורד ובייצוא
            Enrollment(id=r.student_id, course_id=course.id, student_name=r.student_name)
            for r in records if r.student_id not in known
        ])

    # ---------- רשימת הקורס ----------
    def merge_roster(self, enrollments: list[Enrollment]) -> None:
        """מיזוג ולא החלפה: סטודנט שהצטרף הרגע אולי עדיין ממתין בתור הכתיבה."""
        self.roster.update({e.id: e for e in enrollments})
        self._by_name = {}
        for enrollment in self.roster.values():
            self._by_name.setdefault(name_key(enrollment.student_name), []).append(enrollment)

    def display_names(self) -> list[str]:
        """השמות לבחירת הסטודנט. אימייל ומזהה לא נחשפים, מלבד רמז לשמות זהים."""
        return sorted(
            self._label(e) if len(group) > 1 else e.student_name
            for group in self._by_name.values() for e in group
        )

    def find_student(self, student_id: str, student_name: str) -> Enrollment | None:
        if student_id in self.roster:
            return self.roster[student_id]
        key = name_key(student_name)
        matches = self._by_name.get(key, [])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ConflictError("יש כמה סטודנטים בשם הזה. יש לבחור את השם המלא מהרשימה.")
        labelled = [
            e for group in self._by_name.values() if len(group) > 1
            for e in group if name_key(self._label(e)) == key
        ]
        if len(labelled) > 1:
            raise ConflictError("לא ניתן להבחין בין סטודנטים זהים בשמם. יש לפנות למרצה.")
        return labelled[0] if labelled else None

    @staticmethod
    def _label(enrollment: Enrollment) -> str:
        account = enrollment.student_email.split("@")[0]
        hint = f"{account[:2]}…{account[-2:]}" if account else f"קבוצה {enrollment.group or '-'}"
        return f"{enrollment.student_name} ({hint})"

    # ---------- נוכחות ופעילות ----------
    def activity_of(self, student_id: str) -> dict:
        return {
            "polls": sum(1 for votes in list(self.votes.values()) if student_id in votes),
            "questions": sum(1 for m in self.messages if m["student_id"] == student_id),
        }

    def metrics(self) -> dict:
        """מדדי מהירות הרישום. סימון ידני של המרצה אינו נספר, כדי לא לעוות את הזמן."""
        times = sorted(
            r.checked_in_at for r in self.records.values()
            if r.checked_in_at and r.verification_level != VerificationLevel.MANUAL_OVERRIDE.value
        )
        elapsed = (parse_time(times[-1]) - parse_time(times[0])).total_seconds() if times else 0.0
        return {
            "checkin_count": len(times),
            "first_checkin_at": times[0] if times else None,
            "last_checkin_at": times[-1] if times else None,
            "elapsed_seconds": round(elapsed, 2),
            "present_count": len(self.records),
            "roster_size": len(self.roster),
        }
