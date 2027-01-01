import asyncio
import logging
import random

from interfaces.security import ITokenSigner
from models.anti_cheat import CHALLENGE_SYMBOLS, RequestOrigin
from models.domain import Course, Enrollment, Lecturer
from models.exceptions import (
    DomainError, InvalidCredentialsError, PermissionDeniedError, ResourceNotFoundError,
)
from models.sandbox import CAST, HEADCOUNT, PERSONAS, CastMember, Role
from repositories.query import stable_record_id
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService
from services.auth_service import SERVICE_DOMAIN, AuthService
from services.challenge_service import SUSPECTS_ONLY, ChallengeService
from services.course_service import CourseService
from services.live_session import LiveSession, parse_time
from services.rate_limiter import SlidingWindowRateLimiter
from strategies.anti_cheat.network_colocation import ClientNetwork
from strategies.anti_cheat.presence_engagement import GHOST_GRACE_S

logger = logging.getLogger(__name__)

SANDBOX_EMAIL = f"demo-lecturer{SERVICE_DOMAIN}"
SANDBOX_LECTURER_ID = stable_record_id(AuthService.COLLECTION, SANDBOX_EMAIL)
TOKEN_PREFIX = "sandbox:"
SANDBOX_TTL_S = 60 * 60
RESETS_PER_MINUTE = 5
MAX_SANDBOXES = 30            # תקרה כוללת, כדי שמבקרים לא ימלאו את מסד הנתונים
MAX_EVICTIONS_PER_REQUEST = 5
CHALLENGE_DURATION_S = 7

# כל מה שטוקן הדגמה מורשה לעשות. נתיב מרצה חדש חסום להדגמה עד שמוסיפים אותו כאן במפורש.
# בכוונה אין כאן: קורסים, רשימות, העלאות, AI בתשלום וגישה ל-GitHub
SANDBOX_ROUTES = frozenset({
    ("GET", "/api/sessions/{session_id}/attendance"),
    ("GET", "/api/sessions/{session_id}/audit"),
    ("GET", "/api/sessions/{session_id}/export"),
    ("GET", "/api/sessions/{session_id}/feedback/summary"),
    ("GET", "/api/sessions/{session_id}/brief"),
    ("POST", "/api/sessions/{session_id}/brief"),  # תמיד תדריך לפי כללים, בלי Gemini
    ("POST", "/api/sessions/{session_id}/polls/{poll_id}/close"),
    ("POST", "/api/sessions/{session_id}/close"),
    ("GET", "/api/public-url"),
    ("POST", "/api/sandbox/{session_id}/simulate-cheaters"),
    ("POST", "/api/sandbox/{session_id}/challenge"),
    ("POST", "/api/sandbox/{session_id}/polls"),
    ("POST", "/api/sandbox/{session_id}/students/{persona}/checkin"),
    ("WS", "/ws/lecturer/{session_id}"),
})


class SandboxService:
    """
    מצב ההדגמה: לכל מבקר קורס זמני משלו תחת מרצה הדגמה ייעודי, וטוקן שתקף לקורס הזה בלבד.

    הטוקן חתום במפתח נפרד מזה של המרצים, ולכן כל נתיב רגיל דוחה אותו מעצמו.
    ההדגמה משתמשת בשירותים האמיתיים: הרמאים נרשמים כמו כל סטודנט, ומנוע האמון תופס אותם.
    """

    def __init__(
        self,
        auth: AuthService,
        courses: CourseService,
        attendance: AttendanceService,
        anti_cheat: AntiCheatService,
        challenges: ChallengeService,
        tokens: ITokenSigner,
        client_network: ClientNetwork,
        limiter: SlidingWindowRateLimiter,
        clock,
    ):
        self._auth = auth
        self._courses = courses
        self._attendance = attendance
        self._anti_cheat = anti_cheat
        self._challenges = challenges
        self._tokens = tokens
        self._client_network = client_network
        self._limiter = limiter
        self._clock = clock
        self._lock = asyncio.Lock()

    # ==========================================
    # הרשאות
    # ==========================================
    async def authorize(self, token: str, method: str, path: str) -> Lecturer | None:
        """None אם זה אינו טוקן הדגמה. טוקן הדגמה מחוץ לתחום שלו נדחה כאן."""
        course_id = self._course_of(token)
        if course_id is None:
            return None
        if await self._find_course(course_id) is None:
            raise InvalidCredentialsError("ההדגמה הסתיימה. יש להתחיל הדגמה חדשה.")
        if (method, path) not in SANDBOX_ROUTES:
            raise PermissionDeniedError("הפעולה אינה זמינה במצב הדגמה.")
        return Lecturer(id=SANDBOX_LECTURER_ID, email=SANDBOX_EMAIL, name="מרצה הדגמה", course_scope=course_id)

    def _course_of(self, token: str) -> str | None:
        try:
            subject = self._tokens.verify(token)
        except InvalidCredentialsError:
            return None
        return subject.removeprefix(TOKEN_PREFIX) if subject.startswith(TOKEN_PREFIX) else None

    async def _find_course(self, course_id: str) -> Course | None:
        try:
            return await asyncio.to_thread(self._courses.get_owned, SANDBOX_LECTURER_ID, course_id)
        except ResourceNotFoundError:
            return None

    # ==========================================
    # הקמה, חידוש וניקוי
    # ==========================================
    async def bootstrap(self, origin: RequestOrigin, previous_token: str = "", reset: bool = False) -> dict:
        """מחזיר את ההדגמה הקיימת של המבקר, או מקים חדשה. רק הקמה נספרת במגבלת הקצב."""
        async with self._lock:
            course_id = self._course_of(previous_token) if previous_token else None
            previous = await self._find_course(course_id) if course_id else None
            if previous and not reset and not self._expired(previous):
                sessions = await asyncio.to_thread(self._attendance.list_sessions, previous.id)
                if sessions:
                    return await self._payload(previous, sessions[0].id)

            self._limiter.check(self._client_network.client_ip(origin))
            await asyncio.to_thread(self._auth.ensure_service_account, SANDBOX_EMAIL, "מרצה הדגמה")
            await self._evict(previous)
            course = await asyncio.to_thread(self._create_course)
            session = await self._attendance.open_session(course, "שיעור הדגמה")
            return await self._payload(course, session.id)

    def _create_course(self) -> Course:
        course = self._courses.create(SANDBOX_LECTURER_ID, name="מצב הדגמה (Sandbox)", code="SANDBOX")
        self._courses.add_students(course.id, [
            Enrollment(id=_student_id(course.id, member), course_id=course.id, student_name=member.name, group="1")
            for member in CAST
        ])
        return course

    async def _payload(self, course: Course, session_id: str) -> dict:
        live = await self._attendance.live(session_id)
        return {
            "token": self._tokens.issue(f"{TOKEN_PREFIX}{course.id}"),
            "expires_in_s": SANDBOX_TTL_S,
            "course_id": course.id,
            "session_id": session_id,
            # הקוד של שיעור ההדגמה של המבקר עצמו בלבד, שהוא המרצה שלו
            "class_code": live.session.class_code,
            "status": live.session.status,
            "students": [
                {
                    "persona": member.key,
                    "student_id": _student_id(course.id, member),
                    "name": member.name,
                    "title": member.title,
                    "checked_in": _student_id(course.id, member) in live.records,
                }
                for member in PERSONAS.values()
            ],
        }

    def _expired(self, course: Course) -> bool:
        return bool(course.created) and self._clock() - parse_time(course.created).timestamp() >= SANDBOX_TTL_S

    async def _evict(self, previous: Course | None) -> None:
        """מוחק את ההדגמה שהמבקר מאפס, הדגמות שפג תוקפן, והישנות ביותר כשמגיעים לתקרה."""
        courses = await asyncio.to_thread(self._courses.list_for, SANDBOX_LECTURER_ID)
        doomed = {c.id: c for c in ([previous] if previous else []) + [c for c in courses if self._expired(c)]}
        remaining = [c for c in courses if c.id not in doomed]
        for course in remaining[:max(0, len(remaining) - MAX_SANDBOXES + 1)]:
            doomed[course.id] = course
        for course in list(doomed.values())[:MAX_EVICTIONS_PER_REQUEST]:
            try:
                await self._delete(course)
            except DomainError:  # ניקוי שנכשל לא ימנע מהמבקר הדגמה. ינוסה שוב בבקשה הבאה
                logger.warning("Could not delete sandbox course %s", course.id, exc_info=True)

    async def _delete(self, course: Course) -> None:
        for session in await asyncio.to_thread(self._attendance.list_sessions, course.id):
            if session.is_open:
                await self._attendance.close_session(session.id)
        await self._attendance.writes.flush()  # כתיבה שממתינה לא תיצור מחדש רשומה שנמחקה
        await asyncio.to_thread(self._courses.delete, course)
        self._attendance.forget_course(course.id)

    # ==========================================
    # פעולות ההדגמה
    # ==========================================
    async def persona_check_in(self, session_id: str, persona: str) -> dict:
        """הפרטים שהטלפון של הדמות היה שולח ברישום. הרישום עצמו עובר בנתיב הרגיל."""
        member = PERSONAS.get(persona)
        if member is None:
            raise ResourceNotFoundError("הדמות אינה קיימת.")
        return self._check_in_request(await self._attendance.live(session_id), member)

    def _check_in_request(self, live: LiveSession, member: CastMember) -> dict:
        token = self._anti_cheat.rolling_token(live) if member.scans_live else None
        return {
            "session_id": live.session.id,
            "class_code": live.session.class_code,
            "student_id": _student_id(live.course.id, member),
            "device_fingerprint": member.device,
            "rolling_token": token["token"] if token else "",
            "origin": RequestOrigin(peer_ip=member.ip, user_agent=member.agent),
        }

    async def simulate(self, session_id: str) -> dict:
        """40 בכיתה ו-10 רמאים נרשמים, ואז נספרים 40 ראשים. אפשר להפעיל שוב בלי כפילויות."""
        live = await self._attendance.live(session_id)
        for member in CAST:
            student_id = _student_id(live.course.id, member)
            if student_id in live.records:
                continue
            is_new, _ = await self._attendance.check_in(**self._check_in_request(live, member))
            if is_new:
                # לשחקנים מדומים אין דפדפן שידווח נוכחות: רק מי שיצא מהכיתה נחשב נעדר
                gone_since = self._clock() - GHOST_GRACE_S if member.role is Role.GHOST else None
                async with live.lock:
                    self._anti_cheat.set_absent_since(live, student_id, gone_since)
        await self._attendance.set_headcount(session_id, HEADCOUNT)
        return {
            "checked_in": len(live.records),
            "headcount": HEADCOUNT,
            # "התשובות הנכונות", כדי שהדף יוכל להראות כמה מהרמאים נתפסו
            "legit_ids": [_student_id(live.course.id, m) for m in CAST if not m.is_cheater],
            "cheater_ids": [_student_id(live.course.id, m) for m in CAST if m.is_cheater],
        }

    async def start_challenge(self, session_id: str) -> dict:
        """
        אתגר לחשודים. חברי הכיתה המדומים עונים מיד: מי שבכיתה רואה את המקרן, מי שבבית מנחש לא נכון,
        והשאר לא עונים. הטלפונים של דנה ויואב מחכים למבקר.
        """
        started = await self._challenges.start(session_id, SUSPECTS_ONLY, CHALLENGE_DURATION_S)
        live = await self._attendance.live(session_id)
        members = {_student_id(live.course.id, m): m for m in CAST if not m.is_persona}
        target = started["target"]["id"]
        wrong = next(symbol.id for symbol in CHALLENGE_SYMBOLS if symbol.id != target)
        for student_id in (t["student_id"] for t in started["targets"]):
            member = members.get(student_id)
            if member is None or member.role in (Role.COLLUDER, Role.GHOST):
                continue
            answer = wrong if member.role is Role.REMOTE else target
            await self._challenges.respond(session_id, started["challenge_id"], student_id, answer)
        return started

    async def start_poll(self, session_id: str, template_id: str) -> dict:
        """סקר בלחיצה אחת, וחברי הכיתה שנמצאים ברשת הכיתה מצביעים, כדי שהפסים יתמלאו."""
        poll = await self._attendance.create_quick_poll(session_id, template_id)
        live = await self._attendance.live(session_id)
        weights = [6] + [2] * (len(poll["options"]) - 1)
        for member in CAST:
            student_id = _student_id(live.course.id, member)
            if member.role is Role.LEGIT and not member.is_persona and student_id in live.records:
                answer = random.choices(poll["options"], weights)[0]
                await self._attendance.vote(session_id, poll["id"], student_id, answer)
        return live.poll_report(poll["id"])


def _student_id(course_id: str, member: CastMember) -> str:
    return stable_record_id("enrollments", course_id, member.key)
