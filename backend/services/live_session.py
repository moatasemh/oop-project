import asyncio
import math
import re
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache

from models.anti_cheat import Attendee, CheckInFacts, SessionSnapshot
from models.domain import AttendanceRecord, ClassSession, Course, Enrollment, VerificationLevel
from models.engagement import ConfusionLog
from models.exceptions import ConflictError


def utc_now() -> str:
    """זמן נוכחי בפורמט של PocketBase, למשל 2027-01-01 10:00:00.123Z."""
    return format_time(datetime.now(timezone.utc).timestamp())


def format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


@lru_cache(maxsize=4096)
def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def checkin_seconds(records: list[AttendanceRecord]) -> float:
    """
    מהירות הרישום: הזמן מהנרשם הראשון עד ש-90% נרשמו. מאחר אחד בדקה ה-40 לא הופך
    רישום של חצי דקה לרישום של 40 דקות. סימון ידני אינו נספר.
    """
    times = sorted(
        r.checked_in_at for r in records
        if r.checked_in_at and r.verification_level != VerificationLevel.MANUAL_OVERRIDE.value
    )
    if not times:
        return 0.0
    most = times[math.ceil(0.9 * len(times)) - 1]
    return round((parse_time(most) - parse_time(times[0])).total_seconds(), 1)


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
        self.polls: dict[str, dict] = {}             # poll_id -> כל סקרי השיעור, לפי סדר הפתיחה
        self.challenges: list[dict] = []                 # אתגרים שהסתיימו
        self.device_history: dict[str, set[str]] = {}    # student_id -> מכשירים משיעורים קודמים בקורס
        self.presence: dict[str, dict[object, bool]] = {}  # student_id -> חיבור פתוח -> האם הדף גלוי
        self.last_audit_alert: dict | None = None
        # בשיעור שנטען אחרי סגירה הגרף משוחזר ממה שנשמר
        opened_at = parse_time(session.opened_at).timestamp() if session.opened_at else 0.0
        self.confusion = ConfusionLog(opened_at, session.confusion_timeline.get("buckets", ()))
        self.last_confusion: dict | None = None
        self.exit_tickets: dict[str, dict] = {}      # voter_hash -> משוב. מזהה הסטודנט לא נשמר בשום מקום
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

    # ---------- סקרים ----------
    @property
    def active_poll(self) -> dict | None:
        """הסקר הפתוח כפי שהסטודנטים רואים אותו: בלי התוצאות ובלי התשובה הנכונה."""
        poll = next((p for p in reversed(self.polls.values()) if p["status"] == "active"), None)
        return {k: poll[k] for k in ("id", "session_id", "question", "options", "kind")} if poll else None

    def poll_report(self, poll_id: str) -> dict:
        """סקר ותוצאותיו למרצה, במספרים בלבד. מי ענה מה נשלח רק בבקשה מפורשת."""
        poll = self.polls[poll_id]
        counts = Counter(vote["answer"] for vote in self.votes.get(poll_id, {}).values())
        total = sum(counts.values())

        def percent(option: str) -> int:
            return round(100 * counts[option] / total) if total else 0

        return {
            **poll,
            "minute": self.minute_of(parse_time(poll["opened_at"]).timestamp()) if poll["opened_at"] else None,
            "total": total,
            "present": len(self.records),
            "results": [{"option": o, "count": counts[o], "percent": percent(o)} for o in poll["options"]],
            "accuracy_percent": percent(poll["correct_answer"]) if poll["correct_answer"] and total else None,
        }

    def minute_of(self, timestamp: float) -> int:
        """כמה דקות עברו מפתיחת השיעור."""
        return max(0, int((timestamp - parse_time(self.session.opened_at).timestamp()) // 60))

    # ---------- נוכחות ופעילות ----------
    def activity_of(self, student_id: str) -> dict:
        return {
            "polls": sum(1 for votes in list(self.votes.values()) if student_id in votes),
            "questions": sum(1 for m in self.messages if m["student_id"] == student_id),
        }

    @property
    def headcount(self) -> int | None:
        """הספירה הסופית של המרצה, ולפני הסגירה הספירה מהתמונה. None = עדיין לא נספרו ראשים."""
        if not self.session.is_open and self.session.closed_at:
            return self.session.final_headcount
        return self.session.ai_headcount or None

    @staticmethod
    def checked_in_at(record: AttendanceRecord) -> float:
        return parse_time(record.checked_in_at).timestamp()

    def snapshot(self, now: float) -> SessionSnapshot:
        """מה שמנוע האמון רואה. הפעילות נספרת פעם אחת לכל הכיתה ולא לכל סטודנט."""
        voted = {student_id for votes in self.votes.values() for student_id in votes}
        asked = {message["student_id"] for message in self.messages}
        return SessionSnapshot(
            now=now,
            attendees=[
                Attendee(
                    student_id=r.student_id,
                    student_name=r.student_name,
                    checked_in_at=self.checked_in_at(r),
                    device_hash=r.device_hash,
                    facts=CheckInFacts.from_dict(r.checkin_facts),
                    voted=r.student_id in voted,
                    asked=r.student_id in asked,
                    trust_score=r.trust_score,
                    is_verified=r.verification_level == VerificationLevel.VERIFIED_LIVE.value,
                )
                for r in self.records.values() if r.verification_level != VerificationLevel.MANUAL_OVERRIDE.value
            ],
            checked_in_count=len(self.records),
            headcount=self.headcount,
            device_history=self.device_history,
            names={e.id: e.student_name for e in self.roster.values()} if self.device_history else {},
        )

    def attendance_row(self, student_id: str) -> dict:
        """שורה בטבלת המרצה. טביעת המכשיר והעובדות הגולמיות לא נשלחות לדפדפן."""
        student, record = self.roster[student_id], self.records.get(student_id)
        return {
            "student_id": student.id,
            "student_name": student.student_name,
            "group": student.group,
            "status": record.status if record else "ABSENT",
            "verification_level": record.verification_level if record else "",
            "trust_score": record.trust_score if record else None,
            "trust_status": record.trust_status.value if record else "",
            "checked_in_at": record.checked_in_at if record else "",
        }

    def attendance_event(self, record: AttendanceRecord) -> dict:
        return {"type": "attendance", "student": self.attendance_row(record.student_id), "metrics": self.metrics()}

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
