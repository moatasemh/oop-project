"""בדיקות למנוע האמון: כל אסטרטגיה בנפרד, אתגר האימות, והדמיית כיתה מלאה עם רמאים."""
import asyncio
import random

import pytest
import pytest_asyncio

from conftest import build_facade
from models.anti_cheat import (
    CHALLENGE_SYMBOLS, Attendee, CheckInFacts, QrStatus, RequestOrigin, SessionSnapshot,
)
from models.domain import Course
from models.exceptions import (
    ConflictError, InvalidCredentialsError, ResourceNotFoundError, StaleQrError, ValidationError,
)
from services.live_session import format_time
from settings import DEFAULT_TRUSTED_PROXIES
from strategies.anti_cheat.device_collusion import DeviceCollusionStrategy
from strategies.anti_cheat.headcount_audit import HeadcountAuditStrategy
from strategies.anti_cheat.network_colocation import ClientNetwork, NetworkCoLocationStrategy
from strategies.anti_cheat.presence_engagement import PresenceEngagementStrategy
from strategies.anti_cheat.rolling_qr import TICKET_TTL_S, RollingQRStrategy
from strategies.vision_strategy import MockHeadcountStrategy

T0 = 1_800_000_000.0  # תחילת חלון של 4 שניות
IPHONE, ANDROID = "Mozilla/5.0 (iPhone)", "Mozilla/5.0 (Android 16)"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def attendee(i, at=0.0, device="", network="", agent="", score=100, verified=False, voted=False, asked=False, **facts):
    return Attendee(
        student_id=f"st{i}", student_name=f"סטודנט {i}", checked_in_at=T0 + at, device_hash=device,
        facts=CheckInFacts(network=network, agent=agent, **facts), trust_score=score, is_verified=verified,
        voted=voted, asked=asked,
    )


def snapshot(*attendees, now=T0, **extra):
    return SessionSnapshot(now=now, attendees=list(attendees), **extra)


def codes(strategy, snap):
    return {s: [x.code for x in signals] for s, signals in strategy.evaluate(snap).items() if signals}


# ==========================================
# 1. קוד QR מתחלף
# ==========================================
@pytest.fixture
def rolling():
    return RollingQRStrategy("secret")


@pytest.mark.parametrize("mode,age_s,fresh", [
    ("strict", 0, True), ("strict", 3.9, True), ("strict", 7.9, True), ("strict", 8, False),
    ("balanced", 3.9, True), ("balanced", 11.9, True), ("balanced", 12, False), ("balanced", 3600, False),
])
def test_rolling_token_window(rolling, mode, age_s, fresh):
    token = rolling.issue("s1", T0)
    assert rolling.is_fresh("s1", token, mode, T0 + age_s) is fresh


def test_rolling_token_boundary_scan_survives_rotation(rolling):
    """נסרק רגע לפני ההחלפה, והגיע לשרת רגע אחריה."""
    token = rolling.issue("s1", T0 + 3.9)
    assert token != rolling.issue("s1", T0 + 4.1)
    assert rolling.is_fresh("s1", token, "strict", T0 + 4.1)


def test_rolling_token_is_deterministic_and_bound_to_its_session(rolling):
    token = rolling.issue("s1", T0)
    assert token == RollingQRStrategy("secret").issue("s1", T0 + 3.9)
    assert token != RollingQRStrategy("other secret").issue("s1", T0)
    assert not rolling.is_fresh("s2", token, "balanced", T0)
    for forged in ("", "x", "קוד", token[:-1]):
        assert not rolling.is_fresh("s1", forged, "balanced", T0)
    assert not rolling.is_fresh("s1", rolling.issue("s1", T0 + 4), "balanced", T0)  # טוקן מהעתיד


def test_scan_ticket_covers_typing_time_but_cannot_be_forwarded(rolling):
    ticket = rolling.issue_ticket("s1", "phone-a", T0)
    assert rolling.is_valid_ticket("s1", ticket, "phone-a", T0 + TICKET_TTL_S)
    assert not rolling.is_valid_ticket("s1", ticket, "phone-a", T0 + TICKET_TTL_S + 1)
    assert not rolling.is_valid_ticket("s1", ticket, "phone-b", T0)
    assert not rolling.is_valid_ticket("s2", ticket, "phone-a", T0)
    for forged in ("", ".", "1.2", "x.y", f"{int(T0) + 60}.{ticket.split('.')[1]}", "²." + ticket.split(".")[1]):
        assert not rolling.is_valid_ticket("s1", forged, "phone-a", T0)


def test_qr_signal_depends_on_mode(rolling):
    statuses = {mode: rolling.classify("s1", mode, "old", "", "", T0) for mode in ("balanced", "fast")}
    assert statuses == {"balanced": QrStatus.STALE, "fast": QrStatus.NOT_REQUIRED}
    signals = rolling.evaluate(snapshot(*(attendee(i, qr_status=s.value) for i, s in enumerate(statuses.values()))))
    assert {s: (x.code, x.delta) for s, (x,) in signals.items()} == {"st0": ("STALE_QR", -45)}


# ==========================================
# 2. מכשיר משותף
# ==========================================
def test_shared_device_links_everyone_in_the_group():
    signals = DeviceCollusionStrategy().evaluate(snapshot(
        attendee(0, device="d" * 64), attendee(1, device="d" * 64), attendee(2, device="e" * 64), attendee(3), attendee(4),
    ))
    assert {s: (x.code, x.delta) for s, (x,) in signals.items()} == {
        "st0": ("SHARED_DEVICE", -45), "st1": ("SHARED_DEVICE", -45)}
    (first,), (second,) = signals["st0"], signals["st1"]
    assert first.metadata["collusion_group"] == second.metadata["collusion_group"]
    assert first.metadata["peers"] == [{"student_id": "st1", "student_name": "סטודנט 1"}]
    assert first.reason_he == "מכשיר משותף עם סטודנט 1"


def test_rapid_burst_needs_same_network_and_browser_within_three_seconds():
    def run(times, agents=None, networks=None):
        return codes(DeviceCollusionStrategy(), snapshot(*(
            attendee(i, at=t, network=(networks or {}).get(i, "net"), agent=(agents or {}).get(i, "ua"))
            for i, t in enumerate(times)
        )))
    assert run([0, 1.5, 3]) == {f"st{i}": ["RAPID_SUBNET_BURST"] for i in range(3)}
    assert run([0, 1.5, 3, 60]).keys() == {"st0", "st1", "st2"}
    assert run([0, 1.5, 3.1]) == {} and run([0, 1]) == {}
    assert run([0, 1, 2], agents={1: "other"}) == {} and run([0, 1, 2], networks={1: "other"}) == {}
    assert run([0, 1, 2], networks={0: "", 1: "", 2: ""}) == {}


def test_foreign_known_device():
    history = {"st0": {"A"}, "st1": {"B"}, "st2": {"C"}}
    names = {f"st{i}": f"סטודנט {i}" for i in range(4)}
    found = DeviceCollusionStrategy().evaluate(snapshot(
        attendee(0, device="B"),    # המכשיר של סטודנט 1
        attendee(1, device="new"),  # טלפון חדש שלא נראה בקורס
        attendee(2, device="C"),    # המכשיר הקבוע שלו
        attendee(3, device="A"),    # אין לו היסטוריה, ואין למה להשוות
        device_history=history, names=names,
    ))
    assert {s: [(x.code, x.delta) for x in signals] for s, signals in found.items()} == {
        "st0": [("FOREIGN_KNOWN_DEVICE", -30)]}
    assert "סטודנט 1" in found["st0"][0].reason_he


# ==========================================
# 3. רשת הכיתה
# ==========================================
def test_outliers_appear_only_once_the_baseline_forms():
    people = [attendee(0, network="vpn"), *(attendee(i, network="class") for i in range(1, 5))]
    strategy = NetworkCoLocationStrategy()
    assert codes(strategy, snapshot(*people[:4])) == {}
    assert codes(strategy, snapshot(*people)) == {"st0": ["REMOTE_NETWORK_OUTLIER"]}


def test_two_classroom_networks_are_both_legitimate_and_scattered_ones_prove_nothing():
    networks = ["wifi4"] * 12 + ["wifi6"] * 6 + ["home"]
    people = [attendee(i, network=n) for i, n in enumerate(networks)]
    assert codes(NetworkCoLocationStrategy(), snapshot(*people)).keys() == {"st18"}
    scattered = [attendee(i, network=f"n{i}") for i in range(8)]
    assert codes(NetworkCoLocationStrategy(), snapshot(*scattered)) == {}


@pytest.mark.parametrize("peer,forwarded,expected", [
    ("203.0.113.7", "", "203.0.113.7"),
    ("203.0.113.7", "132.70.5.1", "203.0.113.7"),                           # לא דרך הפרוקסי שלנו: הכותרת אינה אמינה
    ("172.18.0.5", "203.0.113.7, 172.18.0.4", "203.0.113.7"),               # Caddy <- cloudflared <- סטודנט
    ("172.18.0.5", "132.70.5.1, 203.0.113.7, 172.18.0.4", "203.0.113.7"),   # הסטודנט זייף את הערך הראשון
    ("172.18.0.5", "192.168.1.20", "192.168.1.20"),                         # כיתה ברשת מקומית
    ("172.18.0.5", "garbage", ""), ("testclient", "203.0.113.7", ""), ("", "", ""),
    ("::ffff:203.0.113.7", "", "203.0.113.7"),
])
def test_client_ip_cannot_be_spoofed(peer, forwarded, expected):
    network = ClientNetwork("secret", DEFAULT_TRUSTED_PROXIES)
    assert network.client_ip(RequestOrigin(peer_ip=peer, forwarded_for=forwarded)) == expected


def test_network_fingerprint_groups_by_subnet_and_hides_the_address():
    def prints(ip, session="s1"):
        return ClientNetwork("secret", DEFAULT_TRUSTED_PROXIES).fingerprint(RequestOrigin(peer_ip=ip), session)[0]
    assert prints("132.70.5.1") == prints("132.70.5.250") != prints("132.70.6.1")
    assert prints("2001:db8:1:2::1") == prints("2001:db8:1:ffff::9") != prints("2001:db8:2::1")
    assert prints("132.70.5.1") != prints("132.70.5.1", session="s2")
    assert "132.70" not in prints("132.70.5.1")


# ==========================================
# 4. נוכחות והשתתפות
# ==========================================
def test_ghost_and_participation_signals():
    strategy = PresenceEngagementStrategy()
    gone = T0 + 10
    people = (attendee(0, absent_since=gone), attendee(1), attendee(2, absent_since=gone, voted=True),
              attendee(3, asked=True))
    assert codes(strategy, snapshot(*people, now=gone + 29)) == {
        "st2": ["POLL_PARTICIPATION"], "st3": ["CLASS_ENGAGEMENT"]}
    after = strategy.evaluate(snapshot(*people, now=gone + 30))
    assert [(s.code, s.delta) for s in after["st0"]] == [("GHOST_DISCONNECT", -20)]
    assert [s.delta for s in after["st2"]] == [25] and [s.delta for s in after["st3"]] == [10]


# ==========================================
# 5. ספירת ראשים
# ==========================================
@pytest.mark.parametrize("checked_in,headcount,k", [(50, 40, 13), (42, 40, 4), (41, 40, 3), (40, 40, 0), (30, 40, 0)])
def test_top_k_suspects(checked_in, headcount, k):
    people = [attendee(i, at=i, score=100 - i) for i in range(checked_in)]
    audit = HeadcountAuditStrategy().audit(snapshot(*people, checked_in_count=checked_in, headcount=headcount))
    assert audit.delta == max(0, checked_in - headcount) and audit.audit_mode is (k > 0)
    assert audit.suspect_ids == [f"st{i}" for i in reversed(range(checked_in - k, checked_in))]


def test_audit_skips_verified_students_and_needs_a_headcount():
    people = [attendee(0, score=0, verified=True), attendee(1, score=90), attendee(2)]
    strategy = HeadcountAuditStrategy()
    assert strategy.audit(snapshot(*people, checked_in_count=3, headcount=1)).suspect_ids == ["st1", "st2"]
    assert not strategy.audit(snapshot(*people, checked_in_count=3, headcount=None)).audit_mode
    assert codes(strategy, snapshot(*people, checked_in_count=3, headcount=1)).keys() == {"st1", "st2"}


# ==========================================
# כיתה חיה, דרך ה-facade
# ==========================================
class Classroom:
    """כיתה עם שעון נשלט. כל הפעולות עוברות דרך ה-facade, כמו בשרת האמיתי."""

    def __init__(self, facade, repo, clock, course, session):
        self.facade, self.repo, self.clock, self.course, self.session = facade, repo, clock, course, session
        self.id = session["id"]
        self.tokens, self.connections = {}, {}

    def token(self):
        return self.facade._anti_cheat._rolling_qr.issue(self.id, self.clock())

    async def scan(self, device, token=None):
        code = self.session["class_code"]
        return (await self.facade.scan_qr(self.id, code, token or self.token(), device))["scan_ticket"]

    async def check_in(self, student_id, device="", ip="132.70.5.1", agent=ANDROID, **scan):
        scan = scan or {"rolling_token": self.token()}
        result = await self.facade.check_in(
            self.id, self.session["class_code"], student_id=student_id, student_name="",
            device_fingerprint=device or f"device-of-{student_id}",
            origin=RequestOrigin(peer_ip="172.18.0.5", forwarded_for=f"{ip}, 172.18.0.4", user_agent=agent), **scan,
        )
        self.tokens[student_id] = result["student_token"] or self.tokens.get(student_id)
        return result

    async def connect(self, student_id, state="visible"):
        context = self.facade.student_connection(self.id)
        connection = await context.__aenter__()
        self.connections[student_id] = (context, connection)
        await connection.receive({"type": "hello", "student_token": self.tokens[student_id], "state": state})
        return connection

    async def set_visible(self, student_id, visible):
        state = "visible" if visible else "hidden"
        await self.connections[student_id][1].receive({"type": "visibility", "state": state})

    async def disconnect(self, student_id):
        context, _ = self.connections.pop(student_id)
        await context.__aexit__(None, None, None)

    def inbox(self, student_id):
        return drain(self.connections[student_id][1].events)

    async def count_heads(self, headcount):
        self.facade._attendance.headcount_strategy = MockHeadcountStrategy(fixed_count=headcount)
        job = await self.facade.start_audit("lec1", self.id, b"photo", "image/jpeg")
        while (state := self.facade.get_job("lec1", job["job_id"]))["status"] == "running":
            await asyncio.sleep(0.005)
        assert state["status"] == "done", state

    async def record(self, student_id):
        return (await self.facade._attendance.live(self.id)).records[student_id]

    async def evidence(self, student_id):
        return [s["code"] for s in (await self.record(student_id)).audit_evidence]

    async def expire(self, challenge):
        """מריץ את מה שהטיימר עושה, בלי להמתין 7 שניות אמיתיות."""
        self.clock.now += challenge["duration_ms"] / 1000 + 0.5
        await self.facade._challenges.resolve(self.id, challenge["challenge_id"])


def drain(queue):
    return [queue.get_nowait() for _ in range(queue.qsize())]


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("services.attendance_service.utc_now", lambda: format_time(clock()))
    return clock


@pytest_asyncio.fixture
async def make_class(repo, tmp_path, clock, course, add_students):
    facades = []

    async def make(size, mode="balanced", **course_fields):
        add_students(size)
        facade = build_facade(repo, tmp_path, clock=clock)
        facades.append(facade)
        fields = {"anti_cheat_mode": mode, **course_fields}
        active = Course.from_record(repo.update_record("courses", course.id, fields))
        return Classroom(facade, repo, clock, active, await facade.open_session(active, "שיעור 1"))

    yield make
    for facade in facades:
        await facade.shutdown()


pytest_async = pytest.mark.asyncio


@pytest_async
async def test_modes_at_checkin(make_class):
    room = await make_class(4, mode="strict")
    with pytest.raises(StaleQrError):
        await room.check_in("st0", rolling_token="")
    fresh = room.token()
    room.clock.now += 7.9
    assert (await room.check_in("st0", rolling_token=fresh))["status"] == "registered"
    room.clock.now += 60
    # ניסיון חוזר אחרי שהתשובה אבדה: הקוד כבר פג, אבל הסטודנט כבר רשום
    assert (await room.check_in("st0", rolling_token=fresh))["status"] == "already_registered"

    course = await room.facade.owned_course("lec1", room.course.id)
    await room.facade.update_course(course, {"anti_cheat_mode": "balanced"})
    await room.check_in("st1", rolling_token=fresh)
    await room.facade.update_course(course, {"anti_cheat_mode": "fast"})
    await room.check_in("st2", rolling_token=fresh)
    stale, fast = await room.record("st1"), await room.record("st2")
    assert (stale.trust_score, stale.trust_status.value, await room.evidence("st1")) == (55, "suspicious", ["STALE_QR"])
    assert (fast.trust_score, await room.evidence("st2")) == (100, [])


@pytest_async
async def test_slow_typist_keeps_full_trust_thanks_to_the_scan_ticket(make_class):
    room = await make_class(2, mode="strict")
    screenshot = room.token()
    ticket = await room.scan("device-of-st0")
    room.clock.now += 90
    await room.check_in("st0", scan_ticket=ticket)
    assert (await room.record("st0")).trust_score == 100
    # חבר שקיבל צילום מסך, או את הכרטיס עצמו, לא יכול להשתמש בהם ממכשיר אחר
    assert await room.scan("device-of-st1", token=screenshot) == ""
    with pytest.raises(StaleQrError):
        await room.check_in("st1", scan_ticket=ticket, rolling_token=screenshot)
    with pytest.raises(InvalidCredentialsError):
        await room.facade.scan_qr(room.id, "WRONG1", room.token(), "x")


@pytest_async
async def test_shared_device_is_linked_and_raw_fingerprint_never_reaches_the_database(make_class, repo):
    room = await make_class(3)
    await room.check_in("st0", device="RAW-FINGERPRINT", ip="132.70.5.77", agent="RAW-AGENT")
    await room.check_in("st1", device="RAW-FINGERPRINT")
    await room.check_in("st2")
    for student_id, peer in (("st0", "סטודנט 1"), ("st1", "סטודנט 0")):
        record = await room.record(student_id)
        assert record.trust_score == 55
        assert record.audit_evidence[0]["reason_he"] == f"מכשיר משותף עם {peer}"
    assert (await room.record("st2")).trust_score == 100

    pair, = (await room.facade.get_audit(room.id))["collusion_pairs"]
    assert [s["student_id"] for s in pair["students"]] == ["st0", "st1"]
    await room.facade._attendance.writes.flush()
    stored = str(repo.tables)
    for raw in ("RAW-FINGERPRINT", "RAW-AGENT", "132.70.5"):
        assert raw not in stored
    assert {r["id"]: r["trust_score"] for r in repo.rows("attendance")}[(await room.record("st0")).id] == 55


@pytest_async
async def test_device_hash_is_salted_per_course_only_in_privacy_mode(make_class):
    hasher = (await make_class(1)).facade._attendance._hash_device
    private, shared = ({"privacy_hash_devices": p} for p in (True, False))

    def hashes(fields):
        return {hasher(Course(id=c, lecturer_id="l", name="n", **fields), "phone") for c in ("c1", "c2")}
    assert len(hashes(private)) == 2 and len(hashes(shared)) == 1


@pytest_async
async def test_early_remote_student_is_scored_when_the_classroom_network_forms(make_class):
    room = await make_class(6)
    await room.check_in("st0", ip="85.1.2.3")
    for i in range(1, 4):
        await room.check_in(f"st{i}", ip=f"132.70.5.{i}", agent=f"ua{i}")
    assert (await room.record("st0")).trust_score == 100
    await room.check_in("st4", ip="132.70.5.4")
    assert (await room.record("st0")).trust_score == 75 and await room.evidence("st0") == ["REMOTE_NETWORK_OUTLIER"]
    assert (await room.record("st0")).trust_status.value == "trusted"  # VPN לבדו לעולם אינו מספיק לחשד
    assert all([(await room.record(f"st{i}")).trust_score == 100 for i in range(1, 5)])


@pytest_async
async def test_ghost_loses_trust_and_returning_or_voting_restores_it(make_class):
    room = await make_class(4)
    for i in range(4):
        await room.check_in(f"st{i}", agent=f"ua{i}")
    for i in (0, 1, 2):  # st3 לא מתחבר כלל, כמו סקריפט
        await room.connect(f"st{i}")
    room.clock.now += 20
    await room.set_visible("st0", False)
    await room.disconnect("st1")
    room.clock.now += 20
    await room.set_visible("st2", False)  # 40 שניות אחרי הרישום: התנהגות רגילה

    room.clock.now += 30
    view = await room.facade.get_audit(room.id)
    assert view["trust_distribution"]["trusted"] == 4  # סטודנט שנעל את הטלפון עדיין אמין
    scores = {f"st{i}": (await room.record(f"st{i}")).trust_score for i in range(4)}
    assert scores == {"st0": 80, "st1": 80, "st2": 100, "st3": 80}

    await room.set_visible("st0", True)
    poll = await room.facade.create_poll(room.id, "ברור?", ["כן", "לא"])
    await room.facade.vote_in_poll(room.id, poll["id"], room.tokens["st1"], "כן")
    assert await room.evidence("st0") == [] and (await room.record("st0")).trust_score == 100
    assert await room.evidence("st1") == ["POLL_PARTICIPATION"] and (await room.record("st1")).trust_score == 100


@pytest_async
async def test_participation_credit_is_given_once_and_restores_exactly_25_and_10(make_class):
    room = await make_class(1)
    await room.check_in("st0", rolling_token="stale")
    await room.connect("st0")
    for question in ("א?", "ב?"):
        poll = await room.facade.create_poll(room.id, question, ["כן", "לא"])
        await room.facade.vote_in_poll(room.id, poll["id"], room.tokens["st0"], "כן")
        assert (await room.record("st0")).trust_score == 55 + 25
    for _ in range(5):
        await room.facade.send_student_message(room.id, room.tokens["st0"], "שאלה")
    assert (await room.record("st0")).trust_score == 55 + 25 + 10


@pytest_async
async def test_foreign_device_from_a_previous_session(make_class):
    room = await make_class(2)
    for i in range(2):
        await room.check_in(f"st{i}")
    await room.facade.close_session(room.id, None)
    following = await room.facade.open_session(room.course, "שיעור 2")
    later = Classroom(room.facade, room.repo, room.clock, room.course, following)
    await later.check_in("st0", device="device-of-st1")
    assert await later.evidence("st0") == ["FOREIGN_KNOWN_DEVICE"]
    assert (await later.record("st0")).trust_score == 70


@pytest_async
async def test_only_the_device_that_checked_in_can_act_for_the_student(make_class):
    room = await make_class(2)
    mine = await room.check_in("st0")
    assert mine["student_token"] == (await room.check_in("st0"))["student_token"]
    assert (await room.check_in("st0", device="friend"))["student_token"] == ""

    other = await room.facade.open_session(room.course, "שיעור 2")
    with pytest.raises(InvalidCredentialsError):
        await room.facade.respond_to_challenge(other["id"], "c", mine["student_token"], "red_circle")
    async with room.facade.student_connection(room.id) as connection:
        for message in ({"type": "hello", "student_token": "st0.forged"}, {"type": "visibility", "state": "visible"}):
            await connection.receive(message)
            assert connection.events.get_nowait()["type"] == "error"


# ---------- אתגר ----------
async def room_with_gap(make_class):
    """50 רשומים, 40 בכיתה. עשרת הראשונים נרשמו בקוד ישן."""
    room = await make_class(50)
    for i in range(50):
        room.clock.now += 4
        scan = {"rolling_token": "stale"} if i < 10 else {}
        await room.check_in(f"st{i}", ip=f"132.70.5.{i}", **scan)
        await room.connect(f"st{i}")
    return room


@pytest_async
async def test_audit_mode_targets_only_top_k_and_resolves_every_outcome(make_class, repo):
    room = await room_with_gap(make_class)
    with room.facade._hub.subscribe(room.facade._hub.lecturer_channel(room.id)) as lecturer:
        await room.count_heads(40)
        alert = next(e for e in drain(lecturer) if e["type"] == "audit_alert")
        assert (alert["audit_mode"], alert["headcount"], alert["checked_in"], alert["delta"]) == (True, 40, 50, 10)
        assert len(alert["suspects"]) == 13
        assert {s["student_id"] for s in alert["suspects"][:10]} == {f"st{i}" for i in range(10)}
        assert [s["code"] for s in alert["suspects"][0]["evidence"]] == ["STALE_QR", "HEADCOUNT_SUSPECT"]

        challenge = await room.facade.start_challenge(room.id, "suspects_only", 7)
        assert "challenge_started" in [e["type"] for e in drain(lecturer)]
        with pytest.raises(ConflictError):
            await room.facade.start_challenge(room.id, "all", 7)

        targets = [t["student_id"] for t in challenge["targets"]]
        assert targets == [s["student_id"] for s in alert["suspects"]]
        prompts = {s: [e for e in room.inbox(s) if e["type"] == "challenge_prompt"] for s in room.connections}
        assert [s for s in prompts if prompts[s]] == sorted(targets, key=lambda s: int(s[2:]))  # אף אחד מלבדם לא הופרע
        orders = {tuple(o["id"] for o in prompts[s][0]["options"]) for s in targets}
        assert len(orders) > 1 and all(len(set(order)) == 6 for order in orders)
        assert all("target" not in prompts[s][0] for s in targets)  # התשובה לא נשלחת לטלפון

        async def answer(student_id, symbol):
            result = await room.facade.respond_to_challenge(
                room.id, challenge["challenge_id"], room.tokens[student_id], symbol)
            return result["result"]

        target = challenge["target"]["id"]
        wrong = next(s.id for s in CHALLENGE_SYMBOLS if s.id != target)
        assert await answer("st0", target) == "passed"
        assert await answer("st1", wrong) == "failed"
        assert await answer("st1", target) == "failed"  # אין ניסיון שני
        with pytest.raises(ValidationError):
            await answer("st2", "pink_cloud")
        with pytest.raises(ResourceNotFoundError):
            await answer("st49", target)
        room.clock.now += 7
        assert await answer("st2", target) == "missed"  # תשובה נכונה, אבל מאוחרת
        await room.expire(challenge)
        resolved = next(e for e in drain(lecturer) if e["type"] == "challenge_resolved")
        assert resolved["counts"] == {"verified": 1, "failed": 1, "missed": 11, "pending": 0}

    passed, failed, missed = [await room.record(s) for s in ("st0", "st1", "st3")]
    assert (passed.trust_score, passed.trust_status.value) == (100, "verified_live")
    assert (failed.trust_score, failed.trust_status.value) == (15, "flagged_unverified")
    assert (missed.trust_score, missed.trust_status.value) == (15, "flagged_unverified")
    assert await room.evidence("st1") == ["STALE_QR", "FAILED_LIVE_CHALLENGE"]
    assert await room.evidence("st3") == ["STALE_QR", "MISSED_LIVE_CHALLENGE"]
    assert await answer("st3", target) == "missed"  # האתגר כבר נסגר

    view = await room.facade.get_audit(room.id)
    assert view["active_challenge"] is None and len(view["challenge_history"]) == 1
    await room.facade._attendance.writes.flush()
    stored = repo.get_record("attendance", passed.id)
    assert (stored["verification_level"], stored["trust_score"]) == ("VERIFIED_LIVE", 100)
    assert repo.rows("challenges")[0]["status"] == "resolved"


@pytest_async
async def test_verified_student_stays_at_100_and_a_second_chance_clears_a_failure(make_class):
    room = await make_class(2)
    await room.check_in("st0", rolling_token="stale")
    for expected in (15, 0):  # כל כישלון מוריד 40, ולא מתחת לאפס
        await room.expire(await room.facade.start_challenge(room.id, "suspects_only", 7))
        assert (await room.record("st0")).trust_score == expected
    challenge = await room.facade.start_challenge(room.id, "suspects_only", 7)
    connection = await room.connect("st0")  # הטלפון התחבר באמצע האתגר
    prompt = next(e for e in drain(connection.events) if e["type"] == "challenge_prompt")
    await connection.receive({
        "type": "challenge_response", "challenge_id": prompt["challenge_id"], "answer": challenge["target"]["id"]})
    assert next(e for e in drain(connection.events))["result"] == "passed"
    await room.check_in("st1", device="device-of-st0")  # חשד חדש לא פוגע במי שכבר אומת
    assert (await room.record("st0")).trust_score == 100 and (await room.record("st1")).trust_score == 55


@pytest_async
async def test_failure_is_deducted_from_the_visible_score_not_from_banked_credit(make_class):
    room = await make_class(1)
    await room.check_in("st0")
    poll = await room.facade.create_poll(room.id, "ברור?", ["כן", "לא"])
    await room.facade.vote_in_poll(room.id, poll["id"], room.tokens["st0"], "כן")
    await room.expire(await room.facade.start_challenge(room.id, "all", 7))
    assert (await room.record("st0")).trust_score == 60


@pytest_async
async def test_unanswered_challenge_resolves_itself(make_class, monkeypatch):
    monkeypatch.setattr("services.challenge_service.RESOLVE_GRACE_S", 0.01)
    room = await make_class(1)
    await room.check_in("st0", rolling_token="stale")
    await room.facade.start_challenge(room.id, "suspects_only", 0.05)
    await asyncio.sleep(0.2)
    assert (await room.record("st0")).trust_status.value == "flagged_unverified"


@pytest_async
async def test_challenge_without_suspects_is_refused_and_manual_students_are_exempt(make_class):
    room = await make_class(2)
    await room.check_in("st0")
    await room.facade.override_attendance(room.id, "st1")
    with pytest.raises(ValidationError):
        await room.facade.start_challenge(room.id, "suspects_only", 7)
    challenge = await room.facade.start_challenge(room.id, "all", 7)
    assert [t["student_id"] for t in challenge["targets"]] == ["st0"]


@pytest_async
async def test_closing_without_a_number_keeps_the_photo_headcount(make_class):
    room = await make_class(5)
    for i in range(5):
        await room.check_in(f"st{i}", agent=f"ua{i}")
    await room.count_heads(3)
    assert (await room.facade.close_session(room.id, None))["final_headcount"] == 3
    assert (await room.facade.get_audit(room.id))["delta"] == 2
    await room.facade.start_challenge(room.id, "suspects_only", 7)  # אפשר לבדוק גם אחרי סגירת הרישום


@pytest_async
async def test_trust_state_survives_a_restart(make_class, repo, tmp_path, clock):
    room = await make_class(4)
    await room.check_in("st0", rolling_token="stale", device="same")
    await room.check_in("st1", device="same")
    await room.check_in("st2")
    await room.expire(await room.facade.start_challenge(room.id, "suspects_only", 7))
    clock.now += 60
    before = await room.facade.get_audit(room.id)
    await room.facade.start_challenge(room.id, "all", 7)  # נקטע בהפעלה מחדש
    await room.facade.shutdown()

    restarted = build_facade(repo, tmp_path, clock=clock)
    assert await restarted.get_audit(room.id) == before
    await restarted.shutdown()


# ---------- HTTP ו-WebSocket ----------
def test_trust_flow_over_http_and_websockets(client, alice):
    _, session = alice.setup_session()
    sid, code = session["id"], session["class_code"]
    view = alice.get(f"/api/sessions/{sid}/attendance").json()
    rolling_token = view["rolling_qr"]["token"]

    def check_in(name, **extra):
        res = client.post("/api/attendance/checkin", data={
            "session_id": sid, "class_code": code, "student_name": name, "device_fingerprint": name, **extra})
        return res.json()

    scan = client.post(f"/api/sessions/{sid}/scan", data={
        "class_code": code, "rolling_token": rolling_token, "device_fingerprint": "דנה לוי"}).json()
    dana = check_in("דנה לוי", scan_ticket=scan["scan_ticket"])
    yossi = check_in("יוסי כהן")
    public = [client.get(f"/api/sessions/{sid}/names", params={"code": code}).text,
              client.get("/api/sessions/active", params={"session_id": sid}).text, str(dana), str(yossi)]
    for secret in (rolling_token, "trust_score", "trust_status", "audit_evidence", "checkin_facts", "device_hash"):
        assert all(secret not in text for text in public), secret

    with client.websocket_connect(f"/ws/student/{sid}") as trusted, \
            client.websocket_connect(f"/ws/student/{sid}") as suspect:
        for socket, student in ((trusted, dana), (suspect, yossi)):
            assert socket.receive_json()["type"] == "poll"
            socket.send_text("not json")
            socket.send_json({"type": "hello", "student_token": student["student_token"], "state": "visible"})
            # הודעה לא תקינה מחזירה שגיאה, וכך ידוע שההזדהות שלפניה כבר טופלה
            socket.send_json({"type": "challenge_response", "challenge_id": "none", "answer": "x"})
            assert socket.receive_json()["type"] == "error"
        started = alice.post(f"/api/sessions/{sid}/challenge", json={"duration_seconds": 5})
        assert started.status_code == 201
        challenge = started.json()
        assert [t["student_name"] for t in challenge["targets"]] == ["יוסי כהן"]
        prompt = suspect.receive_json()
        assert prompt["type"] == "challenge_prompt" and len(prompt["options"]) == 6
        url = f"/api/sessions/{sid}/challenge/{prompt['challenge_id']}/respond"
        answer = {"answer": challenge["target"]["id"]}
        assert client.post(url, data={**answer, "student_token": "x.y"}).status_code == 401
        assert client.post(url, data={**answer, "student_token": dana["student_token"]}).status_code == 404
        res = client.post(url, data={**answer, "student_token": yossi["student_token"]})
        assert res.json() == {"result": "passed"}
        assert suspect.receive_json() == {
            "type": "challenge_result", "challenge_id": prompt["challenge_id"], "result": "passed"}
        alice.post(f"/api/sessions/{sid}/polls", data={"question": "?", "options": "a,b"})
        assert trusted.receive_json()["type"] == "poll_opened"  # האתגר מעולם לא הגיע לסטודנט האמין

    audit = alice.get(f"/api/sessions/{sid}/audit").json()
    assert audit["trust_distribution"]["verified_live"] == 1 and audit["suspects"] == []
    assert alice.post(f"/api/sessions/{sid}/challenge", json={"duration_seconds": 1}).status_code == 422


def test_strict_mode_over_http(client, alice):
    _, session = alice.setup_session(anti_cheat_mode="strict")
    res = client.post("/api/attendance/checkin", data={
        "session_id": session["id"], "class_code": session["class_code"], "student_name": "דנה לוי"})
    assert res.status_code == 403 and "לסרוק שוב" in res.json()["detail"]


def test_lecturer_socket_receives_rotating_tokens(client, alice):
    _, session = alice.setup_session()
    first = alice.get(f"/api/sessions/{session['id']}/attendance").json()["rolling_qr"]
    with client.websocket_connect(f"/ws/lecturer/{session['id']}") as socket:
        socket.send_json({"token": alice.token})
        assert socket.receive_json() == {"type": "ready"}
        event = socket.receive_json()
    assert event["type"] == "qr_token" and event["token"] != first["token"]
    assert 3000 < event["expires_in_ms"] <= 4000 == event["period_ms"]


# ==========================================
# 6. הדמיית צוות אדום: 40 סטודנטים בכיתה + 10 רמאים
# ==========================================
async def simulate_red_team(room, rng):
    """
    מחזיר (לפני האתגר, אחרי האתגר): קבוצות המזהים שהמערכת אינה סומכת עליהם.

    40 בכיתה: 37 ברשת הכיתה ו-3 ב-VPN. כשליש נועלים את הטלפון מיד אחרי הרישום, כמו שקורה באמת.
    10 רמאים: 3 על אותו מכשיר, 4 מהבית עם צילום מסך ישן, ו-3 שסרקו ויצאו מהכיתה.
    """
    legit, colluders = [f"st{i}" for i in range(40)], ["st40", "st41", "st42"]
    remote, ghosts = ["st43", "st44", "st45", "st46"], ["st47", "st48", "st49"]
    on_vpn, lock_phone = set(legit[:3]), set(legit[5:18])
    does_not_vote = {"st0", "st20", "st21", "st22"}  # st0 ב-VPN ולא מצביע, ולכן יתנקה רק באתגר
    screenshot = room.token()

    arrivals = sorted([(rng.uniform(0, 60), s) for s in legit + colluders + ghosts]
                      + [(rng.uniform(60, 120), s) for s in remote])
    start = room.clock()
    for at, student in arrivals:
        room.clock.now = start + at
        details = {"agent": IPHONE if rng.random() < 0.45 else f"{ANDROID} {rng.randrange(6)}",
                   "ip": f"132.70.5.{rng.randrange(1, 250)}"}
        if student in on_vpn:
            details["ip"] = f"185.{10 + int(student[2:])}.7.9"
        elif student in remote:
            details.update(ip=f"{79 + int(student[2:])}.176.3.2", rolling_token=screenshot)
        elif student in colluders:
            details.update(device="one-phone", agent=IPHONE)
        await room.check_in(student, **details)
        await room.connect(student)
        if student in ghosts:
            await room.disconnect(student)
        elif student in lock_phone:
            await room.set_visible(student, False)

    room.clock.now += 300
    poll = await room.facade.create_poll(room.id, "מה הפלט?", ["א", "ב"])
    for student in legit:
        if student not in does_not_vote:
            await room.set_visible(student, True)
            await room.facade.vote_in_poll(room.id, poll["id"], room.tokens[student], rng.choice("אב"))
    for student in remote[:2]:  # גם רמאי מהבית יכול להצביע
        await room.facade.vote_in_poll(room.id, poll["id"], room.tokens[student], "א")

    await room.count_heads(40)
    before = await untrusted(room)
    challenge = await room.facade.start_challenge(room.id, "suspects_only", 7)
    target = challenge["target"]["id"]
    wrong = next(s.id for s in CHALLENGE_SYMBOLS if s.id != target)
    for student in (t["student_id"] for t in challenge["targets"]):
        if student in legit:
            symbol = target
        elif student in remote:
            symbol = wrong  # רואה את הכפתורים, אבל לא את המקרן
        else:
            continue        # הטלפון בכיס, או שלשונית אחת מתוך שלוש
        await room.facade.respond_to_challenge(room.id, challenge["challenge_id"], room.tokens[student], symbol)
    await room.expire(challenge)
    return before, await untrusted(room), {t["student_id"] for t in challenge["targets"]}


async def untrusted(room):
    """ההגדרה המחמירה: גם 'חשוד' נספר כהתראה, ולא רק 'חשד גבוה'."""
    live = await room.facade._attendance.live(room.id)
    return {s for s, r in live.records.items() if r.trust_status.value not in ("trusted", "verified_live")}


@pytest_async
@pytest.mark.parametrize("seed", range(5))
async def test_red_team_40_legitimate_and_10_cheaters(make_class, seed):
    room = await make_class(50)
    before, after, targets = await simulate_red_team(room, random.Random(seed))
    cheaters = {f"st{i}" for i in range(40, 50)}
    legit = {f"st{i}" for i in range(40)}

    recall, fpr = len(after & cheaters) / len(cheaters), len(after & legit) / len(legit)
    print(f"\nRED-TEAM seed={seed}: challenged={len(targets)} (legitimate: {len(targets & legit)}) | "
          f"before challenge: recall={len(before & cheaters) / 10:.0%} FPR={len(before & legit) / 40:.1%} | "
          f"after challenge: recall={recall:.0%} FPR={fpr:.1%}")
    assert recall >= 0.9
    assert fpr == 0
    assert (await room.record("st0")).trust_status.value == "verified_live"  # VPN שהתנקה באתגר
    assert (await room.record("st1")).trust_status.value == "trusted"        # VPN שהצביע בסקר
