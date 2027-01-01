import asyncio
import hashlib
import hmac
import logging
from collections import Counter

from interfaces.repository import IDataRepository
from interfaces.strategies import IBriefStrategy
from models.domain import ClassSession
from models.engagement import FEEDBACK_TAGS, FEEDBACK_WINDOW_S, MAX_COMMENT_LENGTH, PACE_RATINGS
from models.exceptions import ExternalServiceError, SessionClosedError, ValidationError
from repositories.query import stable_record_id
from services.attendance_service import AttendanceService, ticket_view
from services.live_session import LiveSession, format_time, parse_time
from services.realtime_hub import RealtimeHub
from services.write_queue import WriteQueue

logger = logging.getLogger(__name__)

AI_TIMEOUT_S = 25  # המרצה מחכה מול המסך, ואחרי הזמן הזה מקבל את התדריך הקבוע


class FeedbackService:
    """
    משוב אנונימי בסוף שיעור, ותדריך לקראת השיעור הבא.

    הסטודנט מזוהה רק כדי למנוע משוב כפול, דרך גיבוב חתום בסוד של השרת: גם מי שרואה את
    מסד הנתונים ואת רשימת הסטודנטים אינו יכול לשייך משוב לאדם בלי הסוד.
    """

    def __init__(
        self,
        repo: IDataRepository,
        attendance: AttendanceService,
        writes: WriteQueue,
        hub: RealtimeHub,
        ai_brief: IBriefStrategy,
        fallback_brief: IBriefStrategy,
        secret: str,
        clock,
    ):
        self._repo = repo
        self._attendance = attendance
        self._writes = writes
        self._hub = hub
        self._ai_brief = ai_brief
        self._fallback_brief = fallback_brief
        self._secret = secret.encode("utf-8")
        self._clock = clock
        self._brief_lock = asyncio.Lock()

    # ==========================================
    # כרטיס יציאה
    # ==========================================
    async def submit(
        self, session_id: str, student_id: str, clarity_rating: int, pace_rating: str, tags: list[str], comment: str
    ) -> bool:
        """מחזיר False אם הסטודנט כבר שלח משוב. המשוב הראשון נשאר."""
        comment = (comment or "").strip()
        tags = list(dict.fromkeys(tags))
        if not 1 <= clarity_rating <= 5 or pace_rating not in PACE_RATINGS or not set(tags) <= set(FEEDBACK_TAGS):
            raise ValidationError("המשוב אינו תקין.")
        if len(comment) > MAX_COMMENT_LENGTH:
            raise ValidationError(f"ההערה ארוכה מדי. אפשר לכתוב עד {MAX_COMMENT_LENGTH} תווים.")

        live = await self._attendance.require_checked_in(session_id, student_id)
        voter_hash = self._voter_hash(session_id, student_id)
        async with live.lock:
            if voter_hash in live.exit_tickets:
                return False
            if not self._seconds_left(live):
                raise SessionClosedError("הזמן לשליחת משוב על השיעור הזה הסתיים.")
            ticket = {"clarity_rating": clarity_rating, "pace_rating": pace_rating, "tags": tags, "comment": comment}
            live.exit_tickets[voter_hash] = ticket_view(ticket)
            self._writes.create("exit_tickets", stable_record_id("exit_tickets", voter_hash), {
                **ticket, "session_id": session_id, "course_id": live.course.id, "voter_hash": voter_hash,
            }, scope=session_id)
            self._hub.publish(
                self._hub.lecturer_channel(session_id), {"type": "feedback_updated", "count": len(live.exit_tickets)}
            )
        return True

    def invitation(self, live: LiveSession, student_id: str) -> dict | None:
        """לטלפון שהתחבר מחדש אחרי סגירת השיעור ועדיין לא שלח משוב."""
        left = self._seconds_left(live)
        if live.session.is_open or not left or self._voter_hash(live.session.id, student_id) in live.exit_tickets:
            return None
        return {"type": "session_closed_feedback", "closes_in_s": left}

    def _seconds_left(self, live: LiveSession) -> int:
        if live.session.is_open or not live.session.closed_at:  # בלי closed_at: הסגירה עדיין נשמרת
            return FEEDBACK_WINDOW_S
        return max(0, int(parse_time(live.session.closed_at).timestamp() + FEEDBACK_WINDOW_S - self._clock()))

    def _voter_hash(self, session_id: str, student_id: str) -> str:
        message = f"exit-ticket:{session_id}:{student_id}".encode("utf-8")
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    # ==========================================
    # סיכום למרצה
    # ==========================================
    async def summary(self, session_id: str) -> dict:
        live = await self._attendance.live(session_id)
        # הסדר לפי הגיבוב ולא לפי זמן השליחה, שהיה יכול לרמוז מי כתב
        tickets = [live.exit_tickets[voter_hash] for voter_hash in sorted(live.exit_tickets)]
        clarity = Counter(t["clarity_rating"] for t in tickets)
        pace = Counter(t["pace_rating"] for t in tickets)
        tags = Counter(tag for t in tickets for tag in t["tags"])
        polls = [self._poll_line(live.poll_report(poll_id)) for poll_id in live.polls]
        scored = [p["accuracy_percent"] for p in polls if p["accuracy_percent"] is not None]
        confusion = (
            live.confusion.summary(self._clock(), len(live.records)) if live.session.is_open
            else live.session.confusion_timeline
        )
        return {
            "session_id": session_id,
            "ticket_count": len(tickets),
            "present_count": len(live.records),
            "average_clarity": _average([t["clarity_rating"] for t in tickets]),
            "clarity_distribution": {str(rating): clarity[rating] for rating in range(1, 6)},
            "pace_distribution": {rating: pace[rating] for rating in PACE_RATINGS},
            "tag_counts": sorted(
                ({"tag": tag, "count": tags[tag]} for tag in FEEDBACK_TAGS), key=lambda t: -t["count"]
            ),
            "comments": [t["comment"] for t in tickets if t["comment"]],
            "polls": polls,
            "average_poll_accuracy": _average(scored),
            "confusion_peaks": confusion.get("peaks", []),
        }

    @staticmethod
    def _poll_line(report: dict) -> dict:
        return {k: report[k] for k in (
            "id", "question", "kind", "minute", "total", "results", "correct_answer", "accuracy_percent",
        )}

    # ==========================================
    # תדריך לשיעור הבא
    # ==========================================
    async def generate_brief(self, session: ClassSession, use_ai: bool = True) -> dict:
        evidence = await self.summary(session.id)
        content, source = await self._compose(evidence, use_ai)
        brief = {**content, "source": source, "generated_at": format_time(self._clock())}
        async with self._brief_lock:  # שתי לחיצות יחד לא ינסו ליצור את אותה רשומה
            await asyncio.to_thread(self._save_brief, session, brief)
        return brief

    async def stored_brief(self, session_id: str) -> dict | None:
        record = await asyncio.to_thread(self._repo.get_record, "session_briefs", _brief_id(session_id))
        return record["content"] if record else None

    async def _compose(self, evidence: dict, use_ai: bool) -> tuple[dict, str]:
        if not use_ai:
            return self._fallback_brief.generate(evidence), self._fallback_brief.source
        try:
            content = await asyncio.wait_for(asyncio.to_thread(self._ai_brief.generate, evidence), AI_TIMEOUT_S)
            return content, self._ai_brief.source
        except (ExternalServiceError, asyncio.TimeoutError) as exc:
            logger.info("Using the rule-based brief: %s", exc or "the AI service timed out")
            return self._fallback_brief.generate(evidence), self._fallback_brief.source

    def _save_brief(self, session: ClassSession, brief: dict) -> None:
        record_id = _brief_id(session.id)
        if self._repo.get_record("session_briefs", record_id):
            self._repo.update_record("session_briefs", record_id, {"content": brief})
        else:
            self._repo.create_record("session_briefs", {
                "id": record_id, "session_id": session.id, "course_id": session.course_id, "content": brief,
            })


def _brief_id(session_id: str) -> str:
    return stable_record_id("session_briefs", session_id)


def _average(values: list) -> float | None:
    return round(sum(values) / len(values), 1) if values else None
