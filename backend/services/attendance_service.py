import asyncio
import hashlib
import hmac
import logging
import secrets
import string
from pathlib import Path

from interfaces.repository import IDataRepository
from interfaces.strategies import IExportStrategy, IHeadcountStrategy, ISuspicionStrategy
from models.anti_cheat import RequestOrigin
from models.domain import (
    AttendanceRecord, ClassSession, Course, Enrollment, SessionStatus, VerificationLevel,
)
from models.engagement import CUSTOM_POLL, FEEDBACK_WINDOW_S, MARKABLE_POLLS, POLL_TEMPLATES
from models.exceptions import (
    ConflictError, ExternalServiceError, InvalidCredentialsError, ResourceNotFoundError,
    SessionClosedError, ValidationError,
)
from repositories.query import equals, new_record_id, stable_record_id
from services.anti_cheat_service import AntiCheatService
from services.live_session import LiveSession, checkin_seconds, utc_now
from services.realtime_hub import RealtimeHub
from services.write_queue import WriteQueue

logger = logging.getLogger(__name__)

LEVEL_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "NONE": 3}
# בלי 0/O ו-1/I, שנראים זהים מהשורה האחרונה בכיתה
CODE_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1I")
CODE_LENGTH = 6
CODE_ATTEMPTS = 10
MAX_LIVE_SESSIONS = 200
MAX_TITLE_LENGTH = 200
MAX_NAME_LENGTH = 100
MAX_MESSAGE_LENGTH = 2000
MAX_POLL_OPTIONS = 10


class AuditResult:
    """תוצאת בקרת הנוכחות: דוח כיתתי + רשימת דרגות חשד לכל סטודנט."""

    def __init__(self, report, students: list[dict]):
        self.report = report
        self.students = students

    def to_dict(self) -> dict:
        data = self.report.to_dict()
        data["students"] = self.students
        return data


class AttendanceService:
    """
    ניהול שיעור חי: רישום נוכחות, שאלות, סקרים, בקרה וייצוא.

    הרישום מתבצע בזיכרון (LiveSession) והכתיבה למסד הנתונים נדחית ל-WriteQueue,
    ולכן תשובת הסטודנט אינה תלויה במהירות מסד הנתונים. הבדיקות בתוך ה-lock אינן ממתינות לדבר.
    """

    def __init__(
        self,
        repo: IDataRepository,
        writes: WriteQueue,
        hub: RealtimeHub,
        headcount_strategy: IHeadcountStrategy,
        suspicion_strategy: ISuspicionStrategy,
        export_strategies: dict[str, IExportStrategy],
        anti_cheat: AntiCheatService,
        device_secret: str,
        uploads_dir: Path,
    ):
        self.repo = repo
        self.writes = writes
        self.hub = hub
        self.headcount_strategy = headcount_strategy
        self.suspicion_strategy = suspicion_strategy
        self.export_strategies = export_strategies
        self.anti_cheat = anti_cheat
        self._device_secret = device_secret.encode("utf-8")
        self._uploads_dir = uploads_dir
        self._live: dict[str, LiveSession] = {}
        self._loading: dict[str, asyncio.Task] = {}
        self._open_lock = asyncio.Lock()

    # ==========================================
    # מחזור חיים של שיעור
    # ==========================================
    async def open_session(self, course: Course, title: str) -> ClassSession:
        title = (title or "").strip()
        if not title or len(title) > MAX_TITLE_LENGTH:
            raise ValidationError("יש להזין שם לשיעור.")

        async with self._open_lock:  # מונע משני שיעורים שנפתחים יחד לקבל אותו קוד
            session = ClassSession(
                id=new_record_id(),
                title=title,
                class_code=await asyncio.to_thread(self._unused_class_code),
                status=SessionStatus.OPEN.value,
                course_id=course.id,
                lecturer_id=course.lecturer_id,
                opened_at=utc_now(),
            )
            # הרשימה נטענת כבר עכשיו, כדי שהסטודנט הראשון לא ימתין לה
            live = LiveSession(session, course, await asyncio.to_thread(self._load_roster, course.id))
            live.device_history = await asyncio.to_thread(self._load_device_history, course.id, session.id)
            # נכנס לזיכרון לפני מסד הנתונים, כדי שלעולם לא יהיו שני עותקים חיים של אותו שיעור
            self._remember(live)
            try:
                await asyncio.to_thread(self.repo.create_record, "sessions", session.to_dict())
            except BaseException:
                self._live.pop(session.id, None)
                raise
        return session

    async def close_session(self, session_id: str, final_headcount: int | None = None) -> dict:
        live = await self.live(session_id)
        async with live.lock:
            if not live.session.is_open:
                return self._closed_summary(live)
            # מרגע זה אין רישומים חדשים, ולכן ה-flush מכסה את כולם
            live.session.status = SessionStatus.CLOSED.value
            self._close_active_poll(live)
            self.anti_cheat.refresh(live)
            confusion = live.confusion.summary(self.anti_cheat.clock(), len(live.records))

        if final_headcount is None:
            # סגירה בלי מספר אינה מבטלת ספירה שכבר נעשתה מהתמונה
            final_headcount = live.session.ai_headcount or len(live.records)
        changes = {
            "status": SessionStatus.CLOSED.value,
            "final_headcount": final_headcount,
            "closed_at": utc_now(),
            "confusion_timeline": confusion,
            "checkin_seconds": checkin_seconds(list(live.records.values())),
        }
        try:
            await self.writes.flush()
            await asyncio.to_thread(self.repo.update_record, "sessions", session_id, changes)
        except BaseException:
            live.session.status = SessionStatus.OPEN.value  # המרצה יוכל לנסות לסגור שוב
            raise
        for name, value in changes.items():
            setattr(live.session, name, value)
        await self.headcount_changed(session_id)

        self.hub.publish(self.hub.lecturer_channel(session_id), {"type": "session_closed"})
        self.hub.publish(self.hub.student_channel(session_id), {"type": "session_closed"})
        self.hub.publish(
            self.hub.student_channel(session_id), {"type": "session_closed_feedback", "closes_in_s": FEEDBACK_WINDOW_S}
        )
        return self._closed_summary(live)

    def _closed_summary(self, live: LiveSession) -> dict:
        return {
            **live.session.to_dict(),
            "metrics": live.metrics(),
            "unsaved_records": self.writes.rejected_count(live.session.id),
        }

    def list_sessions(self, course_id: str) -> list[ClassSession]:
        records = self.repo.get_records("sessions", equals(course_id=course_id), "-opened_at")
        return [ClassSession.from_record(r) for r in records]

    async def public_session(self, session_id: str = "", course_id: str = "") -> dict | None:
        """פרטי שיעור לסטודנט לא מזוהה: לפי שיעור, או השיעור הפתוח האחרון בקורס. ללא הקוד הכיתתי."""
        if not session_id:
            open_sessions = await asyncio.to_thread(
                self.repo.get_records, "sessions",
                equals(course_id=course_id, status=SessionStatus.OPEN.value), "-opened_at",
            )
            if not open_sessions:
                return None
            session_id = open_sessions[0]["id"]
        live = await self.live(session_id)
        return {**live.session.to_public_dict(), "course_name": live.course.name}

    async def shutdown(self) -> None:
        await self.writes.stop()

    def _unused_class_code(self) -> str:
        for _ in range(CODE_ATTEMPTS):
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            if not self.repo.get_records("sessions", equals(class_code=code, status=SessionStatus.OPEN.value)):
                return code
        raise ExternalServiceError("לא ניתן להקצות קוד כיתתי. נסה שוב.")

    # ==========================================
    # המצב החי
    # ==========================================
    async def live(self, session_id: str) -> LiveSession:
        """מחזיר את מצב השיעור. אחרי הפעלה מחדש הוא נטען ממסד הנתונים פעם אחת, גם אם 60 סטודנטים מבקשים יחד."""
        live = self._live.get(session_id)
        if live:
            return live
        task = self._loading.get(session_id)
        if task is None:
            task = asyncio.create_task(self._hydrate(session_id))
            self._loading[session_id] = task
            task.add_done_callback(lambda _: self._loading.pop(session_id, None))
        return await asyncio.shield(task)

    async def _hydrate(self, session_id: str) -> LiveSession:
        live = await asyncio.to_thread(self._load, session_id)
        # ייתכן שהשיעור נכנס לזיכרון בזמן הטעינה, ואז הגרסה שבזיכרון היא העדכנית
        return self._live.get(session_id) or self._remember(live)

    def _load(self, session_id: str) -> LiveSession:
        record = self.repo.get_record("sessions", session_id)
        course = self.repo.get_record("courses", record.get("course_id", "")) if record else None
        if not course:
            raise ResourceNotFoundError("השיעור לא נמצא.")

        in_session = equals(session_id=session_id)
        live = LiveSession(
            ClassSession.from_record(record),
            Course.from_record(course),
            self._load_roster(course["id"]),
            [AttendanceRecord.from_record(r) for r in self.repo.get_records("attendance", in_session)],
        )
        live.messages = [_message_view(m) for m in self.repo.get_records("messages", in_session, "created")]
        for vote in self.repo.get_records("poll_votes", in_session):
            live.votes.setdefault(vote["poll_id"], {})[vote["student_id"]] = _vote_view(vote)
        for poll in self.repo.get_records("polls", in_session, "created"):
            live.polls[poll["id"]] = _poll_state(poll, live.session.is_open)
        live.exit_tickets = {t["voter_hash"]: ticket_view(t) for t in self.repo.get_records("exit_tickets", in_session)}
        live.device_history = self._load_device_history(course["id"], session_id)
        live.challenges = [
            history_view(c) for c in self.repo.get_records("challenges", in_session, "started_at")
            if c["status"] == "resolved"  # אתגר שנקטע בהפעלה מחדש לא הושלם, ואינו נזקף לחובת איש
        ]
        return live

    def _load_device_history(self, course_id: str, current_session_id: str) -> dict[str, set[str]]:
        history: dict[str, set[str]] = {}
        for record in self.repo.get_records("attendance", equals(course_id=course_id)):
            if record.get("device_hash") and record["session_id"] != current_session_id:
                history.setdefault(record["student_id"], set()).add(record["device_hash"])
        return history

    def _load_roster(self, course_id: str) -> list[Enrollment]:
        return [Enrollment.from_record(r) for r in self.repo.get_records("enrollments", equals(course_id=course_id))]

    def _remember(self, live: LiveSession) -> LiveSession:
        self._live[live.session.id] = live
        if len(self._live) > MAX_LIVE_SESSIONS and self.writes.pending == 0:
            # רק שיעור סגור שכל כתיבותיו נשמרו יכול לצאת מהזיכרון
            closed = next((sid for sid, item in self._live.items() if not item.session.is_open), None)
            if closed and closed != live.session.id:
                del self._live[closed]
        return live

    def _live_in_course(self, course_id: str) -> list[LiveSession]:
        return [live for live in self._live.values() if live.course.id == course_id]

    def refresh_course(self, course: Course) -> None:
        for live in self._live_in_course(course.id):
            live.course = course

    def refresh_roster(self, course_id: str, roster: list[Enrollment]) -> None:
        for live in self._live_in_course(course_id):
            live.merge_roster(roster)

    def forget_course(self, course_id: str) -> None:
        for live in self._live_in_course(course_id):
            del self._live[live.session.id]

    # ==========================================
    # רישום נוכחות
    # ==========================================
    async def student_names(self, session_id: str, class_code: str) -> list[str]:
        live = await self.live(session_id)
        self._require_open_with_code(live, class_code)
        return live.display_names()

    async def scan_qr(self, session_id: str, class_code: str, rolling_token: str, device: str) -> str:
        """מחליף את הטוקן שבקוד ה-QR בכרטיס סריקה למכשיר הזה. ריק אם הקוד כבר התחלף."""
        live = await self.live(session_id)
        self._require_open_with_code(live, class_code)
        return self.anti_cheat.exchange_token(live, rolling_token, self._hash_device(live.course, device))

    async def check_in(
        self,
        session_id: str,
        class_code: str,
        student_name: str = "",
        student_id: str = "",
        device_id: str = "",
        device_fingerprint: str = "",
        rolling_token: str = "",
        scan_ticket: str = "",
        origin: RequestOrigin | None = None,
    ) -> tuple[bool, AttendanceRecord]:
        """
        רישום אידמפוטנטי. מחזיר (האם נרשם עכשיו, הרשומה): לחיצה כפולה או ניסיון חוזר
        מהטלפון מקבלים את הרשומה הקיימת, גם אם קוד ה-QR כבר התחלף מאז.
        """
        live = await self.live(session_id)
        # טביעת האצבע זהה גם בגלישה פרטית. המזהה האקראי הוא גיבוי לדפדפן שלא שלח אותה
        device_hash = self._hash_device(live.course, device_fingerprint or device_id)
        async with live.lock:
            self._require_open_with_code(live, class_code)
            student = live.find_student(student_id, student_name)
            existing = live.records.get(student.id) if student else None
            if existing:
                return False, existing
            facts = self.anti_cheat.admit(live, rolling_token, scan_ticket, device_hash, origin)
            student = student or self._self_enroll(live, student_name)
            record = self._add_record(live, student, VerificationLevel.REGISTERED, device_hash, facts.to_dict())
        return True, record

    def is_same_device(self, live: LiveSession, record: AttendanceRecord, device: str) -> bool:
        return bool(record.device_hash) and hmac.compare_digest(
            record.device_hash, self._hash_device(live.course, device)
        )

    async def manual_override(self, session_id: str, student_id: str) -> AttendanceRecord:
        live = await self.live(session_id)
        async with live.lock:
            student = live.roster.get(student_id)
            if not student:
                raise ResourceNotFoundError("הסטודנט אינו ברשימת הקורס.")
            return live.records.get(student_id) or self._add_record(
                live, student, VerificationLevel.MANUAL_OVERRIDE
            )

    async def attendance_view(self, session_id: str) -> dict:
        live = await self.live(session_id)
        rows = [live.attendance_row(student_id) for student_id in live.roster]
        rows.sort(key=lambda row: row["student_name"])
        latest_poll = next(reversed(live.polls), None)
        return {
            "session": live.session.to_dict(),
            "metrics": live.metrics(),
            "students": rows,
            "messages": live.messages,
            "poll": live.poll_report(latest_poll) if latest_poll else None,
            "rolling_qr": self.anti_cheat.rolling_token(live),
        }

    @staticmethod
    def _require_open_with_code(live: LiveSession, class_code: str) -> None:
        if not live.session.is_open:
            raise SessionClosedError("רישום הנוכחות סגור כעת.")
        given = (class_code or "").strip().upper().encode("utf-8")
        if not hmac.compare_digest(given, live.session.class_code.encode("utf-8")):
            raise InvalidCredentialsError("הקוד הכיתתי שגוי.")

    def _self_enroll(self, live: LiveSession, student_name: str) -> Enrollment:
        name = " ".join((student_name or "").split())
        if not live.course.open_enrollment:
            raise ResourceNotFoundError("השם לא נמצא ברשימת הקורס. יש לבחור שם מהרשימה.")
        if not 2 <= len(name) <= MAX_NAME_LENGTH:
            raise ValidationError("יש להזין שם מלא.")
        student = Enrollment(id=new_record_id(), course_id=live.course.id, student_name=name)
        # שיעורים אחרים של אותו קורס שפתוחים כרגע צריכים להכיר את הסטודנט החדש
        self.refresh_roster(live.course.id, [student])
        self.writes.create("enrollments", student.id, student.to_dict(), scope=live.session.id)
        return student

    def _add_record(
        self,
        live: LiveSession,
        student: Enrollment,
        level: VerificationLevel,
        device_hash: str = "",
        facts: dict | None = None,
    ) -> AttendanceRecord:
        record = AttendanceRecord(
            # מזהה קבוע לכל (שיעור, סטודנט): גם מסד הנתונים עצמו לא יקבל רישום כפול
            id=stable_record_id("attendance", live.session.id, student.id),
            session_id=live.session.id,
            course_id=live.course.id,
            student_id=student.id,
            student_name=student.student_name,
            status="PRESENT",
            verification_level=level.value,
            device_hash=device_hash,
            checked_in_at=utc_now(),
            checkin_facts=facts or {},
        )
        live.records[student.id] = record
        self.anti_cheat.refresh(live, unsaved=record)
        self.writes.create("attendance", record.id, record.to_dict(), scope=live.session.id)
        self._publish_attendance(live, record)
        return record

    def _publish_attendance(self, live: LiveSession, record: AttendanceRecord) -> None:
        self.hub.publish(self.hub.lecturer_channel(live.session.id), live.attendance_event(record))

    def _hash_device(self, course: Course, device_id: str) -> str:
        """מזהה המכשיר הגולמי לא נשמר לעולם. במצב פרטיות הגיבוב שונה בכל קורס, ואי אפשר לעקוב בין קורסים."""
        if not device_id:
            return ""
        scope = course.id if course.privacy_hash_devices else "all-courses"
        return hmac.new(self._device_secret, f"{scope}:{device_id}".encode("utf-8"), hashlib.sha256).hexdigest()

    # ==========================================
    # שאלות וסקרים
    # ==========================================
    async def send_message(self, session_id: str, student_id: str, text: str) -> None:
        text = (text or "").strip()
        if not text or len(text) > MAX_MESSAGE_LENGTH:
            raise ValidationError(f"יש להזין שאלה באורך של עד {MAX_MESSAGE_LENGTH} תווים.")
        live = await self.live(session_id)
        async with live.lock:
            record = self._require_checked_in(live, student_id)
            message = {
                "id": new_record_id(),
                "session_id": session_id,
                "course_id": live.course.id,
                "student_id": student_id,
                "student_name": record.student_name,
                "text": text,
                "status": "pending",
            }
            live.messages.append(_message_view(message))
            self.writes.create("messages", message["id"], message, scope=session_id)
            self.hub.publish(
                self.hub.lecturer_channel(session_id), {"type": "message", "message": live.messages[-1]}
            )
            self._mark_active(live, record)

    async def create_quick_poll(self, session_id: str, template_id: str) -> dict:
        template = POLL_TEMPLATES.get(template_id)
        if template is None:
            raise ValidationError("תבנית הסקר אינה מוכרת.")
        return await self.create_poll(
            session_id, template.question, list(template.options), template.id, template.correct_answer
        )

    async def create_poll(
        self, session_id: str, question: str, options: list[str], kind: str = CUSTOM_POLL, correct_answer: str = ""
    ) -> dict:
        """פותח סקר ודוחף אותו מיד לכל הטלפונים. סקר קודם שעדיין פתוח נסגר."""
        question = (question or "").strip()
        options = list(dict.fromkeys(o.strip() for o in options if o.strip()))
        if not question or not 2 <= len(options) <= MAX_POLL_OPTIONS:
            raise ValidationError(f"יש להזין שאלה, ובין 2 ל-{MAX_POLL_OPTIONS} אפשרויות שונות.")
        live = await self.live(session_id)
        async with live.lock:
            if not live.session.is_open:
                raise SessionClosedError("השיעור הסתיים, ולא ניתן לפתוח בו סקר.")
            self._close_active_poll(live)
            poll = {
                "id": new_record_id(),
                "session_id": session_id,
                "question": question,
                "options": options,
                "status": "active",
                "kind": kind,
                "correct_answer": correct_answer,
                "opened_at": utc_now(),
            }
            live.polls[poll["id"]] = poll
            self.writes.create("polls", poll["id"], {**poll, "course_id": live.course.id}, scope=session_id)
            report = live.poll_report(poll["id"])
            self.hub.publish(self.hub.student_channel(session_id), {"type": "poll_opened", "poll": live.active_poll})
            self.hub.publish(self.hub.lecturer_channel(session_id), {"type": "poll_opened", "poll": report})
        return report

    async def close_poll(self, session_id: str, poll_id: str, correct_answer: str = "") -> dict:
        """סוגר סקר, ואפשר גם לסמן את התשובה הנכונה. פעולה חוזרת אינה מזיקה."""
        live = await self.live(session_id)
        async with live.lock:
            poll = live.polls.get(poll_id)
            if poll is None:
                raise ResourceNotFoundError("הסקר לא נמצא.")
            if correct_answer:
                if poll["kind"] not in MARKABLE_POLLS or correct_answer not in poll["options"]:
                    raise ValidationError("לא ניתן לסמן את התשובה הזו כנכונה.")
                poll["correct_answer"] = correct_answer
                self.writes.update("polls", poll_id, {"correct_answer": correct_answer}, scope=session_id)
            if poll["status"] == "active":
                self._close_active_poll(live)
            elif correct_answer:
                self._publish_poll_closed(live, poll_id)
            return live.poll_report(poll_id)

    def _close_active_poll(self, live: LiveSession) -> None:
        active = live.active_poll
        if active is None:
            return
        live.polls[active["id"]]["status"] = "closed"
        self.writes.update("polls", active["id"], {"status": "closed"}, scope=live.session.id)
        self.hub.publish(self.hub.student_channel(live.session.id), {"type": "poll_closed", "poll_id": active["id"]})
        self._publish_poll_closed(live, active["id"])

    def _publish_poll_closed(self, live: LiveSession, poll_id: str) -> None:
        self.hub.publish(
            self.hub.lecturer_channel(live.session.id), {"type": "poll_closed", "poll": live.poll_report(poll_id)}
        )

    async def active_poll(self, session_id: str) -> dict | None:
        return (await self.live(session_id)).active_poll

    async def vote(self, session_id: str, poll_id: str, student_id: str, answer: str) -> bool:
        """מחזיר False אם הסטודנט כבר הצביע. ההצבעה הראשונה נשארת."""
        live = await self.live(session_id)
        async with live.lock:
            record = self._require_checked_in(live, student_id)
            poll = live.active_poll
            if not poll or poll["id"] != poll_id:
                raise ConflictError("הסקר כבר אינו פעיל.")
            if answer not in poll["options"]:
                raise ValidationError("התשובה אינה אחת מאפשרויות הסקר.")
            votes = live.votes.setdefault(poll_id, {})
            if student_id in votes:
                return False
            vote = {
                "poll_id": poll_id,
                "session_id": session_id,
                "course_id": live.course.id,
                "student_id": student_id,
                "student_name": record.student_name,
                "answer": answer,
            }
            votes[student_id] = _vote_view(vote)
            self.writes.create(
                "poll_votes", stable_record_id("poll_votes", poll_id, student_id), vote, scope=session_id
            )
            report = live.poll_report(poll_id)
            self.hub.publish(self.hub.lecturer_channel(session_id), {"type": "poll_updated", "poll": report})
            # הסטודנטים רואים רק כמה ענו: התפלגות גלויה הייתה משפיעה על מי שעוד לא הצביע
            self.hub.publish(
                self.hub.student_channel(session_id),
                {"type": "poll_updated", "poll_id": poll_id, "total": report["total"]},
            )
            self._mark_active(live, record)
        return True

    async def poll_results(self, session_id: str, poll_id: str) -> list[dict]:
        return list((await self.live(session_id)).votes.get(poll_id, {}).values())

    async def session_id_of_poll(self, poll_id: str) -> str:
        for live in self._live.values():
            if poll_id in live.polls:
                return live.session.id
        poll = await asyncio.to_thread(self.repo.get_record, "polls", poll_id)
        if not poll:
            raise ResourceNotFoundError("הסקר לא נמצא.")
        return poll.get("session_id", "")

    async def require_checked_in(self, session_id: str, student_id: str) -> LiveSession:
        live = await self.live(session_id)
        self._require_checked_in(live, student_id)
        return live

    @staticmethod
    def _require_checked_in(live: LiveSession, student_id: str) -> AttendanceRecord:
        record = live.records.get(student_id)
        if not record:
            raise ConflictError("יש להירשם לנוכחות בשיעור הזה קודם.")
        return record

    def _mark_active(self, live: LiveSession, record: AttendanceRecord) -> None:
        if record.verification_level == VerificationLevel.REGISTERED.value:
            record.verification_level = VerificationLevel.VERIFIED_ACTIVE.value
            self.writes.update(
                "attendance", record.id, {"verification_level": record.verification_level}, scope=live.session.id
            )
            self._publish_attendance(live, record)
        if self.anti_cheat.refresh(live):  # השתתפות מחזירה אמון
            self.anti_cheat.publish_trust_panel(live)

    # ==========================================
    # בקרת נוכחות: ספירת ראשים מתמונה + דרגות חשד
    # ==========================================
    def save_photo(self, session_id: str, image_bytes: bytes) -> None:
        self._uploads_dir.mkdir(parents=True, exist_ok=True)
        (self._uploads_dir / f"{session_id}.jpg").write_bytes(image_bytes)

    def delete_photos(self, session_ids: list[str]) -> None:
        for session_id in session_ids:
            (self._uploads_dir / f"{session_id}.jpg").unlink(missing_ok=True)

    def audit_headcount(self, live: LiveSession, image_bytes: bytes, mime_type: str) -> AuditResult:
        """פעולה חוסמת (קריאה ל-AI). יש להריץ בתהליכון רקע ולא ב-event loop."""
        ai_count = self.headcount_strategy.count_heads(image_bytes, mime_type)
        records = list(live.records.values())
        activity = {r.student_id: live.activity_of(r.student_id) for r in records}
        active_ids = {sid for sid, act in activity.items() if act["polls"] + act["questions"] > 0}

        report = self.suspicion_strategy.calculate(len(records), ai_count, len(active_ids))
        self.repo.update_record("sessions", live.session.id, {"ai_headcount": ai_count})
        live.session.ai_headcount = ai_count

        students = []
        for record in records:
            is_active = record.student_id in active_ids
            if record.verification_level == VerificationLevel.MANUAL_OVERRIDE.value:
                level, explanation = "NONE", "סומן ידנית על ידי המרצה."
            else:
                level_enum, explanation = self.suspicion_strategy.classify_student(
                    is_active, report.delta, ai_count
                )
                level = level_enum.value
            students.append({
                "student_id": record.student_id,
                "student_name": record.student_name,
                "polls_answered": activity[record.student_id]["polls"],
                "questions_sent": activity[record.student_id]["questions"],
                "is_active": is_active,
                "level": level,
                "explanation": explanation,
            })

        students.sort(key=lambda s: (LEVEL_ORDER.get(s["level"], 9), s["student_name"]))
        return AuditResult(report, students)

    async def set_headcount(self, session_id: str, count: int) -> None:
        """ספירה ידנית בזמן השיעור, למשל כשאין תמונה. נכנסת למצב בקרה אם נרשמו יותר."""
        live = await self.live(session_id)
        if not live.session.is_open:
            raise SessionClosedError("השיעור הסתיים.")
        changes = {"ai_headcount": count, "final_headcount": count}
        await asyncio.to_thread(self.repo.update_record, "sessions", session_id, changes)
        for name, value in changes.items():
            setattr(live.session, name, value)
        await self.headcount_changed(session_id)

    async def headcount_changed(self, session_id: str) -> None:
        """הספירה עודכנה: אם נרשמו יותר מהנוכחים, השיעור נכנס למצב בקרה והמרצה מקבל התראה."""
        live = await self.live(session_id)
        async with live.lock:
            self.anti_cheat.refresh(live)

    # ==========================================
    # ייצוא
    # ==========================================
    async def export_attendance(self, session_id: str, export_format: str) -> tuple[bytes, str, str]:
        strategy = self.export_strategies.get(export_format)
        if not strategy:
            raise ValidationError(f"פורמט ייצוא לא נתמך. האפשרויות: {', '.join(self.export_strategies)}.")
        live = await self.live(session_id)
        content = await asyncio.to_thread(
            strategy.export, list(live.roster.values()), list(live.records.values()), session_id
        )
        safe_title = "".join(c for c in live.session.title if c.isalnum() or c in " -_").strip() or "שיעור"
        return content, strategy.media_type, f"נוכחות_{safe_title}.{strategy.file_extension}"


# ---------- המרות לתצוגה ----------
def _message_view(message: dict) -> dict:
    return {k: message.get(k, "") for k in ("id", "student_id", "student_name", "text")}


def _vote_view(vote: dict) -> dict:
    return {k: vote.get(k, "") for k in ("student_id", "student_name", "answer")}


def ticket_view(ticket: dict) -> dict:
    """משוב בלי voter_hash, כדי שלא יוכל להישלח למרצה בטעות."""
    return {
        "clarity_rating": ticket["clarity_rating"],
        "pace_rating": ticket["pace_rating"],
        "tags": ticket.get("tags") or [],
        "comment": ticket.get("comment") or "",
    }


def history_view(challenge: dict) -> dict:
    """אתגר שהסתיים, בלי השדות הפנימיים של מסד הנתונים."""
    return {
        k: challenge[k] for k in ("id", "target", "target_mode", "duration_seconds", "started_at", "results")
    }


def _poll_state(poll: dict, session_is_open: bool) -> dict:
    """סקר ממסד הנתונים. לסקרים ישנים אין סוג ושעת פתיחה, ובשיעור סגור אין סקר פתוח."""
    return {
        **{k: poll[k] for k in ("id", "session_id", "question", "options")},
        "status": poll["status"] if session_is_open else "closed",
        "kind": poll.get("kind") or CUSTOM_POLL,
        "correct_answer": poll.get("correct_answer") or "",
        "opened_at": poll.get("opened_at") or "",
    }
