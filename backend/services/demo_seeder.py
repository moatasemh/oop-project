import logging
from pathlib import Path

from services.auth_service import AuthService
from services.course_service import CourseService
from services.csv_utils import decode_csv

logger = logging.getLogger(__name__)

DEMO_EMAIL = "demo@classpulse.edu"
DEMO_PASSWORD = "demo1234"


class DemoSeeder:
    """מרצה וקורס לדוגמה, כדי שהמערכת תעבוד מיד אחרי ההתקנה הראשונה."""

    def __init__(self, auth: AuthService, courses: CourseService, roster_csv: Path):
        self.auth = auth
        self.courses = courses
        self.roster_csv = roster_csv

    def seed_if_empty(self) -> bool:
        if self.auth.has_lecturers():
            return False
        _, lecturer = self.auth.register(DEMO_EMAIL, DEMO_PASSWORD, "מרצה לדוגמה")
        course = self.courses.create(lecturer.id, name="תכנות מונחה עצמים (דמו)", code="OOP-101")
        if self.roster_csv.exists():
            self.courses.import_roster(course.id, decode_csv(self.roster_csv.read_bytes()))
        else:
            logger.warning("Demo roster not found at %s", self.roster_csv)
        logger.warning("Seeded demo lecturer %s with the public demo password", DEMO_EMAIL)
        return True
