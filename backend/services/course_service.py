import threading

from interfaces.repository import IDataRepository
from models.domain import AntiCheatMode, Course, Enrollment, SessionStatus
from models.exceptions import ConflictError, ResourceNotFoundError, ValidationError
from repositories.query import equals, new_record_id
from services.csv_utils import cell, find_column, read_rows
from services.live_session import name_key

MAX_NAME_LENGTH = 200
MAX_CODE_LENGTH = 50
# הסדר חשוב: הקורס עצמו נמחק אחרון, כך שמחיקה שנקטעה ניתנת להרצה חוזרת
COURSE_COLLECTIONS = (
    "session_briefs", "exit_tickets", "challenges", "poll_votes", "polls", "messages", "summaries", "attendance", "homework_reviews",
    "repos", "sessions", "enrollments",
)


class CourseService:
    """ניהול קורסים ורשימות סטודנטים. כל גישה לקורס עוברת דרך בדיקת בעלות."""

    def __init__(self, repo: IDataRepository):
        self.repo = repo
        self._roster_lock = threading.Lock()

    # ---------- קורסים ----------
    def create(self, lecturer_id: str, **values) -> Course:
        course = Course(id=new_record_id(), lecturer_id=lecturer_id, **_validated({"name": "", **values}))
        data = course.to_dict()
        del data["created"]  # נקבע על ידי מסד הנתונים
        return Course.from_record(self.repo.create_record("courses", data))

    def list_for(self, lecturer_id: str) -> list[Course]:
        records = self.repo.get_records("courses", equals(lecturer_id=lecturer_id), "created")
        return [Course.from_record(r) for r in records]

    def get_owned(self, lecturer_id: str, course_id: str) -> Course:
        record = self.repo.get_record("courses", course_id)
        # אותה תשובה לקורס שלא קיים ולקורס של מרצה אחר, כדי לא לחשוף שהוא קיים
        if not record or record.get("lecturer_id") != lecturer_id:
            raise ResourceNotFoundError("הקורס לא נמצא.")
        return Course.from_record(record)

    def update(self, course: Course, changes: dict) -> Course:
        if not changes:
            return course
        return Course.from_record(self.repo.update_record("courses", course.id, _validated(changes)))

    def delete(self, course: Course) -> list[str]:
        """מוחק את הקורס וכל מה ששייך לו. מחזיר את מזהי השיעורים שנמחקו."""
        sessions = self.repo.get_records("sessions", equals(course_id=course.id))
        if any(s.get("status") == SessionStatus.OPEN.value for s in sessions):
            raise ConflictError("יש שיעור פתוח בקורס. יש לסגור אותו לפני המחיקה.")
        for collection in COURSE_COLLECTIONS:
            for record in self.repo.get_records(collection, equals(course_id=course.id)):
                self.repo.delete_record(collection, record["id"])
        self.repo.delete_record("courses", course.id)
        return [s["id"] for s in sessions]

    # ---------- רשימת סטודנטים ----------
    def roster(self, course_id: str) -> list[Enrollment]:
        records = self.repo.get_records("enrollments", equals(course_id=course_id), "student_name")
        return [Enrollment.from_record(r) for r in records]

    def add_students(self, course_id: str, students: list[Enrollment]) -> None:
        with self._roster_lock:
            for student in students:
                self.repo.create_record("enrollments", {**student.to_dict(), "course_id": course_id})

    def import_roster(self, course_id: str, csv_text: str) -> dict:
        """
        מוסיף ומעדכן סטודנטים לפי אימייל (ובהיעדרו לפי שם).
        סטודנט שחסר בקובץ אינו נמחק, כדי לא לאבד את היסטוריית הנוכחות שלו.
        """
        students, skipped = _parse_roster(csv_text)
        added = updated = 0
        with self._roster_lock:  # העלאה כפולה של אותו קובץ לא תיצור סטודנטים כפולים
            existing = self.roster(course_id)
            by_email = {e.student_email.lower(): e for e in existing if e.student_email}
            by_name = {name_key(e.student_name): e for e in existing if not e.student_email}

            for name, email, group in students:
                current = by_email.get(email) if email else None
                current = current or by_name.get(name_key(name))
                data = {"student_name": name, "student_email": email, "group": group}
                if current is None:
                    student = Enrollment(id=new_record_id(), course_id=course_id, **data)
                    self.repo.create_record("enrollments", student.to_dict())
                    added += 1
                else:
                    student = Enrollment(id=current.id, course_id=course_id, **data)
                    if student != current:
                        self.repo.update_record("enrollments", current.id, data)
                        updated += 1
                if email:
                    by_email[email] = student
                    by_name.pop(name_key(name), None)
                else:
                    by_name[name_key(name)] = student

        total = len(existing) + added
        return {"added": added, "updated": updated, "skipped": skipped, "total": total}


def _parse_roster(csv_text: str) -> tuple[list[tuple[str, str, str]], int]:
    headers, rows = read_rows(csv_text)
    first = find_column(headers, exact=("שם פרטי", "first name", "firstname"))
    last = find_column(headers, exact=("שם משפחה", "last name", "lastname", "surname"))
    full = find_column(headers, exact=("שם מלא", "שם", "full name", "name", "student_name", "student name"))
    email = find_column(headers, contains=("דוא", "mail", "מייל"))
    group = find_column(headers, exact=("קבוצות", "קבוצה", "groups", "group"))
    if not (first or full):
        raise ValidationError('לא נמצאה עמודת שם בקובץ. נדרשת "שם פרטי" ו"שם משפחה", או "שם מלא".')

    students, skipped = [], 0
    for row in rows:
        name = cell(row, full) or f"{cell(row, first)} {cell(row, last)}"
        name = " ".join(name.split())
        if not name or len(name) > MAX_NAME_LENGTH:
            skipped += 1
            continue
        students.append((name, cell(row, email).lower(), cell(row, group)))
    if not students:
        raise ValidationError("לא נמצאו סטודנטים בקובץ.")
    return students, skipped


def _validated(values: dict) -> dict:
    values = dict(values)
    if "name" in values:
        values["name"] = (values["name"] or "").strip()
        if not values["name"] or len(values["name"]) > MAX_NAME_LENGTH:
            raise ValidationError("יש להזין שם קורס.")
    if "code" in values:
        values["code"] = (values["code"] or "").strip()
        if len(values["code"]) > MAX_CODE_LENGTH:
            raise ValidationError("קוד הקורס ארוך מדי.")
    if "anti_cheat_mode" in values and values["anti_cheat_mode"] not in {m.value for m in AntiCheatMode}:
        raise ValidationError("מצב האבטחה אינו נתמך.")
    return values
