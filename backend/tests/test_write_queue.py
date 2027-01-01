"""בדיקות לתור הכתיבה: סדר, ניסיונות חוזרים, דחייה סופית ו-flush."""
import pytest

from fakes import InMemoryRepository
from models.exceptions import ExternalServiceError
from services.write_queue import WriteQueue

pytestmark = pytest.mark.asyncio


@pytest.fixture
def repo():
    return InMemoryRepository()


async def test_writes_keep_their_order(repo):
    queue = WriteQueue(repo)
    queue.create("attendance", "a", {"level": "1"})
    queue.update("attendance", "a", {"level": "2"})
    queue.update("attendance", "a", {"level": "3"})
    await queue.flush()
    assert repo.get_record("attendance", "a")["level"] == "3" and queue.pending == 0


async def test_rejected_write_does_not_block_the_queue(repo):
    queue = WriteQueue(repo, base_backoff_s=0.01)
    repo.reject_writes_to = {"bad"}
    queue.create("bad", "a", {}, scope="s1")
    queue.create("good", "b", {})
    await queue.flush()
    assert len(repo.rows("good")) == 1
    assert queue.rejected_count("s1") == 1 and queue.rejected_count("s2") == 0


async def test_retry_after_lost_response_is_not_a_failure(repo):
    """הרשומה נשמרה אך התשובה אבדה: הניסיון החוזר מקבל 'כבר קיים', וזו הצלחה."""
    repo.create_record("attendance", {"id": "a"})
    queue = WriteQueue(repo)
    queue.create("attendance", "a", {})
    await queue.flush()
    assert queue.rejected == []


async def test_flush_times_out_when_database_is_down(repo):
    queue = WriteQueue(repo, base_backoff_s=0.01, max_backoff_s=0.01)
    repo.fail_next_writes = 10_000
    queue.create("attendance", "a", {})
    with pytest.raises(ExternalServiceError):
        await queue.flush(timeout_s=0.05)
    repo.fail_next_writes = 0  # מסד הנתונים חזר: הכתיבה עדיין בתור ונשמרת
    await queue.flush()
    await queue.stop()
    assert len(repo.rows("attendance")) == 1
