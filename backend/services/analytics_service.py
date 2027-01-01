import asyncio
import time
from collections import Counter, defaultdict

from interfaces.repository import IDataRepository
from models.domain import AttendanceRecord, ClassSession, SessionStatus, VerificationLevel
from repositories.query import equals
from services.live_session import checkin_seconds
from services.write_queue import WriteQueue

STATS_TTL_S = 300  # הנתיב ציבורי, ולכן אסור שכל בקשה תסרוק את מסד הנתונים


class AnalyticsService:
    """מגמות לאורך שיעורי הקורס, ונתוני שימוש כלליים לדף הבית."""

    def __init__(self, repo: IDataRepository, writes: WriteQueue, hidden_lecturer_id: str = ""):
        self._repo = repo
        self._hidden_lecturer_id = hidden_lecturer_id  # מרצה ההדגמה: נתונים מדומים אינם שימוש
        self._writes = writes
        self._stats: dict | None = None
        self._stats_expire = 0.0
        self._stats_lock = asyncio.Lock()

    # ---------- מגמות בקורס ----------
    async def course_trends(self, course_id: str) -> dict:
        await self._writes.flush()  # משוב שנשלח הרגע ייכלל
        return await asyncio.to_thread(self._course_trends, course_id)

    def _course_trends(self, course_id: str) -> dict:
        in_course = equals(course_id=course_id)
        sessions = [ClassSession.from_record(r) for r in self._repo.get_records("sessions", in_course, "opened_at")]
        roster_size = self._repo.count_records("enrollments", in_course)
        attendance, tickets = defaultdict(list), defaultdict(list)
        for record in self._repo.get_records("attendance", in_course):
            attendance[record["session_id"]].append(AttendanceRecord.from_record(record))
        for ticket in self._repo.get_records("exit_tickets", in_course):
            tickets[ticket["session_id"]].append(ticket)

        tag_totals, tag_sessions = Counter(), Counter()
        for session_tickets in tickets.values():
            in_session = Counter(tag for t in session_tickets for tag in t.get("tags") or [])
            tag_totals.update(in_session)
            tag_sessions.update(in_session.keys())
        return {
            "course_id": course_id,
            "roster_size": roster_size,
            "sessions": [self._session_point(s, attendance[s.id], tickets[s.id], roster_size) for s in sessions],
            "top_tags": [
                {"tag": tag, "count": count, "sessions": tag_sessions[tag]} for tag, count in tag_totals.most_common()
            ],
        }

    @staticmethod
    def _session_point(
        session: ClassSession, records: list[AttendanceRecord], tickets: list[dict], roster_size: int
    ) -> dict:
        peak = next(iter(session.confusion_timeline.get("peaks", ())), {})
        ratings = [t["clarity_rating"] for t in tickets]
        return {
            "session_id": session.id,
            "title": session.title,
            "status": session.status,
            "opened_at": session.opened_at,
            "attendance_count": len(records),
            "attendance_rate": min(100, round(100 * len(records) / roster_size)) if roster_size else None,
            "checkin_seconds": checkin_seconds(records),
            "ticket_count": len(tickets),
            "average_clarity": round(sum(ratings) / len(ratings), 1) if ratings else None,
            "confusion_peak_percent": peak.get("active_percent", 0),
            "confusion_peak_minute": peak.get("minute"),
        }

    # ---------- נתוני שימוש ----------
    async def public_stats(self) -> dict:
        async with self._stats_lock:  # מאה בקשות יחד גורמות לחישוב אחד
            if self._stats is None or time.monotonic() >= self._stats_expire:
                self._stats = await asyncio.to_thread(self._count_usage)
                self._stats_expire = time.monotonic() + STATS_TTL_S
            return self._stats

    def _count_usage(self) -> dict:
        hidden = self._hidden_lecturer_id
        hidden_courses = [
            c["id"] for c in (self._repo.get_records("courses", equals(lecturer_id=hidden)) if hidden else [])
        ]
        sessions = [s for s in self._repo.get_records("sessions") if s.get("lecturer_id") != hidden]
        speeds = [
            s["checkin_seconds"] for s in sessions
            if s.get("status") == SessionStatus.CLOSED.value and s.get("checkin_seconds")
        ]
        # מאומת: כל רישום, מלבד מי שנכשל באתגר החי או לא ענה לו
        rejected = {"verification_level": VerificationLevel.FLAGGED_UNVERIFIED.value}
        checkins = self._count_without("attendance", hidden_courses)
        return {
            "total_lecturers": self._repo.count_records("lecturers")
            - bool(hidden and self._repo.get_record("lecturers", hidden)),
            "active_lecturers": len({s.get("lecturer_id") for s in sessions}),
            "total_courses": self._repo.count_records("courses") - len(hidden_courses),
            "total_sessions": len(sessions),
            "total_checkins": checkins,
            "verified_checkins": checkins - self._count_without("attendance", hidden_courses, **rejected),
            "avg_checkin_seconds": round(sum(speeds) / len(speeds), 1) if speeds else None,
        }

    def _count_without(self, collection: str, hidden_courses: list[str], **conditions: str) -> int:
        total = self._repo.count_records(collection, equals(**conditions))
        return total - sum(
            self._repo.count_records(collection, equals(course_id=course_id, **conditions))
            for course_id in hidden_courses
        )
