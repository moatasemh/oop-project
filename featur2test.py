"""
בדיקת עומס לשאלות: כל הכיתה נרשמת ואז שולחת שאלה באותו רגע.
    python featur2test.py [כתובת]
"""
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from load_test import BASE_URL, DemoClass

SAMPLE_QUESTIONS = [
    "אפשר לחזור שוב על ההבדל בין ירושה להרכבה?",
    "האם התרגיל הבא יכלול גם בדיקות יחידה (Unit Tests)?",
    "לא הבנתי למה השתמשנו כאן ב-Interface ולא ב-Abstract Class.",
    "אפשר לראות דוגמה נוספת ל-Strategy Pattern?",
    "מתי מועד ההגשה של מטלה 2?",
    "איך מטפלים בחריגות (Exceptions) בשכבת ה-Service?",
]


def main() -> int:
    demo = DemoClass("בדיקת עומס: שאלות")

    def ask(student: dict) -> bool:
        return requests.post(f"{BASE_URL}/api/messages", timeout=15, data={
            "session_id": demo.session["id"],
            "student_token": demo.passes.get(student["id"], ""),
            "text": random.choice(SAMPLE_QUESTIONS),
        }).ok

    with ThreadPoolExecutor(max_workers=len(demo.students)) as pool:
        list(pool.map(demo.check_in, demo.students))
        started = time.perf_counter()
        sent = sum(pool.map(ask, demo.students))
    elapsed = time.perf_counter() - started

    view = demo.view()
    active = sum(s["verification_level"] == "VERIFIED_ACTIVE" for s in view["students"])
    demo.close()
    print(f"{sent} מתוך {len(demo.students)} שאלות נשלחו ב-{elapsed:.2f} שניות. {active} סטודנטים סומנו כפעילים.")
    passed = sent == active == len(view["messages"]) == len(demo.students)
    print("עבר" if passed else "נכשל")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
