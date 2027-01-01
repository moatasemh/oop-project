"""בדיקות אבטחה לדפי המערכת: כותרות, DOM בטוח, וללא גישה ישירה למסד הנתונים."""
import re
from pathlib import Path

import pytest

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
