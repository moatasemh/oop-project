"""תחליפים לבדיקות: מסד נתונים בזיכרון שמתנהג כמו PocketBase, כולל עיכוב ותקלות."""
import re
import threading
import time
from datetime import datetime, timezone

from interfaces.repository import IDataRepository
from models.exceptions import ExternalServiceError
from repositories.query import new_record_id

_CONDITION_RE = re.compile(r'(\w+)="([^"]*)"')


class InMemoryRepository(IDataRepository):
    def __init__(self, write_delay_s: float = 0.0):
        self.tables: dict[str, dict[str, dict]] = {}
        self.write_delay_s = write_delay_s
        self.fail_next_writes = 0          # כמה כתיבות הבאות ייכשלו בתקלה זמנית
        self.reject_writes_to: set[str] = set()  # טבלאות שדוחות כל כתיבה (400)
        self.max_parallel_writes = 0
        self._parallel_writes = 0
        self._lock = threading.Lock()

    def rows(self, collection: str) -> list[dict]:
        return list(self.tables.get(collection, {}).values())

    def _write(self, collection: str):
        return _WriteGuard(self, collection)

    def get_records(self, collection: str, filter_str: str = "", sort_str: str = "") -> list[dict]:
        conditions = _CONDITION_RE.findall(filter_str)
        # מוודא שהמסנן נבנה רק מתנאי שוויון מוכרים, כדי שבדיקה לא תעבור על מסנן שלא הובן
        assert " && ".join(f'{k}="{v}"' for k, v in conditions) == filter_str, filter_str
        with self._lock:
            found = [
                dict(r) for r in self.rows(collection)
                if all(str(r.get(k, "")) == v for k, v in conditions)
            ]
        for key in reversed([k for k in sort_str.split(",") if k]):
            found.sort(key=lambda r: r.get(key.lstrip("-"), ""), reverse=key.startswith("-"))
        return found

    def get_record(self, collection: str, record_id: str) -> dict | None:
        with self._lock:
            record = self.tables.get(collection, {}).get(record_id)
            return dict(record) if record else None

    def create_record(self, collection: str, data: dict) -> dict:
        with self._write(collection):
            table = self.tables.setdefault(collection, {})
            record_id = data.get("id") or new_record_id()
            if record_id in table:
                raise ExternalServiceError("id already exists", 400)
            now = datetime.now(timezone.utc).isoformat()
            table[record_id] = {**data, "id": record_id, "created": now, "updated": now}
            return dict(table[record_id])

    def update_record(self, collection: str, record_id: str, data: dict) -> dict:
        with self._write(collection):
            table = self.tables.get(collection, {})
            if record_id not in table:
                raise ExternalServiceError("missing", 404)
            table[record_id].update(data, updated=datetime.now(timezone.utc).isoformat())
            return dict(table[record_id])

    def delete_record(self, collection: str, record_id: str) -> None:
        with self._write(collection):
            if self.tables.get(collection, {}).pop(record_id, None) is None:
                raise ExternalServiceError("missing", 404)


class _WriteGuard:
    """סופר כתיבות מקבילות, מדמה עיכוב, ומזריק תקלות."""

    def __init__(self, repo: InMemoryRepository, collection: str):
        self.repo, self.collection = repo, collection

    def __enter__(self):
        repo = self.repo
        with repo._lock:
            repo._parallel_writes += 1
            repo.max_parallel_writes = max(repo.max_parallel_writes, repo._parallel_writes)
        time.sleep(repo.write_delay_s)
        repo._lock.acquire()
        try:
            if repo.fail_next_writes > 0:
                repo.fail_next_writes -= 1
                raise ExternalServiceError("simulated outage", 503)
            if self.collection in repo.reject_writes_to:
                raise ExternalServiceError("simulated rejection", 400)
        except ExternalServiceError:
            self.__exit__()
            raise

    def __exit__(self, *_):
        self.repo._parallel_writes -= 1
        self.repo._lock.release()
