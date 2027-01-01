"""בדיקות למנוע האמון: כל אסטרטגיה בנפרד."""
import pytest

from models.anti_cheat import Attendee, CheckInFacts, QrStatus, RequestOrigin, SessionSnapshot
from settings import DEFAULT_TRUSTED_PROXIES
from strategies.anti_cheat.device_collusion import DeviceCollusionStrategy
from strategies.anti_cheat.headcount_audit import HeadcountAuditStrategy
from strategies.anti_cheat.network_colocation import ClientNetwork, NetworkCoLocationStrategy
from strategies.anti_cheat.presence_engagement import PresenceEngagementStrategy
from strategies.anti_cheat.rolling_qr import TICKET_TTL_S, RollingQRStrategy

T0 = 1_800_000_000.0  # תחילת חלון של 4 שניות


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
