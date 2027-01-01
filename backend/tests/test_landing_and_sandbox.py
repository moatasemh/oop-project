"""בדיקות לדף הבית, למצב ההדגמה ולחבילת מוכנות הכיתה."""
import re

import pytest

from settings import FRONTEND_DIR


def assert_strict_page(client, path: str, html_file: str, scripts: tuple[str, ...]):
    """הדף מוגש תחת ה-CSP, כל הקוד שלו בקבצים, וכל קובץ נטען בהצלחה."""
    res = client.get(path)
    assert res.status_code == 200
    assert res.content == (FRONTEND_DIR / html_file).read_bytes()
    policy = res.headers["content-security-policy"]
    script_policy = policy.split("style-src")[0]
    assert "script-src 'self'" in script_policy and "unsafe-inline" not in script_policy
    assert "frame-ancestors 'none'" in policy and "object-src 'none'" in policy

    tags = re.findall(r"<script\b[^>]*>(.*?)</script>", res.text, re.DOTALL)
    assert tags and not any(body.strip() for body in tags)
    assert not re.search(r"<[^>]+\s(on\w+|style)=", res.text)  # בלי מטפלי אירועים או עיצוב מוטמעים
    for name in scripts:
        assert f'<script src="/static/{name}.js" defer></script>' in res.text
        script = client.get(f"/static/{name}.js")
        assert script.status_code == 200
        for forbidden in ("new Function", "setAttribute('on", "srcdoc", "DOMParser", "createContextualFragment"):
            assert forbidden not in script.text, (name, forbidden)


# ==========================================
# 1. דף הבית
# ==========================================
def test_landing_page_is_served_at_the_root_under_a_strict_csp(client):
    assert_strict_page(client, "/", "landing.html", ("common", "landing"))
    html = client.get("/").text
    for href in ("/sandbox", "/lecturer", "/student"):
        assert f'href="{href}"' in html
    assert client.get("/static/landing.css").status_code == 200


@pytest.mark.parametrize("path,page", [("/student", "student.html"), ("/lecturer", "lecturer.html")])
def test_student_and_lecturer_pages_are_unchanged_routes(client, path, page):
    res = client.get(path)
    assert res.status_code == 200 and res.content == (FRONTEND_DIR / page).read_bytes()


def test_demo_video_is_served_only_when_the_file_exists(client, monkeypatch, tmp_path):
    import main
    monkeypatch.setattr(main, "DEMO_VIDEO", tmp_path / "demo_walkthrough.mp4")
    assert client.head("/demo/walkthrough.mp4").status_code == 404
    (tmp_path / "demo_walkthrough.mp4").write_bytes(b"not really a video")
    assert client.head("/demo/walkthrough.mp4").status_code == 200
    res = client.get("/demo/walkthrough.mp4")
    assert res.content == b"not really a video" and res.headers["content-type"] == "video/mp4"
    assert client.get("/demo/students.csv").status_code == 404


def test_public_stats_feed_every_counter_on_the_landing_page(client):
    script = (FRONTEND_DIR / "static" / "landing.js").read_text(encoding="utf-8")
    fields = dict(re.findall(r"'(stat-\w+)': '(\w+)'", script))
    assert len(fields) == 5
    assert set(fields.values()) <= set(client.get("/api/stats/public").json())
    html = client.get("/").text
    assert all(f'id="{element}"' in html for element in fields)
