"""בדיקות לדף הבית, למצב ההדגמה ולחבילת מוכנות הכיתה."""
import asyncio
import importlib.util
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
import uvicorn
from starlette.websockets import WebSocketDisconnect

from conftest import build_facade
from models.anti_cheat import RequestOrigin
from models.exceptions import RateLimitedError
from models.sandbox import CAST, Role
from services import sandbox_service
from services.rate_limiter import SlidingWindowRateLimiter
from services.sandbox_service import SANDBOX_EMAIL, SANDBOX_LECTURER_ID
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


def test_sandbox_page_is_served_under_a_strict_csp(client):
    assert_strict_page(client, "/sandbox", "sandbox.html", ("common", "charts", "sandbox-phone", "sandbox"))
    assert client.get("/static/sandbox.css").status_code == 200
    # ההדגמה לא תדרוס את הטוקן של מרצה שמחובר באותה לשונית
    assert "'classpulse:token'" not in (FRONTEND_DIR / "static" / "sandbox.js").read_text(encoding="utf-8")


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


# ==========================================
# 2. מצב הדגמה: הקמה, מגבלת קצב ובידוד
# ==========================================
class Sandbox:
    """מבקר בהדגמה: הטוקן וההדגמה שקיבל."""

    def __init__(self, client, **kwargs):
        res = client.post("/api/sandbox/bootstrap", **kwargs)
        assert res.status_code == 200, res.text
        self.client, self.data = client, res.json()
        self.token, self.session_id, self.course_id = (
            self.data["token"], self.data["session_id"], self.data["course_id"])
        self.auth = {"Authorization": f"Bearer {self.token}"}
        self.session_url = f"/api/sessions/{self.session_id}"
        self.sandbox_url = f"/api/sandbox/{self.session_id}"

    def get(self, url, **kwargs): return self.client.get(url, headers=self.auth, **kwargs)
    def post(self, url, **kwargs): return self.client.post(url, headers=self.auth, **kwargs)

    def persona(self, key):
        res = self.post(f"{self.sandbox_url}/students/{key}/checkin")
        assert res.status_code == 200, res.text
        return res.json()


def test_cast_is_forty_in_class_and_ten_cheaters():
    assert len(CAST) == 50 == len({m.key for m in CAST}) == len({m.name for m in CAST})
    assert sum(not m.is_cheater for m in CAST) == 40
    roles = [m.role for m in CAST]
    assert (roles.count(Role.COLLUDER), roles.count(Role.REMOTE), roles.count(Role.GHOST)) == (3, 4, 3)
    assert roles.count(Role.LEGIT_VPN) == 3


def test_bootstrap_creates_an_isolated_session_and_resumes_it(client, repo):
    first = Sandbox(client)
    assert re.fullmatch(r"[A-Z0-9]{6}", first.data["class_code"])
    assert [(s["persona"], s["name"], s["title"], s["checked_in"]) for s in first.data["students"]] == [
        ("dana", "דנה לוי", "סטודנטית בכיתה", False), ("yoav", "יואב רמאי", "חיבור חשוד מרחוק", False)]
    assert repo.tables["courses"][first.course_id]["lecturer_id"] == SANDBOX_LECTURER_ID
    assert len(first.get(f"{first.session_url}/attendance").json()["students"]) == 50

    resumed = Sandbox(client, headers=first.auth)
    assert (resumed.session_id, resumed.course_id) == (first.session_id, first.course_id)

    reset = Sandbox(client, headers=first.auth, json={"reset": True})
    assert reset.course_id != first.course_id
    assert first.course_id not in repo.tables["courses"]  # ההדגמה הקודמת של אותו מבקר נמחקה
    assert first.get(f"{first.session_url}/attendance").status_code == 401


def test_sandbox_data_is_not_public(client):
    sandbox = Sandbox(client)
    public = client.get("/api/sessions/active", params={"session_id": sandbox.session_id}).text
    assert sandbox.data["class_code"] not in public
    stats = client.get("/api/stats/public").json()
    assert {k: v for k, v in stats.items() if k != "avg_checkin_seconds"} == {
        "total_lecturers": 0, "active_lecturers": 0, "total_courses": 0, "total_sessions": 0,
        "total_checkins": 0, "verified_checkins": 0}


def test_public_stats_exclude_the_simulated_class(client, alice):
    _, session = alice.setup_session()
    client.post("/api/attendance/checkin", data={
        "session_id": session["id"], "class_code": session["class_code"], "student_name": "דנה לוי"})
    sandbox = Sandbox(client)
    assert sandbox.post(f"{sandbox.sandbox_url}/simulate-cheaters").status_code == 200
    stats = client.get("/api/stats/public").json()
    assert (stats["total_lecturers"], stats["total_courses"], stats["total_sessions"],
            stats["total_checkins"], stats["verified_checkins"]) == (1, 1, 1, 1, 1)


def test_bootstrap_is_rate_limited_and_resuming_is_not(client):
    sandbox = Sandbox(client)
    for _ in range(sandbox_service.RESETS_PER_MINUTE - 1):
        Sandbox(client)
    # כתובת מזויפת בכותרת מלקוח שאינו פרוקסי מהימן אינה פותחת מכסה חדשה
    for headers in ({}, {"X-Forwarded-For": "203.0.113.9"}):
        res = client.post("/api/sandbox/bootstrap", headers=headers)
        assert res.status_code == 429 and 0 < int(res.headers["retry-after"]) <= 60
    assert Sandbox(client, headers=sandbox.auth).session_id == sandbox.session_id
    refused = client.post("/api/sandbox/bootstrap", headers=sandbox.auth, json={"reset": True})
    assert refused.status_code == 429
    assert sandbox.get(f"{sandbox.session_url}/attendance").status_code == 200  # איפוס שנדחה לא מוחק


def test_rate_limit_window_slides_per_client():
    now = [1000.0]
    limiter = SlidingWindowRateLimiter(2, window_s=60, clock=lambda: now[0])
    limiter.check("a"), limiter.check("a"), limiter.check("b")
    with pytest.raises(RateLimitedError) as refused:
        limiter.check("a")
    assert refused.value.retry_after_s == 60
    now[0] += 60
    limiter.check("a")


def test_sandbox_token_cannot_reach_real_lecturers(client, alice, repo):
    course, session = alice.setup_session()
    other = Sandbox(client)
    sandbox = Sandbox(client)
    import main
    from test_api import LECTURER_ROUTES, dependencies

    before = {name: repo.rows(name) for name in ("courses", "enrollments", "sessions", "attendance", "polls")}
    # כל נתיב מרצה שקיים, מול המשאבים של מרצה אמיתי ושל מבקר אחר
    for target in ((course["id"], session["id"]), (other.course_id, other.session_id)):
        for route in LECTURER_ROUTES:
            if route.path == "/api/public-url":  # מותר להדגמה, ואינו משאב של אף אחד
                continue
            url = (route.path.replace("{course_id}", target[0]).replace("{session_id}", target[1])
                   .replace("{persona}", "dana"))
            url = re.sub(r"{\w+}", "x", url)
            for method in route.methods:
                res = sandbox.client.request(
                    method, url, headers=sandbox.auth, json={"template": "pace", "name": "x"})
                assert res.status_code in (403, 404), (method, url, res.status_code)
    assert {name: repo.rows(name) for name in before} == before
    assert main.get_current_lecturer in dependencies(LECTURER_ROUTES[0])


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/courses"), ("POST", "/api/courses"), ("GET", "/api/auth/me"), ("DELETE", "/api/courses/{course}"),
    ("POST", "/api/courses/{course}/roster"), ("POST", "/api/courses/{course}/review-homework"),
    ("POST", "/api/sessions/{session}/audit"), ("POST", "/api/sessions/{session}/summarize"),
])
def test_sandbox_token_is_denied_by_default_even_in_its_own_course(client, method, path):
    sandbox = Sandbox(client)
    url = path.format(course=sandbox.course_id, session=sandbox.session_id)
    upload = {"file": ("a.csv", b"name\nx\n", "text/csv"), "photo": ("p.jpg", b"x", "image/jpeg")}
    res = sandbox.client.request(
        method, url, headers=sandbox.auth, **({"files": upload} if "{" in path and method == "POST" else {}))
    assert res.status_code == 403, res.text


def test_sandbox_socket_only_opens_its_own_session(client, alice):
    _, session = alice.setup_session()
    sandbox = Sandbox(client)
    with client.websocket_connect(f"/ws/lecturer/{sandbox.session_id}") as socket:
        socket.send_json({"token": sandbox.token})
        assert socket.receive_json() == {"type": "ready"}
    with client.websocket_connect(f"/ws/lecturer/{session['id']}") as socket:
        socket.send_json({"token": sandbox.token})
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
        assert closed.value.code == 4404


def test_real_lecturers_cannot_use_sandbox_actions_or_the_service_account(client, alice):
    _, session = alice.setup_session()
    for action in ("simulate-cheaters", "challenge", "students/dana/checkin"):
        assert alice.post(f"/api/sandbox/{session['id']}/{action}").status_code == 403
    assert alice.get(f"/api/sessions/{session['id']}/attendance").json()["metrics"]["present_count"] == 0

    sandbox = Sandbox(client)
    assert alice.get(f"{sandbox.session_url}/attendance").status_code == 404
    taken = {"email": SANDBOX_EMAIL.upper(), "password": "password1", "name": "x"}
    assert client.post("/api/auth/register", json=taken).status_code == 400
    assert client.post("/api/auth/login", json={**taken, "email": SANDBOX_EMAIL}).status_code == 401


def test_expired_and_surplus_sandboxes_are_deleted(client, repo, monkeypatch):
    monkeypatch.setattr(sandbox_service, "MAX_SANDBOXES", 2)
    first, second = Sandbox(client), Sandbox(client)
    third = Sandbox(client)  # התקרה: הוותיקה ביותר מפנה מקום
    assert set(repo.tables["courses"]) == {second.course_id, third.course_id}

    old = (datetime.now(timezone.utc) - timedelta(seconds=sandbox_service.SANDBOX_TTL_S + 5)).isoformat()
    repo.tables["courses"][third.course_id]["created"] = old
    fourth = Sandbox(client, headers=third.auth)  # טוקן של הדגמה שפגה מקבל הדגמה חדשה
    assert fourth.course_id != third.course_id and third.course_id not in repo.tables["courses"]
    assert {r["course_id"] for r in repo.rows("enrollments")} <= set(repo.tables["courses"])


# ==========================================
# 3. הדמיית 40 + 10
# ==========================================
@pytest.mark.parametrize("checked_in_first", [(), ("dana", "yoav")])
def test_simulation_fills_the_class_and_raises_audit_mode(client, checked_in_first):
    sandbox = Sandbox(client)
    for persona in checked_in_first:
        assert sandbox.persona(persona)["status"] == "registered"

    started = time.perf_counter()
    result = sandbox.post(f"{sandbox.sandbox_url}/simulate-cheaters").json()
    assert time.perf_counter() - started < 3
    assert (result["checked_in"], result["headcount"]) == (50, 40)
    assert (len(result["legit_ids"]), len(result["cheater_ids"])) == (40, 10)
    assert sandbox.post(f"{sandbox.sandbox_url}/simulate-cheaters").json()["checked_in"] == 50

    view = sandbox.get(f"{sandbox.session_url}/attendance").json()
    assert view["metrics"]["present_count"] == 50
    assert (view["session"]["final_headcount"], view["session"]["ai_headcount"]) == (40, 40)
    audit = sandbox.get(f"{sandbox.session_url}/audit").json()
    assert (audit["audit_mode"], audit["headcount"], audit["checked_in"], audit["delta"]) == (True, 40, 50, 10)
    assert audit["collusion_pairs"]

    suspects = {s["student_name"] for s in audit["suspects"]}
    assert "יואב רמאי" in suspects and "דנה לוי" not in suspects and len(suspects) == 13
    # הטלפון של שתי הדמויות מקבל אישור כניסה גם אחרי שההדמיה רשמה אותן
    for persona in ("dana", "yoav"):
        assert sandbox.persona(persona)["student_token"]


@pytest.mark.asyncio
async def test_sandbox_challenge_catches_every_cheater_without_false_alarms(repo, tmp_path):
    facade = build_facade(repo, tmp_path)
    try:
        sandbox = await facade.bootstrap_sandbox(RequestOrigin(peer_ip="203.0.113.5"), "", False)
        sid = sandbox["session_id"]
        truth = await facade.sandbox_simulate(sid)
        poll = await facade.sandbox_poll(sid, "understood")
        assert poll["total"] == 36  # חברי הכיתה שברשת הכיתה, בלי הדמויות ובלי הרמאים
        challenge = await facade.sandbox_challenge(sid)
        yoav = next(s for s in sandbox["students"] if s["persona"] == "yoav")
        targets = {t["student_id"] for t in challenge["targets"]}
        assert yoav["student_id"] in targets and len(targets) == 13
        await facade._challenges.resolve(sid, challenge["challenge_id"])

        rows = (await facade.get_attendance(sid))["students"]
        trusted = {r["student_id"] for r in rows if r["trust_status"] in ("trusted", "verified_live")}
        assert not trusted & set(truth["cheater_ids"])   # Recall 100%
        assert set(truth["legit_ids"]) <= trusted        # בלי אזעקות שווא
    finally:
        await facade.shutdown()


def test_sandbox_brief_never_calls_the_ai_service(client, monkeypatch):
    sandbox = Sandbox(client)
    ai = client.app.state.facade._feedback._ai_brief
    monkeypatch.setattr(ai, "generate", lambda evidence: pytest.fail("the sandbox must not spend AI quota"))
    assert sandbox.post(f"{sandbox.session_url}/close").status_code == 200
    assert sandbox.post(f"{sandbox.session_url}/brief").json()["brief"]["headline"]


# ==========================================
# חבילת בדיקות המוכנות (scripts/classroom_readiness_suite.py)
# ==========================================
def load_readiness_suite():
    path = FRONTEND_DIR.parent / "scripts" / "classroom_readiness_suite.py"
    spec = importlib.util.spec_from_file_location("classroom_readiness_suite", path)
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)  # dataclass מחפש את המודול כאן
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def live_server(repo, tmp_path):
    """uvicorn אמיתי על פורט פנוי, כי חבילת הבדיקות מדברת HTTP ו-WebSocket."""
    import main
    main.app.state.facade_builder = lambda: build_facade(repo, tmp_path)
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=15)


def test_readiness_suite_passes_against_a_real_server_and_cleans_up(live_server, repo):
    suite = load_readiness_suite()
    options = suite.Options(herd=10)
    results = asyncio.run(suite.run_suites(live_server, options, selected=(1, 2, 5), log=lambda *_: None))

    assert all(r.passed for r in results), suite.render_console(results)
    assert repo.get_records("courses") == []  # גם שיעור שנשאר פתוח נסגר ונמחק


def test_readiness_suite_metrics_and_report():
    suite = load_readiness_suite()
    assert [suite.percentile(list(range(1, 101)), q) for q in (50, 95, 99)] == [50, 95, 99]
    metrics = suite.classify_metrics({"c1", "c2", "l1"}, {"c1", "c2", "c3"}, {"l1", "l2", "l3", "l4"})
    assert (metrics["recall"], metrics["precision"], metrics["fpr"]) == (2 / 3, 2 / 3, 0.25)
    assert suite.profile_for("http://localhost:8000") == "local"
    assert suite.profile_for("https://user-space.hf.space") == "cloud"
    assert Counter(kind for _, kind in suite.red_team_cast()) == {
        "legit": 37, "legit_vpn": 3, "colluder": 3, "remote": 4, "ghost": 3,
    }

    ok, bad = suite.SuiteResult("ok"), suite.SuiteResult("bad")
    ok.check("p95 < 500 ms", "12 ms", True)
    bad.check("recall >= 90%", "50%", False)
    assert ok.passed and not bad.passed and not suite.SuiteResult("nothing checked").passed
    report = suite.render_report([ok, bad], "http://x", "local", "in memory", datetime(2027, 1, 1))
    assert "1/2 suites passed" in report and "| recall >= 90% | 50% | FAIL |" in report
    assert "2027-01-01 00:00:00 UTC" in report and "in memory" in report


def test_readiness_suite_reports_an_unreachable_server(capsys):
    suite = load_readiness_suite()
    assert suite.main(["--url", "http://127.0.0.1:9", "--suites", "5"]) == 2
    assert "Cannot run against" in capsys.readouterr().err
