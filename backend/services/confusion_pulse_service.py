from models.engagement import CONFUSION_ALERT_PERCENT, PULSE_COOLDOWN_S, confusion_percent
from models.exceptions import RateLimitedError, SessionClosedError
from services.attendance_service import AttendanceService
from services.live_session import LiveSession, parse_time
from services.realtime_hub import RealtimeHub


class ConfusionPulseService:
    """
    כפתור "איבדתי אותך" האנונימי. המרצה רואה כמה מהכיתה מבולבלים עכשיו, ולעולם לא מי.
    """

    def __init__(self, attendance: AttendanceService, hub: RealtimeHub, clock):
        self._attendance = attendance
        self._hub = hub
        self._clock = clock

    async def press(self, session_id: str, student_id: str) -> dict:
        live = await self._attendance.require_checked_in(session_id, student_id)
        async with live.lock:
            if not live.session.is_open:
                raise SessionClosedError("השיעור הסתיים.")
            now = self._clock()
            wait = live.confusion.cooldown_left(student_id, now)
            if wait:
                raise RateLimitedError(f"הלחיצה הקודמת נקלטה. אפשר ללחוץ שוב בעוד {wait} שניות.", wait)
            live.confusion.press(student_id, now, len(live.records))
            self._publish(live)
        return {"status": "received", "cooldown_seconds": PULSE_COOLDOWN_S}

    def view(self, live: LiveSession) -> dict:
        """בשיעור שנסגר מוצג הגרף הסופי, בלי התראה."""
        is_open, present = live.session.is_open, len(live.records)
        closed_at = live.session.closed_at
        now = self._clock() if is_open or not closed_at else parse_time(closed_at).timestamp()
        active = live.confusion.active_count(now) if is_open else 0
        return {
            "active_count": active,
            "active_percent": confusion_percent(active, present),
            "alert": active > 0 and active * 100 >= CONFUSION_ALERT_PERCENT * present,
            "timeline": live.confusion.timeline(now, present),
        }

    def publish_changes(self, live: LiveSession) -> None:
        """נקרא בכל פעימה של השיעור: לחיצה שדעכה או דקה חדשה מעדכנות את המסך גם בלי לחיצה חדשה."""
        if live.session.is_open and self.view(live) != live.last_confusion:
            self._publish(live)

    def _publish(self, live: LiveSession) -> None:
        live.last_confusion = self.view(live)
        self._hub.publish(
            self._hub.lecturer_channel(live.session.id), {"type": "confusion_pulse", **live.last_confusion}
        )
