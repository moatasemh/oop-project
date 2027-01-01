"""בדיקות אבטחה לדפי המערכת: כותרות, DOM בטוח, וללא גישה ישירה למסד הנתונים."""
import re
from pathlib import Path

import pytest

from models.engagement import POLL_TEMPLATES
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
                  "lecturer-course")


@pytest.mark.parametrize("page,scripts", [("lecturer", SPRINT_3_FILES)])
def test_new_scripts_are_loaded_as_files_and_served_under_the_csp(client, page, scripts):
    html = (FRONTEND_DIR / f"{page}.html").read_text(encoding="utf-8")
    for name in scripts:
        assert f'<script src="/static/{name}.js" defer></script>' in html
        res = client.get(f"/static/{name}.js")
        assert res.status_code == 200 and "script-src 'self'" in res.headers["content-security-policy"]
        # קוד שנבנה ממחרוזת נחסם ב-CSP, וגם דרכים עקיפות להזריק HTML אסורות
        for forbidden in ("new Function", "setAttribute('on", "srcdoc", "DOMParser", "createContextualFragment"):
            assert forbidden not in res.text, (name, forbidden)


@pytest.mark.parametrize("page", ["lecturer", "student"])
def test_every_element_the_scripts_use_exists_in_the_page(page):
    html = (FRONTEND_DIR / f"{page}.html").read_text(encoding="utf-8")
    ids = re.findall(r'\bid="([\w-]+)"', html)
    assert len(ids) == len(set(ids))
    used = set()
    for path in (FRONTEND_DIR / "static").glob(f"{page}*.js"):
        used.update(re.findall(r"(?:\$|show|onSubmit)\('([\w-]+)'", path.read_text(encoding="utf-8")))
    assert used and used <= set(ids)


def test_page_offers_exactly_the_choices_the_server_accepts():
    lecturer = (FRONTEND_DIR / "lecturer.html").read_text(encoding="utf-8")
    assert set(re.findall(r'data-template="(\w+)"', lecturer)) == set(POLL_TEMPLATES)
