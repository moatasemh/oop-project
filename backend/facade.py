import asyncio
import os
import re
import threading
from contextlib import contextmanager

from interfaces.security import IStudentPassSigner
from models.anti_cheat import RequestOrigin
from models.domain import ClassSession, Course, Lecturer
from models.exceptions import ResourceNotFoundError, ValidationError
from services.analytics_service import AnalyticsService
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService
from services.auth_service import AuthService
from services.challenge_service import ChallengeService
from services.confusion_pulse_service import ConfusionPulseService
from services.course_service import CourseService
from services.csv_utils import decode_csv
from services.feedback_service import FeedbackService
from services.insights_service import InsightsService
from services.job_store import JobStore
from services.realtime_hub import RealtimeHub
from services.repo_comparison_service import RepoComparisonService
from services.sandbox_service import SandboxService
from services.session_pulse import SessionPulse
from services.student_presence import StudentPresenceService

AUDIT_PUBLISH_TIMEOUT_S = 10


class SmartClassFacade:
    """
    נקודת הכניסה היחידה של שכבת ה-HTTP ללוגיקה העסקית.
    כל המתודות אסינכרוניות: גישה חוסמת למסד הנתונים או ל-AI רצה בתהליכון, וה-event loop נשאר פנוי.
    """

    _instance: "SmartClassFacade | None" = None
    _lock = threading.Lock()

    def __init__(
        self,
        auth_service: AuthService,
        course_service: CourseService,
        attendance_service: AttendanceService,
        comparison_service: RepoComparisonService,
        insights_service: InsightsService,
        realtime_hub: RealtimeHub,
        job_store: JobStore,
        anti_cheat_service: AntiCheatService,
        challenge_service: ChallengeService,
        presence_service: StudentPresenceService,
        session_pulse: SessionPulse,
        confusion_service: ConfusionPulseService,
        feedback_service: FeedbackService,
        analytics_service: AnalyticsService,
        student_passes: IStudentPassSigner,
        sandbox_service: SandboxService,
    ):
        self._auth = auth_service
        self._courses = course_service
        self._attendance = attendance_service
        self._comparison = comparison_service
        self._insights = insights_service
        self._hub = realtime_hub
        self._jobs = job_store
        self._anti_cheat = anti_cheat_service
        self._challenges = challenge_service
        self._presence = presence_service
        self._pulse = session_pulse
        self._confusion = confusion_service
        self._feedback = feedback_service
        self._analytics = analytics_service
        self._passes = student_passes
        self._sandbox = sandbox_service

    @classmethod
    def configure(cls, **services) -> "SmartClassFacade":
        with cls._lock:
            cls._instance = cls(**services)
            return cls._instance

    async def shutdown(self) -> None:
        """נקרא בכיבוי השרת: שומר את כל הרישומים שעדיין ממתינים לכתיבה."""
        await self._pulse.shutdown()
        await self._challenges.shutdown()
        await self._attendance.shutdown()
        self._jobs.shutdown()

    def get_public_tunnel_url(self) -> str | None:
        log_path = "/shared/tunnel.log"
        if not os.path.exists(log_path):
            return None
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        latest_run = content.split("Requesting new quick Tunnel")[-1]
        matches = re.findall(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", latest_run)
        return matches[-1] if matches else None

    # ==========================================
    # מרצים והרשאות
    # ==========================================
    async def register_lecturer(self, email: str, password: str, name: str) -> dict:
        token, lecturer = await asyncio.to_thread(self._auth.register, email, password, name)
        return {"token": token, "lecturer": lecturer.to_dict()}

    async def login_lecturer(self, email: str, password: str) -> dict:
        token, lecturer = await asyncio.to_thread(self._auth.login, email, password)
        return {"token": token, "lecturer": lecturer.to_dict()}

    async def authenticate(self, token: str, method: str = "", path: str = "") -> Lecturer:
        """method ו-path: הנתיב המבוקש. טוקן הדגמה תקף רק בנתיבים שמותרים לו."""
        sandbox = await self._sandbox.authorize(token, method, path)
        return sandbox or await asyncio.to_thread(self._auth.authenticate, token)

    async def owned_course(self, lecturer_id: str, course_id: str, course_scope: str = "") -> Course:
        if course_scope and course_id != course_scope:
            raise ResourceNotFoundError("הקורס לא נמצא.")
        return await asyncio.to_thread(self._courses.get_owned, lecturer_id, course_id)

    async def owned_session(self, lecturer_id: str, session_id: str, course_scope: str = "") -> ClassSession:
        live = await self._attendance.live(session_id)
        # הבעלות נבדקת מול הקורס. שיעור של מרצה אחר נראה בדיוק כמו שיעור שלא קיים.
        # מבקרי ההדגמה חולקים מרצה אחד, ולכן ההרשאה שלהם מצומצמת לקורס
        if live.course.lecturer_id != lecturer_id or (course_scope and live.course.id != course_scope):
            raise ResourceNotFoundError("השיעור לא נמצא.")
        return live.session

    # ==========================================
    # קורסים
    # ==========================================
    async def list_courses(self, lecturer_id: str) -> list[dict]:
        return [c.to_dict() for c in await asyncio.to_thread(self._courses.list_for, lecturer_id)]

    async def create_course(self, lecturer_id: str, values: dict) -> dict:
        return (await asyncio.to_thread(lambda: self._courses.create(lecturer_id, **values))).to_dict()

    async def update_course(self, course: Course, changes: dict) -> dict:
        updated = await asyncio.to_thread(self._courses.update, course, changes)
        self._attendance.refresh_course(updated)
        return updated.to_dict()

    async def delete_course(self, course: Course) -> None:
        session_ids = await asyncio.to_thread(self._courses.delete, course)
        self._attendance.forget_course(course.id)
        await asyncio.to_thread(self._attendance.delete_photos, session_ids)

    async def import_roster(self, course: Course, csv_bytes: bytes) -> dict:
        result = await asyncio.to_thread(self._courses.import_roster, course.id, decode_csv(csv_bytes))
        self._attendance.refresh_roster(course.id, await asyncio.to_thread(self._courses.roster, course.id))
        return result

    async def get_roster(self, course: Course) -> list[dict]:
        return [e.to_dict() for e in await asyncio.to_thread(self._courses.roster, course.id)]

    # ==========================================
    # שיעורים ונוכחות
    # ==========================================
    async def open_session(self, course: Course, title: str) -> dict:
        return (await self._attendance.open_session(course, title)).to_dict()

    async def list_sessions(self, course: Course) -> list[dict]:
        return [s.to_dict() for s in await asyncio.to_thread(self._attendance.list_sessions, course.id)]

    async def get_attendance(self, session_id: str) -> dict:
        view = await self._attendance.attendance_view(session_id)
        return {**view, "confusion": self._confusion.view(await self._attendance.live(session_id))}

    async def close_session(self, session_id: str, final_headcount: int | None) -> dict:
        return await self._attendance.close_session(session_id, final_headcount)

    async def set_headcount(self, session_id: str, count: int) -> dict:
        """ספירה ידנית של המרצה, למשל כשאין מצלמה. מחזיר את תמונת הבקרה המעודכנת."""
        await self._attendance.set_headcount(session_id, count)
        return await self.get_audit(session_id)

    async def override_attendance(self, session_id: str, student_id: str) -> dict:
        return (await self._attendance.manual_override(session_id, student_id)).to_dict()

    async def export_attendance(self, session_id: str, export_format: str) -> tuple[bytes, str, str]:
        return await self._attendance.export_attendance(session_id, export_format)

    async def start_audit(self, lecturer_id: str, session_id: str, image: bytes, mime_type: str) -> dict:
        await asyncio.to_thread(self._attendance.save_photo, session_id, image)
        live = await self._attendance.live(session_id)
        loop = asyncio.get_running_loop()

        def count_and_alert() -> dict:
            result = self._attendance.audit_headcount(live, image, mime_type).to_dict()
            # המשימה רצה בתהליכון, אבל מצב השיעור משתנה רק ב-event loop
            asyncio.run_coroutine_threadsafe(
                self._attendance.headcount_changed(session_id), loop
            ).result(AUDIT_PUBLISH_TIMEOUT_S)
            return result

        return self._start_job(lecturer_id, count_and_alert)

    async def get_public_session(self, session_id: str = "", course_id: str = "") -> dict | None:
        if not (session_id or course_id):
            raise ValidationError("יש לציין שיעור או קורס.")
        return await self._attendance.public_session(session_id, course_id)

    async def get_student_names(self, session_id: str, class_code: str) -> list[str]:
        return await self._attendance.student_names(session_id, class_code)

    async def scan_qr(self, session_id: str, class_code: str, rolling_token: str, device: str) -> dict:
        return {"scan_ticket": await self._attendance.scan_qr(session_id, class_code, rolling_token, device)}

    async def check_in(
        self, session_id: str, class_code: str, device_id: str = "", device_fingerprint: str = "", **details
    ) -> dict:
        is_new, record = await self._attendance.check_in(
            session_id, class_code, device_id=device_id, device_fingerprint=device_fingerprint, **details
        )
        # מי שמקליד שם של חבר שכבר נרשם לא יקבל אישור כניסה בשמו, אלא רק המכשיר שנרשם
        may_act = is_new or self._attendance.is_same_device(
            await self._attendance.live(session_id), record, device_fingerprint or device_id
        )
        return {
            "student_token": self._passes.issue(session_id, record.student_id) if may_act else "",
            "status": "registered" if is_new else "already_registered",
            "message": "הנוכחות נרשמה בהצלחה!" if is_new else "הנוכחות שלך כבר נרשמה בשיעור זה.",
            "record": record.to_public_dict(),
        }

    # ==========================================
    # מנוע האמון ואתגר חי
    # ==========================================
    async def get_audit(self, session_id: str) -> dict:
        live = await self._attendance.live(session_id)
        async with live.lock:
            self._anti_cheat.refresh(live)
            return {
                "session_id": session_id, **self._anti_cheat.audit_view(live), **self._challenges.view(live),
            }

    async def start_challenge(self, session_id: str, target_mode: str, duration_seconds: float) -> dict:
        return await self._challenges.start(session_id, target_mode, duration_seconds)

    async def respond_to_challenge(self, session_id: str, challenge_id: str, student_token: str, answer: str) -> dict:
        student_id = self._passes.verify(session_id, student_token)
        return await self._challenges.respond(session_id, challenge_id, student_id, answer)

    # ==========================================
    # שאלות וסקרים
    # ==========================================
    async def send_student_message(self, session_id: str, student_token: str, text: str) -> dict:
        """שאלה נרשמת על שם הסטודנט ומזכה אותו באמון, ולכן השולח נקבע לפי אישור הכניסה בלבד."""
        await self._attendance.send_message(session_id, self._passes.verify(session_id, student_token), text)
        return {"status": "success", "message": "השאלה נשלחה"}

    async def create_poll(self, session_id: str, question: str, options: list[str]) -> dict:
        return await self._attendance.create_poll(session_id, question, options)

    async def create_quick_poll(self, session_id: str, template_id: str) -> dict:
        return await self._attendance.create_quick_poll(session_id, template_id)

    async def close_poll(self, session_id: str, poll_id: str, correct_answer: str = "") -> dict:
        return await self._attendance.close_poll(session_id, poll_id, correct_answer)

    async def get_active_poll(self, session_id: str) -> dict | None:
        return await self._attendance.active_poll(session_id)

    async def vote_in_poll(self, session_id: str, poll_id: str, student_token: str, answer: str) -> dict:
        """ההצבעה מחזירה אמון, ולכן נדרש אישור הכניסה ולא רק מזהה, שכל חבר לכיתה יכול לדעת."""
        student_id = self._passes.verify(session_id, student_token)
        if await self._attendance.vote(session_id, poll_id, student_id, answer):
            return {"status": "success", "message": "הצבעתך נקלטה"}
        return {"status": "already_voted", "message": "כבר הצבעת בסקר זה"}

    async def get_poll_results(self, lecturer_id: str, poll_id: str) -> list[dict]:
        session_id = await self._attendance.session_id_of_poll(poll_id)
        await self.owned_session(lecturer_id, session_id)
        return await self._attendance.poll_results(session_id, poll_id)

    # ==========================================
    # דופק הבלבול
    # ==========================================
    async def press_confusion_pulse(self, session_id: str, student_token: str) -> dict:
        return await self._confusion.press(session_id, self._passes.verify(session_id, student_token))

    # ==========================================
    # משוב, תדריך ומגמות
    # ==========================================
    async def submit_feedback(self, session_id: str, student_token: str, **ticket) -> dict:
        student_id = self._passes.verify(session_id, student_token)
        if await self._feedback.submit(session_id, student_id, **ticket):
            return {"status": "received", "message": "תודה! המשוב נשלח באופן אנונימי."}
        return {"status": "already_submitted", "message": "כבר שלחת משוב על השיעור הזה."}

    async def feedback_summary(self, session_id: str) -> dict:
        return await self._feedback.summary(session_id)

    async def generate_brief(self, session: ClassSession, use_ai: bool = True) -> dict:
        return {"brief": await self._feedback.generate_brief(session, use_ai)}

    async def get_brief(self, session_id: str) -> dict:
        return {"brief": await self._feedback.stored_brief(session_id)}

    async def course_trends(self, course: Course) -> dict:
        return await self._analytics.course_trends(course.id)

    async def public_stats(self) -> dict:
        return await self._analytics.public_stats()

    # ==========================================
    # AI והשוואת מטלות
    # ==========================================
    async def start_summary(self, session: ClassSession, content: bytes, mime_type: str) -> dict:
        if not content:
            raise ValidationError("לא סופק קובץ או טקסט לסיכום.")
        return self._start_job(
            session.lecturer_id, self._insights.summarize_lecture, session.id, session.course_id, content, mime_type
        )

    async def review_homework(self, course: Course, csv_bytes: bytes) -> dict:
        return await asyncio.to_thread(self._insights.review_homework, course.id, decode_csv(csv_bytes))

    async def import_repos(self, course: Course, csv_bytes: bytes) -> dict:
        return await asyncio.to_thread(self._comparison.import_repos_csv, course.id, decode_csv(csv_bytes))

    async def repos_status(self, course: Course) -> dict:
        return {"count": await asyncio.to_thread(self._comparison.count, course.id)}

    async def compare_repo(self, course: Course, repo_url: str) -> dict:
        return await asyncio.to_thread(self._comparison.compare, course.id, repo_url)

    async def compare_repo_for_student(self, session_id: str, student_id: str, repo_url: str) -> dict:
        live = await self._attendance.require_checked_in(session_id, student_id)
        return await asyncio.to_thread(self._comparison.compare_for_student, live.course.id, repo_url)

    def _start_job(self, owner_id: str, fn, *args) -> dict:
        return {"job_id": self._jobs.submit(owner_id, fn, *args), "status": "running"}

    def get_job(self, lecturer_id: str, job_id: str) -> dict:
        job = self._jobs.get(lecturer_id, job_id)
        if job is None:
            raise ResourceNotFoundError("המשימה לא נמצאה. ייתכן שהשרת הופעל מחדש.")
        return job

    # ==========================================
    # מצב הדגמה
    # ==========================================
    async def bootstrap_sandbox(self, origin: RequestOrigin, previous_token: str, reset: bool) -> dict:
        return await self._sandbox.bootstrap(origin, previous_token, reset)

    async def sandbox_check_in(self, session_id: str, persona: str) -> dict:
        return await self.check_in(**await self._sandbox.persona_check_in(session_id, persona))

    async def sandbox_simulate(self, session_id: str) -> dict:
        return await self._sandbox.simulate(session_id)

    async def sandbox_challenge(self, session_id: str) -> dict:
        return await self._sandbox.start_challenge(session_id)

    async def sandbox_poll(self, session_id: str, template_id: str) -> dict:
        return await self._sandbox.start_poll(session_id, template_id)

    # ==========================================
    # זמן אמת
    # ==========================================
    @contextmanager
    def lecturer_events(self, session_id: str):
        with self._hub.subscribe(self._hub.lecturer_channel(session_id)) as events:
            self._pulse.ensure_running(session_id)
            yield events

    def student_connection(self, session_id: str):
        return self._presence.connect(session_id)
