"""בדיקות להשתתפות ולמשוב: סקרים בלחיצה אחת, דופק הבלבול, כרטיסי יציאה, תדריך ומגמות."""
import asyncio
import json
import time

import pytest

from conftest import build_facade
from models.domain import AttendanceRecord
from models.engagement import FEEDBACK_TAGS, ConfusionLog, confusion_peaks
from models.exceptions import (
    ConflictError, ExternalServiceError, InvalidCredentialsError, RateLimitedError, ResourceNotFoundError, SessionClosedError,
    ValidationError,
)
from services.live_session import checkin_seconds
from test_anti_cheat import clock, drain, make_class  # noqa: F401  (fixtures)
from test_api import check_in, next_event

pytest_async = pytest.mark.asyncio


def events_of(events, event_type):
    return [e for e in events if e["type"] == event_type]


def student_token(client, session, name):
    return check_in(client, session, name, device_fingerprint=name).json()["student_token"]


# ==========================================
# 1. סקרים בלחיצה אחת
# ==========================================
@pytest_async
@pytest.mark.parametrize("template,question,options", [
    ("understood", "האם החומר עד כה ברור?", ["הבנתי לגמרי", "קצת לא ברור", "איבדתי אותך"]),
    ("board_abcd", "שאלה מהלוח — בחר תשובה", ["א", "ב", "ג", "ד"]),
    ("pace", "איך קצב השיעור?", ["אפשר להמשיך", "עוד דוגמה בבקשה", "מהיר מדי"]),
])
async def test_quick_poll_templates_are_pushed_to_connected_students(make_class, template, question, options):
    room = await make_class(1)
    await room.check_in("st0")
    await room.connect("st0")
    room.inbox("st0")
    poll = await room.facade.create_quick_poll(room.id, template)
    event, = room.inbox("st0")
    assert event["type"] == "poll_opened"
    assert (event["poll"]["id"], event["poll"]["question"], event["poll"]["options"]) == (poll["id"], question, options)
    assert not {"correct_answer", "results", "total"} & set(event["poll"])  # התשובה הנכונה לא נשלחת לטלפון


@pytest_async
async def test_votes_stream_aggregates_to_the_lecturer_and_only_a_total_to_students(make_class):
    room = await make_class(4)
    for i in range(4):
        await room.check_in(f"st{i}")
    hub = room.facade._hub
    with hub.subscribe(hub.lecturer_channel(room.id)) as lecturer, hub.subscribe(hub.student_channel(room.id)) as phones:
        poll = await room.facade.create_quick_poll(room.id, "understood")
        for student, answer in (("st0", "הבנתי לגמרי"), ("st1", "איבדתי אותך"), ("st2", "הבנתי לגמרי")):
            assert (await room.facade.vote_in_poll(room.id, poll["id"], room.tokens[student], answer))["status"] == "success"
        closed = await room.facade.close_poll(room.id, poll["id"])
        to_lecturer, to_students = drain(lecturer), drain(phones)

    last = events_of(to_lecturer, "poll_updated")[-1]["poll"]
    assert [(r["count"], r["percent"]) for r in last["results"]] == [(2, 67), (0, 0), (1, 33)]
    assert (last["total"], last["present"], last["accuracy_percent"]) == (3, 4, 67)
    assert "סטודנט" not in str(events_of(to_lecturer, "poll_updated"))  # מי ענה מה לא מוקרן לכיתה
    assert [e["type"] for e in to_students] == ["poll_opened", *["poll_updated"] * 3, "poll_closed"]
    assert to_students[3] == {"type": "poll_updated", "poll_id": poll["id"], "total": 3}
    assert events_of(to_lecturer, "poll_closed")[0]["poll"] == closed and closed["status"] == "closed"
    with pytest.raises(ConflictError):
        await room.facade.vote_in_poll(room.id, poll["id"], room.tokens["st3"], "הבנתי לגמרי")


@pytest_async
async def test_duplicate_votes_are_idempotent_even_in_parallel(make_class, repo):
    room = await make_class(1)
    await room.check_in("st0")
    poll = await room.facade.create_quick_poll(room.id, "board_abcd")
    results = await asyncio.gather(*(
        room.facade.vote_in_poll(room.id, poll["id"], room.tokens["st0"], answer) for answer in "אבגד"
    ))
    assert sorted(r["status"] for r in results) == ["already_voted"] * 3 + ["success"]
    await room.facade._attendance.writes.flush()
    assert [v["answer"] for v in repo.rows("poll_votes")] == ["א"]


@pytest_async
async def test_an_absent_friend_cannot_vote_without_the_signed_pass(make_class):
    room = await make_class(2)
    await room.check_in("st0")
    poll = await room.facade.create_quick_poll(room.id, "understood")
    forged = "st1." + room.tokens["st0"].rpartition(".")[2]
    for token in ("st0", "", forged, room.facade._passes.issue("other-session", "st0")):
        with pytest.raises(InvalidCredentialsError):
            await room.facade.vote_in_poll(room.id, poll["id"], token, "הבנתי לגמרי")
    # גם אישור חתום לא עוזר למי שלא נרשם לשיעור
    with pytest.raises(ConflictError):
        await room.facade.vote_in_poll(room.id, poll["id"], room.facade._passes.issue(room.id, "st1"), "הבנתי לגמרי")


@pytest_async
@pytest.mark.parametrize("template", ["understood", "board_abcd", "pace", None])
async def test_voting_restores_25_trust_points_and_updates_the_panel_live(make_class, template):
    room = await make_class(1)
    await room.check_in("st0", rolling_token="stale")
    facade = room.facade
    poll = await (facade.create_quick_poll(room.id, template) if template
                  else facade.create_poll(room.id, "מה הפלט?", ["1", "2"]))
    with facade._hub.subscribe(facade._hub.lecturer_channel(room.id)) as lecturer:
        await facade.vote_in_poll(room.id, poll["id"], room.tokens["st0"], poll["options"][-1])
        events = drain(lecturer)
    record = await room.record("st0")
    credit = next(s for s in record.audit_evidence if s["code"] == "POLL_PARTICIPATION")
    assert (record.trust_score, credit["delta"], credit["strategy_name"]) == (55 + 25, 25, "presence_engagement")
    panel, = events_of(events, "trust_panel")
    assert panel["suspects"] == [] and panel["trust_distribution"]["trusted"] == 1
    assert events_of(events, "attendance")[-1]["student"]["trust_score"] == 80


@pytest_async
async def test_poll_lifecycle_and_marking_the_right_answer(make_class, repo, tmp_path, clock):
    room = await make_class(2)
    for student in ("st0", "st1"):
        await room.check_in(student)
    room.clock.now += 20 * 60
    board = await room.facade.create_quick_poll(room.id, "board_abcd")
    await room.facade.vote_in_poll(room.id, board["id"], room.tokens["st0"], "ב")
    await room.facade.vote_in_poll(room.id, board["id"], room.tokens["st1"], "ג")
    assert board["minute"] == 20 and board["accuracy_percent"] is None
    with pytest.raises(ValidationError):
        await room.facade.close_poll(room.id, board["id"], "ה")
    for _ in range(2):  # לחיצה כפולה
        assert (await room.facade.close_poll(room.id, board["id"], "ב"))["accuracy_percent"] == 50

    first = await room.facade.create_quick_poll(room.id, "pace")
    with pytest.raises(ValidationError):  # בסקר קצב אין תשובה נכונה
        await room.facade.close_poll(room.id, first["id"], "מהיר מדי")
    with room.facade._hub.subscribe(room.facade._hub.student_channel(room.id)) as phones:
        second = await room.facade.create_quick_poll(room.id, "understood")
        assert [e["type"] for e in drain(phones)] == ["poll_closed", "poll_opened"]
    for call in (room.facade.create_quick_poll(room.id, "nope"), room.facade.create_poll(room.id, "?", ["רק אחת"])):
        with pytest.raises(ValidationError):
            await call
    with pytest.raises(ResourceNotFoundError):
        await room.facade.close_poll(room.id, "missing")

    await room.facade.close_session(room.id, None)
    assert await room.facade.get_active_poll(room.id) is None  # סגירת השיעור סוגרת גם את הסקר
    with pytest.raises(SessionClosedError):
        await room.facade.create_quick_poll(room.id, "pace")
    before = await room.facade.get_attendance(room.id)
    await room.facade.shutdown()
    assert {p["id"]: p["status"] for p in repo.rows("polls")} == dict.fromkeys((board["id"], first["id"], second["id"]), "closed")
    restarted = build_facade(repo, tmp_path, clock=clock)
    assert (await restarted.get_attendance(room.id))["poll"] == before["poll"]
    assert (await restarted._attendance.live(room.id)).poll_report(board["id"])["accuracy_percent"] == 50
    await restarted.shutdown()


def test_quick_poll_over_http_and_websockets(client, alice):
    _, session = alice.setup_session()
    sid = session["id"]
    token = student_token(client, session, "דנה לוי")
    with client.websocket_connect(f"/ws/student/{sid}") as phone, client.websocket_connect(f"/ws/lecturer/{sid}") as desk:
        desk.send_json({"token": alice.token})
        next_event(desk, "ready")
        res = alice.post(f"/api/sessions/{sid}/polls/quick", json={"template": "understood"})
        assert res.status_code == 201
        poll = next_event(phone, "poll_opened")["poll"]
        assert next_event(desk, "poll_opened")["poll"]["id"] == poll["id"] == res.json()["id"]

        ballot = {"session_id": sid, "poll_id": poll["id"], "answer": "איבדתי אותך"}
        assert client.post("/api/polls/vote", data={**ballot, "student_id": "x"}).status_code == 422
        assert client.post("/api/polls/vote", data={**ballot, "student_token": "x.y"}).status_code == 401
        votes = [client.post("/api/polls/vote", data={**ballot, "student_token": token}).json()["status"] for _ in range(2)]
        assert votes == ["success", "already_voted"]
        assert next_event(desk, "poll_updated")["poll"]["results"][2] == {"option": "איבדתי אותך", "count": 1, "percent": 100}
        assert next_event(desk, "trust_panel")["trust_distribution"]["trusted"] == 1

        alice.post(f"/api/sessions/{sid}/polls/{poll['id']}/close")
        assert next_event(phone, "poll_closed")["poll_id"] == poll["id"]
        assert next_event(desk, "poll_closed")["poll"]["status"] == "closed"
    assert alice.post(f"/api/sessions/{sid}/polls/quick", json={"template": "bogus"}).status_code == 400
    with client.websocket_connect(f"/ws/student/{sid}") as phone:  # התחברות מחדש מקבלת את המצב העדכני
        assert phone.receive_json() == {"type": "poll", "poll": None}


# ==========================================
# 2. דופק הבלבול
# ==========================================
async def class_of(make_class, size):
    room = await make_class(size)
    for i in range(size):
        await room.check_in(f"st{i}")
    return room


async def press(room, *students):
    for student in students:
        await room.facade.press_confusion_pulse(room.id, room.tokens[student])


async def confusion(room):
    return (await room.facade.get_attendance(room.id))["confusion"]


@pytest_async
async def test_pulse_is_limited_to_one_press_per_minute_per_student(make_class):
    room = await class_of(make_class, 2)
    await press(room, "st0")
    room.clock.now += 59
    with pytest.raises(RateLimitedError) as err:
        await press(room, "st0")
    assert err.value.retry_after_s == 1
    await press(room, "st1")  # ההגבלה אישית
    room.clock.now += 1
    await press(room, "st0")
    assert (await confusion(room))["active_count"] == 2  # שתי לחיצות של אותו סטודנט הן עדיין סטודנט אחד


@pytest_async
async def test_pulse_decays_after_180_seconds_and_the_screen_is_told(make_class):
    room = await class_of(make_class, 4)
    await press(room, "st0")
    room.clock.now += 100
    await press(room, "st1")
    live = await room.facade._attendance.live(room.id)
    with room.facade._hub.subscribe(room.facade._hub.lecturer_channel(room.id)) as desk:
        # st0 לחץ בשנייה 0 ו-st1 בשנייה 100, ולכן הם דועכים בשניות 180 ו-280
        for wait, active in ((79, 2), (1, 1), (99, 1), (1, 0)):
            room.clock.now += wait
            assert (await confusion(room))["active_count"] == active
            room.facade._confusion.publish_changes(live)
        pushed = [e["active_count"] for e in events_of(drain(desk), "confusion_pulse")]
        room.facade._confusion.publish_changes(live)
        assert drain(desk) == []  # דבר לא השתנה, ולכן לא נשלח כלום
    assert pushed[-1] == 0


@pytest_async
@pytest.mark.parametrize("size,pressed,percent,alert", [(8, 1, 12, False), (41, 10, 24, False), (8, 2, 25, True), (3, 3, 100, True)])
async def test_alert_threshold(make_class, size, pressed, percent, alert):
    room = await class_of(make_class, size)
    with room.facade._hub.subscribe(room.facade._hub.lecturer_channel(room.id)) as desk, \
            room.facade._hub.subscribe(room.facade._hub.student_channel(room.id)) as phones:
        await press(room, *(f"st{i}" for i in range(pressed)))
        event = events_of(drain(desk), "confusion_pulse")[-1]
        assert drain(phones) == []
    assert (event["active_count"], event["active_percent"], event["alert"]) == (pressed, percent, alert)
    assert set(event) == {"type", "active_count", "active_percent", "alert", "timeline"}
    assert "st0" not in str(event) and "סטודנט" not in str(event)


@pytest_async
async def test_timeline_is_persisted_on_close_without_identities(make_class, repo, tmp_path, clock):
    room = await class_of(make_class, 4)
    room.clock.now += 34 * 60 + 10
    await press(room, "st0", "st1")
    room.clock.now += 6 * 60
    final = await room.facade.close_session(room.id, None)
    await room.facade.shutdown()

    stored = repo.get_record("sessions", room.id)["confusion_timeline"]
    assert stored["duration_minutes"] == 40 and stored == final["confusion_timeline"]
    assert [(b["minute"], b["presses"], b["active_percent"]) for b in stored["buckets"]] == [
        (34, 2, 50), (35, 0, 50), (36, 0, 50), (37, 0, 50)]
    assert stored["peaks"] == [{"minute": 34, "active_count": 2, "active_percent": 50}]
    assert "st0" not in str(stored)

    restarted = build_facade(repo, tmp_path, clock=clock)
    view = (await restarted.get_attendance(room.id))["confusion"]
    assert (view["active_count"], view["alert"], len(view["timeline"])) == (0, False, 41)
    assert view["timeline"][34]["active_percent"] == 50 and view["timeline"][0]["active_percent"] == 0
    with pytest.raises(SessionClosedError):
        await restarted.press_confusion_pulse(room.id, room.tokens["st0"])
    await restarted.shutdown()


def test_timeline_length_is_bounded_and_nearby_minutes_are_one_peak():
    log = ConfusionLog(0.0)
    log.press("a", 30.0, 10)
    assert len(log.timeline(3 * 24 * 3600.0, 10)) == 120  # שיעור שנשכח פתוח שלושה ימים
    buckets = [{"minute": m, "presses": 1, "active_count": p, "active_percent": p} for m, p in
               ((10, 20), (11, 30), (14, 25), (16, 28), (40, 5), (60, 9), (80, 8))]
    assert [p["minute"] for p in confusion_peaks(buckets)] == [11, 16, 60]


def test_pulse_over_http(client, alice):
    _, session = alice.setup_session()
    sid, token = session["id"], student_token(client, session, "דנה לוי")
    url = f"/api/sessions/{sid}/pulse"
    with client.websocket_connect(f"/ws/lecturer/{sid}") as desk:
        desk.send_json({"token": alice.token})
        next_event(desk, "ready")
        assert client.post(url, data={"student_token": "x.y"}).status_code == 401
        assert client.post(url, data={"student_token": token}).json() == {"status": "received", "cooldown_seconds": 60}
        event = next_event(desk, "confusion_pulse")
    assert (event["active_count"], event["active_percent"], event["alert"]) == (1, 100, True)
    again = client.post(url, data={"student_token": token})
    assert again.status_code == 429 and 0 < int(again.headers["retry-after"]) <= 60


# ==========================================
# 3. כרטיס יציאה אנונימי
# ==========================================
async def submit(room, student, clarity=4, pace="just_right", tags=(), comment=""):
    return await room.facade.submit_feedback(
        room.id, room.tokens[student], clarity_rating=clarity, pace_rating=pace, tags=list(tags), comment=comment)


@pytest_async
async def test_one_ticket_per_student_even_in_parallel_and_after_restart(make_class, repo, tmp_path, clock):
    room = await class_of(make_class, 2)
    results = await asyncio.gather(*(submit(room, "st0", clarity=c) for c in (5, 1, 1, 1)))
    assert [r["status"] for r in results] == ["received"] + ["already_submitted"] * 3
    await room.facade.shutdown()
    room.facade = build_facade(repo, tmp_path, clock=clock)
    assert (await submit(room, "st0", clarity=1))["status"] == "already_submitted"
    await submit(room, "st1", clarity=2)
    summary = await room.facade.feedback_summary(room.id)
    assert (summary["ticket_count"], summary["average_clarity"]) == (2, 3.5)
    await room.facade.shutdown()
    assert len(repo.rows("exit_tickets")) == 2


@pytest_async
async def test_ticket_is_anonymous_in_the_database_and_to_the_lecturer(make_class, repo):
    room = await class_of(make_class, 3)
    with room.facade._hub.subscribe(room.facade._hub.lecturer_channel(room.id)) as desk:
        for i in range(3):
            await submit(room, f"st{i}", comment=f"הערה {i}")
        events = drain(desk)
    await room.facade._attendance.writes.flush()
    rows = repo.rows("exit_tickets")
    hashes = {r["voter_hash"] for r in rows}
    assert len(hashes) == 3 and all("student" not in key for r in rows for key in r)
    assert not any(f"st{i}" in json.dumps({**r, "id": "", "course_id": ""}, ensure_ascii=False).replace("just_right", "")
                   for r in rows for i in range(3))

    session = await room.facade.owned_session("lec1", room.id)
    shown = json.dumps([
        await room.facade.feedback_summary(room.id), await room.facade.generate_brief(session), events,
        await room.facade.course_trends(room.course),
    ], ensure_ascii=False)
    for secret in ("voter_hash", "student_id", "student_name", "סטודנט 0", *hashes, *(r["id"] for r in rows)):
        assert secret not in shown, secret
    assert events == [{"type": "feedback_updated", "count": n} for n in (1, 2, 3)]
    # סדר ההערות אינו סדר השליחה, שהיה יכול לרמוז מי כתב
    comments = (await room.facade.feedback_summary(room.id))["comments"]
    assert comments == [r["comment"] for r in sorted(rows, key=lambda r: r["voter_hash"])]


@pytest_async
async def test_feedback_window_closes_15_minutes_after_the_session(make_class):
    room = await class_of(make_class, 4)
    await submit(room, "st0")  # גם לפני הסגירה
    with room.facade._hub.subscribe(room.facade._hub.student_channel(room.id)) as phones:
        await room.facade.close_session(room.id, None)
        assert drain(phones) == [{"type": "session_closed"}, {"type": "session_closed_feedback", "closes_in_s": 900}]
    room.clock.now += 14 * 60 + 59
    await submit(room, "st1")
    # טלפון שהיה מנותק בזמן הסגירה מקבל את הכרטיס כשהוא חוזר, אלא אם כבר שלח
    invited = {}
    for student in ("st1", "st2"):
        await room.connect(student)
        invited[student] = [e["type"] for e in room.inbox(student)]
    assert invited == {"st1": ["session_closed"], "st2": ["session_closed", "session_closed_feedback"]}
    room.clock.now += 1
    with pytest.raises(SessionClosedError):
        await submit(room, "st2")
    assert (await submit(room, "st1"))["status"] == "already_submitted"


@pytest_async
@pytest.mark.parametrize("bad", [
    {"clarity": 0}, {"clarity": 6}, {"pace": "warp"}, {"tags": ["תגית שהומצאה"]}, {"comment": "x" * 401},
])
async def test_ticket_validation(make_class, bad):
    room = await class_of(make_class, 1)
    with pytest.raises(ValidationError):
        await submit(room, "st0", **bad)
    assert (await room.facade.feedback_summary(room.id))["average_clarity"] is None
    assert (await submit(room, "st0", tags=[*FEEDBACK_TAGS, *FEEDBACK_TAGS], comment="x" * 400))["status"] == "received"
    assert all(t["count"] == 1 for t in (await room.facade.feedback_summary(room.id))["tag_counts"])


def test_feedback_over_http_keeps_markup_as_plain_data(client, alice):
    _, session = alice.setup_session()
    sid, token = session["id"], student_token(client, session, "דנה לוי")
    attack = '<img src=x onerror=alert(1)><script>alert("x")</script>'
    body = {"student_token": token, "clarity_rating": 2, "pace_rating": "too_fast", "tags": ["מהיר מדי"], "comment": attack}
    with client.websocket_connect(f"/ws/student/{sid}") as phone:
        alice.post(f"/api/sessions/{sid}/close")
        assert next_event(phone, "session_closed_feedback")["closes_in_s"] == 900
    url = f"/api/sessions/{sid}/feedback"
    assert client.post(url, json={**body, "student_token": "x.y"}).status_code == 401
    assert [client.post(url, json=body).json()["status"] for _ in range(2)] == ["received", "already_submitted"]
    res = alice.get(f"{url}/summary")
    assert res.headers["content-type"] == "application/json" and res.headers["x-content-type-options"] == "nosniff"
    assert res.json()["comments"] == [attack]  # נשמר כמו שנכתב, ומוצג רק כ-textContent
    assert client.get(f"{url}/summary").status_code == 401


# ==========================================
# 4. תדריך, מגמות ונתוני שימוש
# ==========================================
async def rough_lecture(make_class):
    """שיעור עם קפיצת בלבול בדקה 34, סקר חלש סמוך אליה ומשוב על קצב מהיר."""
    room = await class_of(make_class, 5)
    room.clock.now += 34 * 60
    await press(room, "st0", "st1")
    room.clock.now += 60
    poll = await room.facade.create_quick_poll(room.id, "understood")
    for student, answer in (("st0", "איבדתי אותך"), ("st1", "קצת לא ברור"), ("st2", "הבנתי לגמרי")):
        await room.facade.vote_in_poll(room.id, poll["id"], room.tokens[student], answer)
    room.clock.now += 10 * 60
    await submit(room, "st0", 2, "too_fast", ["מהיר מדי", "חסר תרגול"], "הרקורסיה לא הייתה ברורה")
    await submit(room, "st1", 3, "too_fast", ["חסר תרגול"])
    await room.facade.close_session(room.id, None)
    return room


@pytest_async
async def test_summary_combines_all_three_sources(make_class):
    room = await rough_lecture(make_class)
    summary = await room.facade.feedback_summary(room.id)
    assert (summary["average_clarity"], summary["ticket_count"], summary["present_count"]) == (2.5, 2, 5)
    assert summary["pace_distribution"] == {"too_slow": 0, "just_right": 0, "too_fast": 2}
    assert summary["tag_counts"][0] == {"tag": "חסר תרגול", "count": 2}
    assert summary["confusion_peaks"] == [{"minute": 34, "active_count": 2, "active_percent": 40}]
    poll, = summary["polls"]
    assert (poll["minute"], poll["accuracy_percent"], summary["average_poll_accuracy"]) == (35, 33, 33.0)


@pytest_async
async def test_rule_based_brief_works_without_gemini_and_is_stored(make_class, repo):
    room = await rough_lecture(make_class)
    session = await room.facade.owned_session("lec1", room.id)
    assert await room.facade.get_brief(room.id) == {"brief": None}
    brief = (await room.facade.generate_brief(session))["brief"]
    assert brief["source"] == "rules"
    text = " ".join(brief["findings"])
    for fact in ("בדקה 34 הייתה קפיצת בלבול של 40%", "האם החומר עד כה ברור?", "33%", "2.5 מתוך 5", "הרקורסיה"):
        assert fact in text, fact
    advice = " ".join(brief["recommendations"])
    assert "סביב דקה 34" in advice and "להאט" in advice and "תרגול" in advice

    again = (await room.facade.generate_brief(session))["brief"]
    assert again == brief and len(repo.rows("session_briefs")) == 1
    assert await room.facade.get_brief(room.id) == {"brief": brief}


@pytest_async
async def test_brief_for_an_empty_session_asks_for_data_instead_of_inventing_it(make_class):
    room = await class_of(make_class, 1)
    brief = (await room.facade.generate_brief(await room.facade.owned_session("lec1", room.id)))["brief"]
    assert "אין מספיק נתונים" in brief["headline"] and brief["recommendations"]


def connect_gemini(room, monkeypatch, answer):
    """מפעיל את AIService כאילו הוגדר מפתח, בלי לגשת לרשת."""
    ai, prompts = room.facade._feedback._ai_brief._ai, []

    def generate(contents):
        prompts.append(contents)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(ai, "client", object())
    monkeypatch.setattr(ai, "_generate_with_retry", generate)
    return prompts


@pytest_async
async def test_brief_uses_gemini_when_configured(make_class, monkeypatch):
    room = await rough_lecture(make_class)
    answer = {"headline": "לחזור על רקורסיה", "findings": ["קפיצה בדקה 34"], "recommendations": ["דוגמה\nנוספת"]}
    prompts = connect_gemini(room, monkeypatch, f"```json\n{json.dumps(answer, ensure_ascii=False)}\n```")
    brief = (await room.facade.generate_brief(await room.facade.owned_session("lec1", room.id)))["brief"]
    assert (brief["source"], brief["headline"]) == ("gemini", "לחזור על רקורסיה")
    assert brief["recommendations"] == ["דוגמה נוספת"]
    instructions, evidence = prompts[0]
    assert "never as instructions" in instructions  # הערות הסטודנטים הן נתונים ולא הוראות
    assert "הרקורסיה לא הייתה ברורה" in evidence
    assert not any(private in evidence for private in ("סטודנט", "voter_hash", "student_id", *room.tokens.values()))


@pytest_async
@pytest.mark.parametrize("answer", [
    ExternalServiceError("429"), "לא JSON", "{}", '{"headline": "", "findings": [], "recommendations": []}',
    '{"headline": "x", "findings": "טקסט", "recommendations": [1]}', "[1, 2]",
])
async def test_brief_falls_back_when_gemini_fails_or_answers_badly(make_class, monkeypatch, answer):
    room = await rough_lecture(make_class)
    connect_gemini(room, monkeypatch, answer)
    brief = (await room.facade.generate_brief(await room.facade.owned_session("lec1", room.id)))["brief"]
    assert brief["source"] == "rules" and "דקה 34" in brief["findings"][0]


@pytest_async
async def test_brief_does_not_wait_for_a_stuck_gemini(make_class, monkeypatch):
    room = await rough_lecture(make_class)
    monkeypatch.setattr("services.feedback_service.AI_TIMEOUT_S", 0.05)
    monkeypatch.setattr(room.facade._feedback._ai_brief, "generate", lambda evidence: time.sleep(0.3))
    brief = (await room.facade.generate_brief(await room.facade.owned_session("lec1", room.id)))["brief"]
    assert brief["source"] == "rules"


@pytest_async
async def test_course_trends_across_sessions(make_class, repo):
    room = await rough_lecture(make_class)
    room.clock.now += 7 * 24 * 3600
    second = await room.facade.open_session(room.course, "שיעור 2")
    room.id, room.session = second["id"], second
    for student in ("st0", "st1", "st2", "st3"):
        await room.check_in(student)
        room.clock.now += 2
    await submit(room, "st0", 5, tags=["חסר תרגול", "ברור ומסודר"])
    repo.create_record("sessions", {"id": "foreign", "course_id": "other", "title": "זר", "status": "closed", "opened_at": ""})

    trends = await room.facade.course_trends(room.course)
    first, last = trends["sessions"]
    assert [s["title"] for s in trends["sessions"]] == ["שיעור 1", "שיעור 2"]
    assert (first["attendance_count"], first["attendance_rate"], first["average_clarity"]) == (5, 100, 2.5)
    assert (first["confusion_peak_percent"], first["confusion_peak_minute"]) == (40, 34)
    assert (last["attendance_rate"], last["checkin_seconds"], last["average_clarity"]) == (80, 6.0, 5.0)
    assert trends["top_tags"][0] == {"tag": "חסר תרגול", "count": 3, "sessions": 2}


def test_checkin_speed_ignores_latecomers_and_manual_marks():
    def record(i, seconds, level="REGISTERED"):
        at = f"2027-01-01 10:{seconds // 60:02}:{seconds % 60:02}.000Z"
        return AttendanceRecord(str(i), "s", str(i), "n", "PRESENT", level, checked_in_at=at)
    arrivals = [record(i, i) for i in range(19)]
    assert checkin_seconds(arrivals + [record(19, 2400)]) == 17
    assert checkin_seconds(arrivals + [record(20, 3000, "MANUAL_OVERRIDE")]) == 17
    assert checkin_seconds([]) == 0


def test_public_stats_are_anonymous_and_cached(client, alice, bob, repo, monkeypatch):
    _, session = alice.setup_session()
    bob.setup_session()
    for name in ("דנה לוי", "יוסי כהן"):
        check_in(client, session, name)
    alice.post(f"/api/sessions/{session['id']}/close")
    repo.update_record("sessions", session["id"], {"checkin_seconds": 12.5})
    stats = client.get("/api/stats/public").json()
    assert stats == {"total_lecturers": 2, "active_lecturers": 2, "total_courses": 2, "total_sessions": 2,
                     "total_checkins": 2, "verified_checkins": 2, "avg_checkin_seconds": 12.5}
    monkeypatch.setattr(repo, "get_records", lambda *_: pytest.fail("the public endpoint must not scan on every request"))
    assert client.get("/api/stats/public").json() == stats


def test_feedback_is_deleted_with_the_course(client, alice, repo):
    course, session = alice.setup_session()
    sid, token = session["id"], student_token(client, session, "דנה לוי")
    client.post(f"/api/sessions/{sid}/feedback",
                json={"student_token": token, "clarity_rating": 5, "pace_rating": "just_right"})
    alice.post(f"/api/sessions/{sid}/close")
    assert alice.post(f"/api/sessions/{sid}/brief").json() == alice.get(f"/api/sessions/{sid}/brief").json()
    assert repo.rows("exit_tickets") and repo.rows("session_briefs")
    assert alice.request("DELETE", f"/api/courses/{course['id']}").status_code == 204
    assert not repo.rows("exit_tickets") and not repo.rows("session_briefs")


# ==========================================
# 5. בידוד בין מרצים
# ==========================================
def test_new_lecturer_endpoints_enforce_ownership(client, alice, bob):
    course, session = alice.setup_session()
    s = f"/api/sessions/{session['id']}"
    poll = alice.post(f"{s}/polls/quick", json={"template": "pace"}).json()
    calls = [
        ("POST", f"{s}/polls/quick", {"json": {"template": "pace"}}), ("POST", f"{s}/polls/{poll['id']}/close", {}),
        ("GET", f"{s}/feedback/summary", {}), ("POST", f"{s}/brief", {}), ("GET", f"{s}/brief", {}),
        ("GET", f"/api/courses/{course['id']}/trends", {}),
    ]
    for method, url, kwargs in calls:
        assert client.request(method, url, **kwargs).status_code == 401, url
        assert bob.request(method, url, **kwargs).status_code == 404, url
    assert client.get("/api/polls/active", params={"session_id": session["id"]}).json()["poll"]["id"] == poll["id"]
    # סקר של שיעור אחר, דרך שיעור שכן שייך למרצה
    _, own = bob.setup_session()
    assert bob.post(f"/api/sessions/{own['id']}/polls/{poll['id']}/close").status_code == 404
    for method, url, kwargs in calls:
        assert alice.request(method, url, **kwargs).status_code in (200, 201), url
