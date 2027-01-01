import asyncio
from contextlib import asynccontextmanager, suppress

from interfaces.security import IStudentPassSigner
from models.exceptions import DomainError, InvalidCredentialsError
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService
from services.challenge_service import ChallengeService
from services.feedback_service import FeedbackService
from services.realtime_hub import RealtimeHub


class StudentConnection:
    """
    חיבור WebSocket אחד של סטודנט. מתחיל אנונימי ומקבל רק סקרים, ואחרי הודעת hello עם
    אישור הכניסה שקיבל ברישום הוא גם מדווח נוכחות ומקבל אתגרים אישיים.
    """

    def __init__(self, session_id: str, events: asyncio.Queue, presence: "StudentPresenceService"):
        self.session_id = session_id
        self.events = events
        self.student_id = ""
        self._presence = presence

    async def receive(self, message: dict) -> None:
        try:
            await self._presence.handle(self, message)
        except DomainError as exc:
            self.events.put_nowait({"type": "error", "detail": str(exc)})


class StudentPresenceService:
    def __init__(
        self,
        attendance: AttendanceService,
        anti_cheat: AntiCheatService,
        challenges: ChallengeService,
        feedback: FeedbackService,
        passes: IStudentPassSigner,
        hub: RealtimeHub,
    ):
        self._attendance = attendance
        self._anti_cheat = anti_cheat
        self._challenges = challenges
        self._feedback = feedback
        self._passes = passes
        self._hub = hub

    @asynccontextmanager
    async def connect(self, session_id: str):
        with self._hub.subscribe(self._hub.student_channel(session_id)) as events:
            connection = StudentConnection(session_id, events, self)
            try:
                yield connection
            finally:
                if connection.student_id:
                    self._hub.leave(self._hub.personal_channel(session_id, connection.student_id), events)
                    with suppress(DomainError):  # הקורס נמחק בינתיים
                        await self._set_presence(connection, None)

    async def handle(self, connection: StudentConnection, message: dict) -> None:
        kind = message.get("type")
        if kind == "hello":
            await self._identify(connection, str(message.get("student_token", "")), message.get("state") == "visible")
        elif not connection.student_id:
            raise InvalidCredentialsError("יש להזדהות קודם.")
        elif kind == "visibility":
            await self._set_presence(connection, message.get("state") == "visible")
        elif kind == "challenge_response":
            await self._challenges.respond(
                connection.session_id, str(message.get("challenge_id", "")), connection.student_id,
                str(message.get("answer", "")),
            )

    async def _identify(self, connection: StudentConnection, token: str, visible: bool) -> None:
        student_id = self._passes.verify(connection.session_id, token)
        if connection.student_id and connection.student_id != student_id:
            raise InvalidCredentialsError("החיבור כבר שייך לסטודנט אחר.")
        live = await self._attendance.require_checked_in(connection.session_id, student_id)
        if not connection.student_id:
            connection.student_id = student_id
            self._hub.join(self._hub.personal_channel(connection.session_id, student_id), connection.events)
            # ההרשמה לערוץ קודמת לבדיקה, ולכן אתגר שמתחיל בדיוק עכשיו לא ילך לאיבוד
            prompt = self._challenges.pending_prompt(connection.session_id, student_id)
            if prompt:
                connection.events.put_nowait(prompt)
            if not live.session.is_open:  # השיעור נסגר בזמן שהטלפון היה מנותק
                connection.events.put_nowait({"type": "session_closed"})
                invitation = self._feedback.invitation(live, student_id)
                if invitation:
                    connection.events.put_nowait(invitation)
        await self._set_presence(connection, visible)

    async def _set_presence(self, connection: StudentConnection, visible: bool | None) -> None:
        live = await self._attendance.live(connection.session_id)
        async with live.lock:
            self._anti_cheat.set_presence(live, connection.student_id, connection, visible)
