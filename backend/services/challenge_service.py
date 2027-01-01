import asyncio
import logging
import random
import secrets
from dataclasses import asdict, dataclass, field

from models.anti_cheat import CHALLENGE_SYMBOLS, ChallengeOutcome, ChallengeSymbol
from models.domain import VerificationLevel
from models.exceptions import ConflictError, ResourceNotFoundError, ValidationError
from repositories.query import new_record_id
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService, history_view
from services.live_session import LiveSession, format_time
from services.realtime_hub import RealtimeHub
from services.write_queue import WriteQueue

logger = logging.getLogger(__name__)

RESOLVE_GRACE_S = 0.5  # תשובה שנשלחה ברגע האחרון עדיין בדרך
SUSPECTS_ONLY, ALL = "suspects_only", "all"
# מי שכבר אומת, ומי שהמרצה סימן במו ידיו (ואולי אין לו טלפון), לא נבחן
EXEMPT = {VerificationLevel.VERIFIED_LIVE.value, VerificationLevel.MANUAL_OVERRIDE.value}


@dataclass
class Challenge:
    id: str
    session_id: str
    course_id: str
    target: ChallengeSymbol
    target_mode: str
    duration_seconds: float
    started_at: float
    options: dict[str, list[ChallengeSymbol]]  # student_id -> הסמלים בסדר האישי שלו
    results: dict[str, str] = field(default_factory=dict)  # student_id -> ChallengeOutcome
    timer: asyncio.Task | None = None

    @property
    def expires_at(self) -> float:
        return self.started_at + self.duration_seconds

    @property
    def pending(self) -> list[str]:
        return [s for s in self.options if s not in self.results]

    def counts(self) -> dict:
        outcomes = list(self.results.values())
        return {
            "verified": outcomes.count(ChallengeOutcome.PASSED.value),
            "failed": outcomes.count(ChallengeOutcome.FAILED.value),
            "missed": outcomes.count(ChallengeOutcome.MISSED.value),
            "pending": len(self.pending),
        }


class ChallengeService:
    """
    אתגר חזותי קצר: סמל ענק על המקרן, וכפתורים בטלפונים של החשודים בלבד.
    מי שרואה את המקרן עונה בקלות, ומי שאינו בכיתה יכול רק לנחש. השעון היחיד הוא של השרת.
    """

    def __init__(
        self, attendance: AttendanceService, anti_cheat: AntiCheatService, writes: WriteQueue, hub: RealtimeHub
    ):
        self._attendance = attendance
        self._anti_cheat = anti_cheat
        self._writes = writes
        self._hub = hub
        self._active: dict[str, Challenge] = {}  # session_id -> אתגר

    async def start(self, session_id: str, target_mode: str, duration_seconds: float) -> dict:
        live = await self._attendance.live(session_id)
        async with live.lock:
            if session_id in self._active:
                raise ConflictError("כבר מתקיים אתגר בשיעור הזה.")
            self._anti_cheat.refresh(live)
            targets = self._targets(live, target_mode)
            if not targets:
                raise ValidationError("אין כרגע סטודנטים לבדיקה.")
            challenge = Challenge(
                id=new_record_id(),
                session_id=session_id,
                course_id=live.course.id,
                target=secrets.choice(CHALLENGE_SYMBOLS),
                target_mode=target_mode,
                duration_seconds=duration_seconds,
                started_at=self._anti_cheat.clock(),
                # סדר שונה לכל סטודנט, כדי ש"לחץ על השלישי" בהודעה לחבר לא יעזור
                options={s: random.sample(CHALLENGE_SYMBOLS, len(CHALLENGE_SYMBOLS)) for s in targets},
            )
            self._active[session_id] = challenge
            self._writes.create("challenges", challenge.id, self._stored(challenge, "active"), scope=session_id)
            for student_id in targets:
                self._hub.publish(self._hub.personal_channel(session_id, student_id), self._prompt(challenge, student_id))
            started = self._projector_view(challenge, live)
            self._hub.publish(self._hub.lecturer_channel(session_id), {"type": "challenge_started", **started})
            challenge.timer = asyncio.create_task(self._expire(challenge), name=f"challenge-{challenge.id}")
        return started

    async def respond(self, session_id: str, challenge_id: str, student_id: str, answer: str) -> dict:
        live = await self._attendance.live(session_id)
        async with live.lock:
            challenge = self._active.get(session_id)
            if challenge is None or challenge.id != challenge_id:
                return self._late_answer(live, challenge_id, student_id)
            if student_id not in challenge.options:
                raise ResourceNotFoundError("האתגר אינו מיועד לך.")
            if answer not in {symbol.id for symbol in CHALLENGE_SYMBOLS}:
                raise ValidationError("התשובה אינה אחת מהאפשרויות.")
            if student_id not in challenge.results:  # התשובה הראשונה קובעת, ושליחה חוזרת מקבלת את אותה תוצאה
                if self._anti_cheat.clock() >= challenge.expires_at:
                    outcome = ChallengeOutcome.MISSED
                else:
                    outcome = ChallengeOutcome.PASSED if answer == challenge.target.id else ChallengeOutcome.FAILED
                self._settle(live, challenge, {student_id: outcome})
            return {"result": challenge.results[student_id]}

    async def resolve(self, session_id: str, challenge_id: str) -> None:
        """מסיים אתגר: מי שלא ענה נחשב כמי שלא נמצא בכיתה."""
        live = await self._attendance.live(session_id)
        async with live.lock:
            challenge = self._active.get(session_id)
            if challenge and challenge.id == challenge_id:
                self._settle(live, challenge, {s: ChallengeOutcome.MISSED for s in challenge.pending})

    def pending_prompt(self, session_id: str, student_id: str) -> dict | None:
        """לטלפון שהתחבר מחדש באמצע אתגר: ההודעה המקורית אבדה, אבל הזמן ממשיך לרוץ."""
        challenge = self._active.get(session_id)
        if not challenge or student_id not in challenge.pending or self._anti_cheat.clock() >= challenge.expires_at:
            return None
        return self._prompt(challenge, student_id)

    def view(self, live: LiveSession) -> dict:
        active = self._active.get(live.session.id)
        return {
            "active_challenge": self._projector_view(active, live) if active else None,
            "challenge_history": live.challenges,
        }

    async def shutdown(self) -> None:
        # אתגר שנקטע בכיבוי אינו פוגע באף סטודנט: בטעינה הבאה הוא פשוט לא הושלם
        timers = [c.timer for c in self._active.values() if c.timer]
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)

    # ---------- פנימי ----------
    def _targets(self, live: LiveSession, target_mode: str) -> list[str]:
        if target_mode not in (SUSPECTS_ONLY, ALL):
            raise ValidationError("סוג האתגר אינו נתמך.")
        ids = list(live.records) if target_mode == ALL else self._anti_cheat.suspect_ids(live)
        return [s for s in ids if live.records[s].verification_level not in EXEMPT]

    def _settle(self, live: LiveSession, challenge: Challenge, outcomes: dict[str, ChallengeOutcome]) -> None:
        self._anti_cheat.record_challenge(live, outcomes)
        for student_id, outcome in outcomes.items():
            challenge.results[student_id] = outcome.value
            self._hub.publish(
                self._hub.personal_channel(challenge.session_id, student_id),
                {"type": "challenge_result", "challenge_id": challenge.id, "result": outcome.value},
            )
        lecturer = self._hub.lecturer_channel(challenge.session_id)
        progress = {"challenge_id": challenge.id, "counts": challenge.counts(), "results": dict(challenge.results)}
        if challenge.pending:
            self._hub.publish(lecturer, {"type": "challenge_progress", **progress})
            return
        del self._active[challenge.session_id]
        if challenge.timer and challenge.timer is not asyncio.current_task():
            challenge.timer.cancel()
        stored = self._stored(challenge, "resolved")
        live.challenges.append(history_view(stored))
        self._writes.update("challenges", challenge.id, stored, scope=challenge.session_id)
        self._hub.publish(lecturer, {"type": "challenge_resolved", **progress})

    async def _expire(self, challenge: Challenge) -> None:
        await asyncio.sleep(challenge.duration_seconds + RESOLVE_GRACE_S)
        try:
            await self.resolve(challenge.session_id, challenge.id)
        except ResourceNotFoundError:  # הקורס נמחק בזמן האתגר
            self._active.pop(challenge.session_id, None)
        except Exception:
            logger.exception("Could not resolve challenge %s", challenge.id)
            self._active.pop(challenge.session_id, None)

    @staticmethod
    def _late_answer(live: LiveSession, challenge_id: str, student_id: str) -> dict:
        finished = next((c for c in live.challenges if c["id"] == challenge_id), None)
        if finished is None or student_id not in finished["results"]:
            raise ResourceNotFoundError("האתגר כבר אינו פעיל.")
        return {"result": finished["results"][student_id]}

    def _prompt(self, challenge: Challenge, student_id: str) -> dict:
        return {
            "type": "challenge_prompt",
            "challenge_id": challenge.id,
            "options": [asdict(symbol) for symbol in challenge.options[student_id]],
            **self._countdown(challenge),
        }

    def _projector_view(self, challenge: Challenge, live: LiveSession) -> dict:
        return {
            "challenge_id": challenge.id,
            "target": asdict(challenge.target),
            "target_mode": challenge.target_mode,
            "targets": [{"student_id": s, "student_name": live.records[s].student_name} for s in challenge.options],
            "counts": challenge.counts(),
            **self._countdown(challenge),
        }

    def _countdown(self, challenge: Challenge) -> dict:
        """expires_in_ms ולא רק שעה: השעון בטלפון של הסטודנט לא תמיד מדויק."""
        left = challenge.expires_at - self._anti_cheat.clock()
        return {
            "expires_at": format_time(challenge.expires_at),
            "expires_in_ms": max(0, round(left * 1000)),
            "duration_ms": round(challenge.duration_seconds * 1000),
        }

    @staticmethod
    def _stored(challenge: Challenge, status: str) -> dict:
        return {
            "session_id": challenge.session_id,
            "course_id": challenge.course_id,
            "status": status,
            "target": challenge.target.id,
            "target_mode": challenge.target_mode,
            "duration_seconds": challenge.duration_seconds,
            "started_at": format_time(challenge.started_at),
            "results": {s: challenge.results.get(s, "") for s in challenge.options},
            "id": challenge.id,
        }
