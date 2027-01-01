"""
בדיקת עומס: כל הכיתה נרשמת באותו רגע, כולל לחיצות כפולות.
    python load_test.py [כתובת]        ברירת מחדל: http://localhost:8080
מתחבר כמרצה הדמו, פותח שיעור חדש, ובודק שהרישום הושלם בפחות מ-30 שניות.
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080").rstrip("/")
EMAIL = os.getenv("LECTURER_EMAIL", "demo@classpulse.edu")
PASSWORD = os.getenv("LECTURER_PASSWORD", "demo1234")
DUPLICATES = 15
TARGET_SECONDS = 30


class DemoClass:
    """שיעור פתוח לבדיקה, דרך ה-API של המרצה."""

    def __init__(self, title: str):
        login = requests.post(f"{BASE_URL}/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=15)
        login.raise_for_status()
        self.headers = {"Authorization": f"Bearer {login.json()['token']}"}
        course_id = self.api("GET", "/api/courses")["courses"][0]["id"]
        self.students = self.api("GET", f"/api/courses/{course_id}/roster")["students"]
        self.session = self.api("POST", f"/api/courses/{course_id}/sessions", data={"title": title})
        self.passes: dict[str, str] = {}  # מזהה סטודנט -> אישור הכניסה החתום שלו

    def api(self, method: str, path: str, **kwargs) -> dict:
        res = requests.request(method, f"{BASE_URL}{path}", headers=self.headers, timeout=60, **kwargs)
        res.raise_for_status()
        return res.json()

    def check_in(self, student: dict) -> tuple[str, float]:
        """מחזיר (סטטוס, זמן תגובה באלפיות שנייה)."""
        started = time.perf_counter()
        res = requests.post(f"{BASE_URL}/api/attendance/checkin", timeout=TARGET_SECONDS, data={
            "session_id": self.session["id"],
            "class_code": self.session["class_code"],
            "student_id": student["id"],
        })
        elapsed = (time.perf_counter() - started) * 1000
        if res.ok and res.json()["student_token"]:
            self.passes[student["id"]] = res.json()["student_token"]
        return (res.json()["status"] if res.ok else f"HTTP {res.status_code}"), elapsed

    def view(self) -> dict:
        return self.api("GET", f"/api/sessions/{self.session['id']}/attendance")

    def close(self) -> dict:
        return self.api("POST", f"/api/sessions/{self.session['id']}/close")


def main() -> int:
    demo = DemoClass("בדיקת עומס: רישום")
    arrivals = demo.students + demo.students[:DUPLICATES]
    print(f"שולח {len(arrivals)} רישומים במקביל ({len(demo.students)} סטודנטים, {DUPLICATES} כפולים)...")

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(arrivals)) as pool:
        results = list(pool.map(demo.check_in, arrivals))
    elapsed = time.perf_counter() - started

    statuses = [status for status, _ in results]
    times = sorted(ms for _, ms in results)
    closed = demo.close()
    print(f"נרשמו: {statuses.count('registered')}, כפולים שזוהו: {statuses.count('already_registered')}, "
          f"שגיאות: {[s for s in statuses if s.startswith('HTTP')]}")
    print(f"זמן כולל: {elapsed:.2f} שניות. תגובה חציונית: {times[len(times) // 2]:.0f}ms, איטית ביותר: {times[-1]:.0f}ms")
    print(f"לפי השרת: {closed['metrics']['checkin_count']} נרשמו ב-{closed['metrics']['elapsed_seconds']} שניות, "
          f"{closed['unsaved_records']} לא נשמרו")

    passed = (
        statuses.count("registered") == closed["metrics"]["checkin_count"] == len(demo.students)
        and closed["unsaved_records"] == 0 and elapsed < TARGET_SECONDS
    )
    print("עבר" if passed else "נכשל")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
