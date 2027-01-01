import asyncio
import os
import re
import threading

from models.domain import ClassSession, Course, Lecturer
from models.exceptions import ResourceNotFoundError, ValidationError
from services.attendance_service import AttendanceService
from services.auth_service import AuthService
from services.course_service import CourseService
from services.csv_utils import decode_csv
from services.insights_service import InsightsService
from services.job_store import JobStore
from services.realtime_hub import RealtimeHub
from services.repo_comparison_service import RepoComparisonService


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
    ):
        self._auth = auth_service
        self._courses = course_service
        self._attendance = attendance_service
        self._comparison = comparison_service
        self._insights = insights_service
        self._hub = realtime_hub
        self._jobs = job_store

    @classmethod
    def configure(cls, **services) -> "SmartClassFacade":
        with cls._lock:
            cls._instance = cls(**services)
            return cls._instance

    async def shutdown(self) -> None:
        """נקרא בכיבוי השרת: שומר את כל הרישומים שעדיין ממתינים לכתיבה."""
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

    async def authenticate(self, token: str) -> Lecturer:
        return await asyncio.to_thread(self._auth.authenticate, token)

    async def owned_course(self, lecturer_id: str, course_id: str) -> Course:
        return await asyncio.to_thread(self._courses.get_owned, lecturer_id, course_id)

    async def owned_session(self, lecturer_id: str, session_id: str) -> ClassSession:
        live = await self._attendance.live(session_id)
        # הבעלות נבדקת מול הקורס. שיעור של מרצה אחר נראה בדיוק כמו שיעור שלא קיים
        if live.course.lecturer_id != lecturer_id:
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
        return await self._attendance.attendance_view(session_id)

    async def close_session(self, session_id: str, final_headcount: int | None) -> dict:
        return await self._attendance.close_session(session_id, final_headcount)

    async def override_attendance(self, session_id: str, student_id: str) -> dict:
        return (await self._attendance.manual_override(session_id, student_id)).to_dict()

    async def export_attendance(self, session_id: str, export_format: str) -> tuple[bytes, str, str]:
        return await self._attendance.export_attendance(session_id, export_format)

    async def start_audit(self, lecturer_id: str, session_id: str, image: bytes, mime_type: str) -> dict:
        await asyncio.to_thread(self._attendance.save_photo, session_id, image)
        live = await self._attendance.live(session_id)
        return self._start_job(
            lecturer_id, lambda: self._attendance.audit_headcount(live, image, mime_type).to_dict()
        )

    async def get_public_session(self, session_id: str = "", course_id: str = "") -> dict | None:
        if not (session_id or course_id):
            raise ValidationError("יש לציין שיעור או קורס.")
        return await self._attendance.public_session(session_id, course_id)

    async def get_student_names(self, session_id: str, class_code: str) -> list[str]:
        return await self._attendance.student_names(session_id, class_code)

    async def check_in(self, session_id: str, class_code: str, **student) -> dict:
        is_new, record = await self._attendance.check_in(session_id, class_code, **student)
        return {
            "status": "registered" if is_new else "already_registered",
            "message": "הנוכחות נרשמה בהצלחה!" if is_new else "הנוכחות שלך כבר נרשמה בשיעור זה.",
            "record": record.to_public_dict(),
        }

    # ==========================================
    # שאלות וסקרים
    # ==========================================
    async def send_student_message(self, session_id: str, student_id: str, text: str) -> dict:
        await self._attendance.send_message(session_id, student_id, text)
        return {"status": "success", "message": "השאלה נשלחה"}

    async def create_poll(self, session_id: str, question: str, options: list[str]) -> dict:
        return await self._attendance.create_poll(session_id, question, options)

    async def get_active_poll(self, session_id: str) -> dict | None:
        return await self._attendance.active_poll(session_id)

    async def vote_in_poll(self, session_id: str, poll_id: str, student_id: str, answer: str) -> dict:
        if await self._attendance.vote(session_id, poll_id, student_id, answer):
            return {"status": "success", "message": "הצבעתך נקלטה"}
        return {"status": "already_voted", "message": "כבר הצבעת בסקר זה"}

    async def get_poll_results(self, lecturer_id: str, poll_id: str) -> list[dict]:
        session_id = await self._attendance.session_id_of_poll(poll_id)
        await self.owned_session(lecturer_id, session_id)
        return await self._attendance.poll_results(session_id, poll_id)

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
    # זמן אמת
    # ==========================================
    def lecturer_events(self, session_id: str):
        return self._hub.subscribe(self._hub.lecturer_channel(session_id))

    def student_events(self, session_id: str):
        return self._hub.subscribe(self._hub.student_channel(session_id))
