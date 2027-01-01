"""בדיקות להשתתפות חיה בשיעור: סקרים בלחיצה אחת ודופק הבלבול."""
import asyncio

import pytest

from conftest import build_facade
from models.engagement import ConfusionLog, confusion_peaks
from models.exceptions import (
    ConflictError, InvalidCredentialsError, RateLimitedError, ResourceNotFoundError, SessionClosedError,
    ValidationError,
)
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
