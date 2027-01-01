"""בדיקות HTTP מקצה לקצה: הרשאות, בידוד בין מרצים, דליפת מידע, ייצוא ו-WebSocket."""
import csv
import io
import re

import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from openpyxl import load_workbook
from starlette.websockets import WebSocketDisconnect

import main
from conftest import build_facade
from settings import FRONTEND_DIR

PUBLIC_API = {
    "/api/health", "/api/auth/register", "/api/auth/login", "/api/sessions/active",
    "/api/sessions/{session_id}/names", "/api/attendance/checkin", "/api/messages",
    "/api/polls/active", "/api/polls/vote", "/api/student/repos/compare",
    "/api/sessions/{session_id}/scan", "/api/sessions/{session_id}/challenge/{challenge_id}/respond",
    "/api/sessions/{session_id}/pulse", "/api/sessions/{session_id}/feedback", "/api/stats/public",
    "/api/sandbox/bootstrap",  # מקים קורס הדגמה זמני ומבודד בלבד, ומוגבל בקצב
}
API_ROUTES = [r for r in main.app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/")]
LECTURER_ROUTES = [r for r in API_ROUTES if r.path not in PUBLIC_API]


def dependencies(route):
    found, stack = set(), list(route.dependant.dependencies)
    while stack:
        item = stack.pop()
        found.add(item.call)
        stack.extend(item.dependencies)
    return found


def check_in(client, session, name, **extra):
    return client.post("/api/attendance/checkin", data={
        "session_id": session["id"], "class_code": session["class_code"], "student_name": name, **extra,
    })


def next_event(socket, event_type):
    """מדלג על אירועים אחרים: קוד ה-QR מתחלף כל 4 שניות, ועלול להתחלף גם באמצע בדיקה."""
    while True:
        event = socket.receive_json()
        if event["type"] == event_type:
            return event


# ---------- הרשאות ----------
def test_every_lecturer_route_declares_auth_and_ownership():
    """שומר מפני העתיד: נתיב חדש בלי בדיקת הרשאה יפיל את הבדיקה."""
    assert len(LECTURER_ROUTES) >= 20
    for route in LECTURER_ROUTES:
        deps = dependencies(route)
        assert main.get_current_lecturer in deps, route.path
        if "{course_id}" in route.path:
            assert main.get_owned_course in deps, route.path
        if "{session_id}" in route.path:
            assert main.get_owned_session in deps, route.path


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer forged.token.x"}, {"Authorization": "Basic YTpi"}])
def test_lecturer_routes_reject_unauthenticated_requests(client, headers):
    for route in LECTURER_ROUTES:
        url = re.sub(r"{\w+}", "x", route.path)
        for method in route.methods:
            assert client.request(method, url, headers=headers).status_code == 401, (method, url)


def test_lecturer_cannot_reach_another_lecturers_resources(client, alice, bob):
    course, session = alice.setup_session()
    check_in(client, session, "דנה לוי")
    poll = alice.post(f"/api/sessions/{session['id']}/polls", data={"question": "?", "options": "a,b"}).json()
    photo = {"photo": ("p.jpg", b"x", "image/jpeg")}
    roster = {"file": ("r.csv", "שם מלא\nפורץ\n".encode(), "text/csv")}
    c, s = f"/api/courses/{course['id']}", f"/api/sessions/{session['id']}"

    attempts = [
        ("GET", c, {}), ("PATCH", c, {"json": {"name": "hacked"}}), ("DELETE", c, {}),
        ("GET", f"{c}/roster", {}), ("POST", f"{c}/roster", {"files": roster}),
        ("GET", f"{c}/sessions", {}), ("POST", f"{c}/sessions", {"data": {"title": "x"}}),
        ("POST", f"{c}/review-homework", {"files": roster}), ("POST", f"{c}/repos/import", {"files": roster}),
        ("GET", f"{c}/repos/status", {}), ("GET", f"{c}/repos/compare?my_repo_url=x", {}),
        ("GET", f"{s}/attendance", {}), ("POST", f"{s}/close", {}), ("POST", f"{s}/override/x", {}),
        ("GET", f"{s}/export", {}), ("GET", f"{s}/export?format=csv", {}), ("POST", f"{s}/audit", {"files": photo}),
        ("GET", f"{s}/audit", {}), ("POST", f"{s}/challenge", {}),
        ("POST", f"{s}/headcount", {"data": {"count": 1}}),
        ("POST", f"{s}/polls", {"data": {"question": "?", "options": "a,b"}}),
        ("POST", f"{s}/polls/quick", {"json": {"template": "pace"}}), ("POST", f"{s}/polls/{poll['id']}/close", {}),
        ("GET", f"{s}/feedback/summary", {}), ("POST", f"{s}/brief", {}), ("GET", f"{s}/brief", {}),
        ("GET", f"{c}/trends", {}),
        ("POST", f"{s}/summarize", {"data": {"text": "x"}}), ("GET", f"/api/polls/{poll['id']}/results", {}),
        # פעולות ההדגמה לעולם אינן זמינות על שיעור של מרצה אחר
        *(("POST", f"/api/sandbox/{session['id']}/{action}", {"json": {"template": "pace"}})
          for action in ("simulate-cheaters", "challenge", "polls", "students/dana/checkin")),
    ]
    # כל נתיב עם מזהה של משאב חייב להופיע ברשימת הניסיונות
    scoped = {(m, r.path) for r in LECTURER_ROUTES for m in r.methods if "{" in r.path and "{job_id}" not in r.path}
    assert len(scoped) == len({(m, url.split("?")[0]) for m, url, _ in attempts})

    for method, url, kwargs in attempts:
        assert bob.request(method, url, **kwargs).status_code == 404, (method, url)
    assert bob.get("/api/courses").json() == {"courses": []}

    # אצל אליס דבר לא השתנה
    assert alice.get(c).json()["name"] == "OOP"
    assert alice.get(f"{s}/attendance").json()["session"]["status"] == "open"
    assert len(alice.get(f"{c}/roster").json()["students"]) == 2


def test_jobs_are_private_to_their_owner(client, alice, bob):
    _, session = alice.setup_session()
    job = alice.post(f"/api/sessions/{session['id']}/audit", files={"photo": ("p.jpg", b"x", "image/jpeg")}).json()
    assert bob.get(f"/api/jobs/{job['job_id']}").status_code == 404
    assert alice.get(f"/api/jobs/{job['job_id']}").status_code == 200


def test_auth_endpoints(client, alice):
    assert alice.get("/api/auth/me").json()["email"] == "alice@uni.ac.il"
    login = client.post("/api/auth/login", json={"email": "alice@uni.ac.il", "password": "password1"})
    assert login.status_code == 200 and "password_hash" not in login.text
    assert client.post("/api/auth/login", json={"email": "alice@uni.ac.il", "password": "nope"}).status_code == 401
    again = {"email": "alice@uni.ac.il", "password": "password1", "name": "A"}
    assert client.post("/api/auth/register", json=again).status_code == 409


# ---------- דליפת מידע ----------
def test_public_endpoints_never_leak_secrets(client, alice):
    course, session = alice.setup_session()
    code, sid = session["class_code"], session["id"]
    token = check_in(client, session, "דנה לוי").json()["student_token"]
    responses = [
        client.get("/api/sessions/active", params={"session_id": sid}),
        client.get("/api/sessions/active", params={"course_id": course["id"]}),
        client.get(f"/api/sessions/{sid}/names", params={"code": "WRONG1"}),
        client.get(f"/api/sessions/{sid}/names", params={"code": code}),
        client.get("/api/polls/active", params={"session_id": sid}),
        check_in(client, session, "יוסי כהן"),
        check_in(client, {**session, "class_code": "WRONG1"}, "דנה לוי"),
        client.post("/api/messages", data={"session_id": sid, "student_token": token, "text": "?"}),
    ]
    assert responses[-1].status_code == 200
    for res in responses:
        for secret in (code, "class_code", "@demo.classpulse.edu", "device_hash", "lecturer_id"):
            assert secret not in res.text, res.url
    assert responses[0].json()["session"]["course_name"] == "OOP"
    assert responses[1].json()["session"]["id"] == sid
    assert responses[2].status_code == 401
    assert responses[3].json() == {"names": ["דנה לוי", "יוסי כהן"]}


def test_questions_require_the_senders_signed_pass(client, alice):
    course, session = alice.setup_session()
    sid = session["id"]
    checked = {name: check_in(client, session, name, device_fingerprint=name).json() for name in ("דנה לוי", "יוסי כהן")}
    victim, attacker = checked["דנה לוי"], checked["יוסי כהן"]
    victim_id = victim["record"]["student_id"]
    elsewhere = alice.post(f"/api/courses/{course['id']}/sessions", data={"title": "שיעור אחר"}).json()
    other_pass = check_in(client, elsewhere, "דנה לוי", device_fingerprint="דנה לוי").json()["student_token"]

    def view():
        return alice.get(f"/api/sessions/{sid}/attendance").json()

    def ask(**identity):
        return client.post("/api/messages", data={"session_id": sid, "text": "שאלה?", **identity})

    before = view()
    signature = attacker["student_token"].rpartition(".")[2]
    for forged in (
        {"student_id": victim_id},
        {"student_id": victim_id, "student_token": ""},
        {"student_token": victim_id},
        {"student_token": f"{victim_id}.{signature}"},
        {"student_token": other_pass},
    ):
        assert ask(**forged).status_code == 401, forged
    assert view()["messages"] == [] and view()["students"] == before["students"]  # בלי שאלה ובלי זיכוי אמון

    # גם עם אישור תקף, student_id שנוסף לבקשה לא משנה את השולח
    assert ask(student_token=attacker["student_token"], student_id=victim_id).status_code == 200
    after = view()
    assert [m["student_name"] for m in after["messages"]] == ["יוסי כהן"]
    levels = {s["student_name"]: s["verification_level"] for s in after["students"]}
    assert levels == {"דנה לוי": "REGISTERED", "יוסי כהן": "VERIFIED_ACTIVE"}


def test_active_session_is_never_global(client, alice):
    alice.setup_session()
    assert client.get("/api/sessions/active").status_code == 400


def test_filter_injection_is_rejected(client, alice):
    alice.setup_session()
    res = client.get("/api/sessions/active", params={"course_id": 'x" || id!="'})
    assert res.status_code == 400


def test_caddy_does_not_expose_pocketbase():
    caddyfile = FRONTEND_DIR.parent / "Caddyfile"
    if caddyfile.exists():  # אינו קיים בתוך קונטיינר ה-backend
        assert "pocketbase:" not in caddyfile.read_text(encoding="utf-8")


# ---------- זרימת שיעור ----------
def test_checkin_is_idempotent_and_remembers_identity(client, alice):
    _, session = alice.setup_session()
    first = check_in(client, session, "דנה לוי").json()
    again = check_in(client, session, "", student_id=first["record"]["student_id"]).json()
    assert (first["status"], again["status"]) == ("registered", "already_registered")
    assert first["record"] == again["record"]

    view = alice.get(f"/api/sessions/{session['id']}/attendance").json()
    assert view["metrics"]["checkin_count"] == 1 and view["metrics"]["elapsed_seconds"] == 0
    assert [s["status"] for s in view["students"]] == ["PRESENT", "ABSENT"]


def test_course_crud(alice, repo):
    course, session = alice.setup_session()
    url = f"/api/courses/{course['id']}"
    assert alice.request("PATCH", url, json={"open_enrollment": True}).json()["open_enrollment"] is True
    assert check_in(alice.client, session, "אורח חדש").status_code == 200  # חל מיד על שיעור פתוח
    assert alice.request("PATCH", url, json={"anti_cheat_mode": "bogus"}).status_code == 400
    assert alice.request("DELETE", url).status_code == 409  # יש שיעור פתוח
    assert alice.post(f"/api/sessions/{session['id']}/close").json()["status"] == "closed"
    assert alice.request("DELETE", url).status_code == 204
    assert alice.get(url).status_code == 404
    assert alice.get(f"/api/sessions/{session['id']}/attendance").status_code == 404
    assert not any(repo.rows(c) for c in ("enrollments", "sessions", "attendance"))


def test_shutdown_saves_pending_checkins(repo, tmp_path):
    from conftest import LecturerClient
    from fastapi.testclient import TestClient
    main.app.state.facade_builder = lambda: build_facade(repo, tmp_path)
    with TestClient(main.app) as client:
        _, session = LecturerClient(client, "a@b.co").setup_session()
        repo.write_delay_s = 0.1
        assert check_in(client, session, "דנה לוי").status_code == 200
        assert repo.rows("attendance") == []  # התשובה חזרה לפני הכתיבה
    assert len(repo.rows("attendance")) == 1


def test_demo_data_is_seeded_once(repo, tmp_path):
    for _ in range(2):
        build_facade(repo, tmp_path, seed_demo=True)
    assert [r["email"] for r in repo.rows("lecturers")] == ["demo@classpulse.edu"]
    assert len(repo.rows("courses")) == 1 and len(repo.rows("enrollments")) == 60


# ---------- ייצוא ----------
def test_moodle_csv_export(client, alice):
    _, session = alice.setup_session(names=("דנה לוי", "=HYPERLINK(1)"))
    check_in(client, session, "דנה לוי")
    res = alice.get(f"/api/sessions/{session['id']}/export", params={"format": "csv"})

    assert res.headers["content-type"] == "text/csv; charset=utf-8"
    assert ".csv" in res.headers["content-disposition"]
    assert res.content.startswith(b"\xef\xbb\xbf")
    present, absent = csv.DictReader(io.StringIO(res.content.decode("utf-8-sig")))
    assert list(present) == ["Email address", "Full name", "Groups", "Status", "Grade", "Scan time",
                             "Verification level", "Trust status", "Trust score"]
    # הרישום בבדיקה נעשה בהקלדת הקוד ולא בסריקה חיה, ולכן הציון ירד. הציון בקורס אינו מושפע
    assert (present["Verification level"], present["Trust status"], present["Trust score"]) == (
        "REGISTERED", "suspicious", "55")
    assert absent["Trust score"] == ""
    assert (present["Email address"], present["Full name"]) == ("s0@demo.classpulse.edu", "דנה לוי")
    assert (present["Status"], present["Grade"]) == ("P", "100")
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", present["Scan time"])
    assert (absent["Status"], absent["Grade"], absent["Scan time"]) == ("A", "0", "")
    assert absent["Full name"] == "'=HYPERLINK(1)"  # לא ירוץ כנוסחה אצל המרצה


def test_excel_export(client, alice, tmp_path):
    _, session = alice.setup_session()
    check_in(client, session, "דנה לוי")
    (tmp_path / f"{session['id']}.jpg").write_bytes(b"not an image")  # לא מפיל את הייצוא
    res = alice.get(f"/api/sessions/{session['id']}/export")
    rows = list(load_workbook(io.BytesIO(res.content)).active.iter_rows(values_only=True))
    assert rows[1][:5] == ("דנה לוי", "s0@demo.classpulse.edu", "1", "PRESENT", "REGISTERED")
    assert rows[0][-2:] == ("Trust_Status", "Evidence")
    assert rows[1][5] == 55 and rows[1][-2] == "suspicious" and "QR" in rows[1][-1]
    assert rows[2][3] == "ABSENT"
    assert alice.get(f"/api/sessions/{session['id']}/export?format=pdf").status_code == 422


# ---------- WebSocket ----------
def test_lecturer_socket_streams_checkins(client, alice):
    _, session = alice.setup_session()
    with client.websocket_connect(f"/ws/lecturer/{session['id']}") as socket:
        socket.send_json({"token": alice.token})
        assert socket.receive_json() == {"type": "ready"}
        check_in(client, session, "דנה לוי")
        event = next_event(socket, "attendance")
    assert event["student"]["student_name"] == "דנה לוי" and event["metrics"]["checkin_count"] == 1


@pytest.mark.parametrize("who,code", [("bob", 4404), ("forged", 4401), ("garbage", 4401)])
def test_lecturer_socket_rejects_strangers(client, alice, bob, who, code):
    _, session = alice.setup_session()
    hello = {"bob": {"token": bob.token}, "forged": {"token": "a.b.c"}, "garbage": []}[who]
    with client.websocket_connect(f"/ws/lecturer/{session['id']}") as socket:
        socket.send_json(hello)
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
    assert closed.value.code == code


def test_student_socket_gets_polls_only(client, alice):
    _, session = alice.setup_session()
    with client.websocket_connect(f"/ws/student/{session['id']}") as socket:
        assert socket.receive_json() == {"type": "poll", "poll": None}
        check_in(client, session, "דנה לוי")
        alice.post(f"/api/sessions/{session['id']}/polls", data={"question": "ברור?", "options": "כן,לא"})
        assert socket.receive_json()["poll"]["question"] == "ברור?"


def test_all_sockets_are_covered():
    assert {r.path for r in main.app.routes if isinstance(r, APIWebSocketRoute)} == {
        "/ws/lecturer/{session_id}", "/ws/student/{session_id}",
    }


def test_manual_headcount_activates_audit_mode(alice):
    _, session = alice.setup_session()
    s = f"/api/sessions/{session['id']}"
    for name in ("דנה לוי", "יוסי כהן"):
        res = alice.client.post("/api/attendance/checkin", data={
            "session_id": session["id"], "class_code": session["class_code"], "student_name": name,
        })
        assert res.status_code == 200, res.text

    audit = alice.post(f"{s}/headcount", data={"count": 1}).json()
    assert (audit["audit_mode"], audit["headcount"], audit["delta"]) == (True, 1, 1)
    assert audit["suspects"]
    assert alice.post(f"{s}/headcount", data={"count": -1}).status_code == 422
    assert alice.post(f"{s}/close").json()["final_headcount"] == 1  # סגירה בלי מספר שומרת את הספירה
    assert alice.post(f"{s}/headcount", data={"count": 2}).status_code >= 400
