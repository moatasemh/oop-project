import os
import sys
import time

# הוספת תיקיית האב לנתיב החיפוש של פייתון
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from facade import SmartClassFacade
from factory import SystemFactory
from fakes import InMemoryRepository
from models.domain import Course, Enrollment
from services.attendance_service import AttendanceService
from services.realtime_hub import RealtimeHub
from services.write_queue import WriteQueue
from settings import DEFAULT_TRUSTED_PROXIES, Settings
from strategies.export_strategy import ExcelExportStrategy, MoodleCsvExportStrategy
from strategies.security_strategy import Pbkdf2PasswordHasher
from strategies.suspicion_strategy import SmartRatioSuspicionStrategy
from strategies.vision_strategy import MockHeadcountStrategy


@pytest.fixture
def repo():
    return InMemoryRepository()


# ---------- שכבת השירות ----------
@pytest.fixture
def course(repo):
    record = repo.create_record("courses", {
        "id": "course1", "lecturer_id": "lec1", "name": "OOP", "code": "101",
        "anti_cheat_mode": "balanced", "privacy_hash_devices": True, "open_enrollment": False,
    })
    return Course.from_record(record)


@pytest.fixture
def add_students(repo, course):
    def add(count, prefix="סטודנט"):
        return [
            Enrollment.from_record(repo.create_record("enrollments", {
                "id": f"st{i}", "course_id": course.id, "student_name": f"{prefix} {i}",
                "student_email": f"st{i}@demo.classpulse.edu", "group": "1",
            }))
            for i in range(count)
        ]
    return add


@pytest_asyncio.fixture
async def make_service(repo, tmp_path):
    """בונה שירות מעל אותו מסד נתונים. קריאה שנייה מדמה הפעלה מחדש של השרת."""
    services = []

    def make():
        hub, writes = RealtimeHub(), WriteQueue(repo, base_backoff_s=0.01, max_backoff_s=0.02)
        services.append(AttendanceService(
            repo=repo,
            writes=writes,
            hub=hub,
            headcount_strategy=MockHeadcountStrategy(fixed_count=20),
            suspicion_strategy=SmartRatioSuspicionStrategy(),
            export_strategies={"xlsx": ExcelExportStrategy(tmp_path), "csv": MoodleCsvExportStrategy()},
            anti_cheat=SystemFactory.build_anti_cheat(writes, hub, "secret", DEFAULT_TRUSTED_PROXIES),
            device_secret="secret",
            uploads_dir=tmp_path,
        ))
        return services[-1]

    yield make
    for item in services:
        await item.shutdown()


@pytest_asyncio.fixture
async def service(make_service):
    return make_service()


# ---------- שכבת ה-HTTP ----------
def build_facade(repo, uploads_dir, seed_demo=False, clock=time.time) -> SmartClassFacade:
    settings = Settings(
        pocketbase_url="", pb_admin_email="", pb_admin_password="", jwt_secret="test-secret-" * 4,
        gemini_api_key=None, use_mock_ai=True, seed_demo=seed_demo,
    )
    return SystemFactory.build(repo, settings, hasher=Pbkdf2PasswordHasher(iterations=10), uploads_dir=uploads_dir,
                               clock=clock)


@pytest.fixture
def client(repo, tmp_path):
    import main
    main.app.state.facade_builder = lambda: build_facade(repo, tmp_path)
    with TestClient(main.app) as test_client:
        yield test_client


class LecturerClient:
    """מרצה מחובר: עוטף את ה-TestClient ומוסיף את הטוקן לכל בקשה."""

    def __init__(self, client, email):
        self.client = client
        res = client.post("/api/auth/register", json={"email": email, "password": "password1", "name": email[0]})
        assert res.status_code == 201, res.text
        self.token = res.json()["token"]

    def request(self, method, url, **kwargs):
        return self.client.request(method, url, headers={"Authorization": f"Bearer {self.token}"}, **kwargs)

    def get(self, url, **kwargs): return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs): return self.request("POST", url, **kwargs)

    def setup_session(self, names=("דנה לוי", "יוסי כהן"), **course_fields):
        """קורס + רשימה + שיעור פתוח."""
        course = self.post("/api/courses", json={"name": "OOP", **course_fields}).json()
        rows = "".join(f"{n},s{i}@demo.classpulse.edu,1\n" for i, n in enumerate(names))
        csv_file = ("roster.csv", f'שם מלא,"דוא""ל",קבוצות\n{rows}'.encode("utf-8-sig"), "text/csv")
        res = self.post(f"/api/courses/{course['id']}/roster", files={"file": csv_file})
        assert res.status_code == 200, res.text
        session = self.post(f"/api/courses/{course['id']}/sessions", data={"title": "שיעור 1"}).json()
        return course, session


@pytest.fixture
def alice(client):
    return LecturerClient(client, "alice@uni.ac.il")


@pytest.fixture
def bob(client):
    return LecturerClient(client, "bob@uni.ac.il")
