"""בדיקות אבטחה לדפי המערכת: כותרות, DOM בטוח, וללא גישה ישירה למסד הנתונים."""
import re
from pathlib import Path

import pytest

from models.engagement import FEEDBACK_TAGS, MAX_COMMENT_LENGTH, PACE_RATINGS, POLL_TEMPLATES
from settings import FRONTEND_DIR


def test_security_headers(client):
    headers = client.get("/student").headers
    assert "script-src 'self'" in headers["content-security-policy"]
    assert "unsafe-inline" not in headers["content-security-policy"].split("style-src")[0]
    assert headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("path", sorted(FRONTEND_DIR.rglob("*.*")), ids=lambda p: p.name)
def test_frontend_has_no_unsafe_dom_or_direct_database_access(path: Path):
    source = path.read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "pocketbase", "/pb"):
        assert forbidden.lower() not in source.lower(), forbidden
    if path.suffix == ".html":  # ה-CSP חוסם קוד מוטמע, ולכן הוא גם לא היה עובד
        assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=", source)


SPRINT_3_FILES = ("charts", "lecturer-core", "lecturer-polls", "lecturer-confusion", "lecturer-feedback",
                  "lecturer-course", "student-live")


@pytest.mark.parametrize("page,scripts", [("lecturer", SPRINT_3_FILES[:-1]), ("student", SPRINT_3_FILES[-1:])])
def test_new_scripts_are_loaded_as_files_and_served_under_the_csp(client, page, scripts):
    html = (FRONTEND_DIR / f"{page}.html").read_text(encoding="utf-8")
    for name in scripts:
        assert f'<script src="/static/{name}.js" defer></script>' in html
        res = client.get(f"/static/{name}.js")
        assert res.status_code == 200 and "script-src 'self'" in res.headers["content-security-policy"]
        # קוד שנבנה ממחרוזת נחסם ב-CSP, וגם דרכים עקיפות להזריק HTML אסורות
        for forbidden in ("new Function", "setAttribute('on", "srcdoc", "DOMParser", "createContextualFragment"):
            assert forbidden not in res.text, (name, forbidden)


@pytest.mark.parametrize("page", ["lecturer", "student", "landing", "sandbox"])
def test_every_element_the_scripts_use_exists_in_the_page(page):
    html = (FRONTEND_DIR / f"{page}.html").read_text(encoding="utf-8")
    ids = re.findall(r'\bid="([\w-]+)"', html)
    assert len(ids) == len(set(ids))
    used = set()
    for path in (FRONTEND_DIR / "static").glob(f"{page}*.js"):
        used.update(re.findall(r"(?:\$|show|onSubmit)\('([\w-]+)'", path.read_text(encoding="utf-8")))
    assert used and used <= set(ids)


def test_pages_offer_exactly_the_choices_the_server_accepts():
    student = (FRONTEND_DIR / "student.html").read_text(encoding="utf-8")
    assert tuple(re.findall(r'name="tags" value="([^"]+)"', student)) == FEEDBACK_TAGS
    assert tuple(re.findall(r'name="pace" value="([^"]+)"', student)) == PACE_RATINGS
    assert f'id="exit-comment" rows="2" maxlength="{MAX_COMMENT_LENGTH}"' in student
    lecturer = (FRONTEND_DIR / "lecturer.html").read_text(encoding="utf-8")
    assert set(re.findall(r'data-template="(\w+)"', lecturer)) == set(POLL_TEMPLATES)


def test_student_page_does_not_poll_the_server_for_polls():
    for name in ("student.js", "student-live.js"):
        source = (FRONTEND_DIR / "static" / name).read_text(encoding="utf-8")
        assert "/api/polls/active" not in source
        # הטיימר היחיד שחוזר על עצמו שולח שאלות שנשמרו במצב לא מקוון
        assert re.findall(r"setInterval\((\w+)", source) in ([], ["syncPendingMessages"])
