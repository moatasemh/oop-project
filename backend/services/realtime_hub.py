import asyncio
from collections import defaultdict
from contextlib import contextmanager

MAX_BACKLOG = 1000  # לקוח תקוע שצבר כל כך הרבה אירועים מנותק, והדפדפן יתחבר ויטען מחדש


class RealtimeHub:
    """
    הפצת אירועים בזמן אמת לחיבורי ה-WebSocket, לפי ערוץ.
    הערוצים מופרדים לפי סשן וסוג צופה, כך שאירוע של מרצה לעולם לא מגיע לסטודנטים.
    """

    CLOSED = None  # נשלח למנוי שנותק

    def __init__(self):
        self._channels: dict[str, set[asyncio.Queue]] = defaultdict(set)

    @staticmethod
    def lecturer_channel(session_id: str) -> str:
        return f"lecturer:{session_id}"

    @staticmethod
    def student_channel(session_id: str) -> str:
        return f"student:{session_id}"

    @staticmethod
    def personal_channel(session_id: str, student_id: str) -> str:
        return f"student:{session_id}:{student_id}"

    def has_subscribers(self, channel: str) -> bool:
        return channel in self._channels

    @contextmanager
    def subscribe(self, channel: str):
        queue: asyncio.Queue = asyncio.Queue()
        self.join(channel, queue)
        try:
            yield queue
        finally:
            self.leave(channel, queue)

    def join(self, channel: str, queue: asyncio.Queue) -> None:
        """מוסיף מנוי קיים לערוץ נוסף, למשל כשסטודנט אנונימי מזדהה."""
        self._channels[channel].add(queue)

    def publish(self, channel: str, event: dict) -> None:
        """לא חוסם: לקוח איטי לא מעכב את הרישום של סטודנטים אחרים."""
        for queue in list(self._channels.get(channel, ())):
            if queue.qsize() >= MAX_BACKLOG:
                self.leave(channel, queue)
                queue.put_nowait(self.CLOSED)
            else:
                queue.put_nowait(event)

    def leave(self, channel: str, queue: asyncio.Queue) -> None:
        subscribers = self._channels.get(channel)
        if subscribers is not None:
            subscribers.discard(queue)
            if not subscribers:
                del self._channels[channel]
