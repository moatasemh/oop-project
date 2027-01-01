import asyncio
import logging

from models.exceptions import ExternalServiceError, ResourceNotFoundError
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService
from services.confusion_pulse_service import ConfusionPulseService
from services.realtime_hub import RealtimeHub

logger = logging.getLogger(__name__)

WAKE_MARGIN_S = 0.02  # הטיימר עלול להתעורר מעט לפני ההחלפה, ואז היה נשלח שוב הטוקן הישן


class SessionPulse:
    """
    הדופק של שיעור שמרצה צופה בו: בכל החלפה של קוד ה-QR שולח את הטוקן החדש,
    ובודק מה שתלוי בזמן (מי שנעלם ולא חזר, ובלבול שדעך). רץ רק כל עוד יש מרצה מחובר.
    """

    def __init__(
        self,
        attendance: AttendanceService,
        anti_cheat: AntiCheatService,
        confusion: ConfusionPulseService,
        hub: RealtimeHub,
    ):
        self._attendance = attendance
        self._anti_cheat = anti_cheat
        self._confusion = confusion
        self._hub = hub
        self._tasks: dict[str, asyncio.Task] = {}

    def ensure_running(self, session_id: str) -> None:
        task = self._tasks.get(session_id)
        if task is None or task.done():
            self._tasks[session_id] = asyncio.create_task(self._run(session_id), name=f"pulse-{session_id}")

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, session_id: str) -> None:
        channel = self._hub.lecturer_channel(session_id)
        try:
            while True:
                await asyncio.sleep(self._anti_cheat.seconds_to_next_token() + WAKE_MARGIN_S)
                if not self._hub.has_subscribers(channel):
                    return
                try:
                    await self._beat(session_id, channel)
                except ExternalServiceError:
                    logger.warning("Skipping one pulse of session %s: the database is unavailable", session_id)
        except ResourceNotFoundError:
            pass  # הקורס נמחק
        finally:
            if self._tasks.get(session_id) is asyncio.current_task():
                del self._tasks[session_id]

    async def _beat(self, session_id: str, channel: str) -> None:
        live = await self._attendance.live(session_id)
        async with live.lock:
            self._anti_cheat.refresh(live)
        token = self._anti_cheat.rolling_token(live)
        if token:
            self._hub.publish(channel, {"type": "qr_token", **token})
        async with live.lock:
            self._confusion.publish_changes(live)
