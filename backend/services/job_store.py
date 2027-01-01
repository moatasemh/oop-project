import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

JOB_TTL_S = 60 * 60  # משימות ישנות נמחקות אחרי שעה


class JobStore:
    """הרצת משימות ארוכות ברקע. כל משימה שייכת למרצה שהפעיל אותה."""

    def __init__(self, max_workers: int = 2):
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="job")
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def submit(self, owner_id: str, fn, *args) -> str:
        """מריץ פונקציה ברקע ומחזיר מזהה משימה מיד."""
        job_id = uuid.uuid4().hex
        with self._lock:
            self._cleanup()
            self._jobs[job_id] = {
                "owner_id": owner_id, "status": "running", "result": None, "error": None, "created": time.time(),
            }
        self._executor.submit(self._run, job_id, fn, args)
        return job_id

    def get(self, owner_id: str, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job["owner_id"] != owner_id:
                return None
            return {"status": job["status"], "result": job["result"], "error": job["error"]}

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _run(self, job_id: str, fn, args: tuple) -> None:
        try:
            self._set(job_id, status="done", result=fn(*args))
        except Exception as exc:
            logger.exception("Background job %s failed", job_id)
            self._set(job_id, status="error", error=str(exc))

    def _set(self, job_id: str, **fields) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)

    def _cleanup(self) -> None:
        cutoff = time.time() - JOB_TTL_S
        for job_id in [j for j, v in self._jobs.items() if v["created"] < cutoff]:
            del self._jobs[job_id]
