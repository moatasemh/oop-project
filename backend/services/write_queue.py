import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field

from interfaces.repository import IDataRepository
from models.exceptions import ExternalServiceError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WriteOp:
    """כתיבה ממתינה. data הוא עותק: שינוי מאוחר ברשומה בזיכרון לא משפיע על מה שכבר בתור."""
    action: str  # create | update
    collection: str
    record_id: str
    data: dict = field(repr=False)
    scope: str = ""  # מזהה הסשן, לדיווח על כתיבות שנדחו


class WriteQueue:
    """
    תור כתיבה אסינכרוני למסד הנתונים.

    עובד יחיד מבצע את הכתיבות לפי הסדר: SQLite מאפשר ממילא כותב אחד בלבד, ולכן 60 כתיבות
    בו-זמניות רק היו מתחרות על הנעילה. הסדר גם מבטיח שעדכון רשומה ירוץ תמיד אחרי יצירתה.
    תקלה זמנית גורמת לניסיון חוזר ללא הגבלה, וכתיבה שנדחתה סופית נרשמת ב-rejected.
    יש להפעיל את כל המתודות מתוך ה-event loop.
    """

    def __init__(self, repo: IDataRepository, base_backoff_s: float = 0.1, max_backoff_s: float = 5.0):
        self._repo = repo
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s
        self._queue: deque[WriteOp | asyncio.Future] = deque()
        self._worker: asyncio.Task | None = None
        self._pending = 0
        self.rejected: list[WriteOp] = []

    @property
    def pending(self) -> int:
        return self._pending

    def rejected_count(self, scope: str) -> int:
        return sum(1 for op in self.rejected if op.scope == scope)

    def create(self, collection: str, record_id: str, data: dict, scope: str = "") -> None:
        self._put(WriteOp("create", collection, record_id, {**data, "id": record_id}, scope))

    def update(self, collection: str, record_id: str, data: dict, scope: str = "") -> None:
        self._put(WriteOp("update", collection, record_id, dict(data), scope))

    async def flush(self, timeout_s: float = 30) -> None:
        """ממתין עד שכל מה שנכנס לתור לפני הקריאה נכתב. כתיבות שנכנסו אחריה לא מעכבות."""
        if self._pending == 0:
            return
        barrier = asyncio.get_running_loop().create_future()
        self._queue.append(barrier)
        self._ensure_worker()
        try:
            await asyncio.wait_for(barrier, timeout_s)
        except asyncio.TimeoutError as exc:
            raise ExternalServiceError("מסד הנתונים אינו זמין כעת. הנתונים שמורים בזיכרון ויישמרו כשיחזור.") from exc

    async def stop(self, timeout_s: float = 30) -> None:
        try:
            await self.flush(timeout_s)
        except ExternalServiceError:
            logger.critical("Shutting down with %d writes not saved to the database", self._pending)
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    # ---------- פנימי ----------
    def _put(self, op: WriteOp) -> None:
        self._pending += 1
        self._queue.append(op)
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="write-queue")

    async def _run(self) -> None:
        # העובד מסיים כשהתור מתרוקן, ומופעל מחדש בכתיבה הבאה
        while self._queue:
            item = self._queue.popleft()
            if isinstance(item, asyncio.Future):
                if not item.done():
                    item.set_result(None)
                continue
            await self._write(item)
            self._pending -= 1

    async def _write(self, op: WriteOp) -> None:
        backoff = self._base_backoff_s
        attempt = 1
        while True:
            try:
                await asyncio.to_thread(self._apply, op)
                return
            except ExternalServiceError as exc:
                if not exc.is_transient:
                    self._reject(op, exc)
                    return
                logger.warning("Write to %s failed (attempt %d), retrying in %.1fs", op.collection, attempt, backoff)
            except Exception as exc:  # כתיבה פגומה אחת לא תעצור את כל התור
                self._reject(op, exc)
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff_s)
            attempt += 1

    def _apply(self, op: WriteOp) -> None:
        if op.action == "update":
            self._repo.update_record(op.collection, op.record_id, op.data)
            return
        try:
            self._repo.create_record(op.collection, op.data)
        except ExternalServiceError as exc:
            # ניסיון קודם הצליח אך התשובה אבדה בדרך: הרשומה כבר קיימת, וזו הצלחה
            if exc.is_transient or self._repo.get_record(op.collection, op.record_id) is None:
                raise

    def _reject(self, op: WriteOp, exc: Exception) -> None:
        logger.error("Write rejected permanently: %s (%s)", op, exc)
        self.rejected.append(op)
