from collections import defaultdict

from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import Attendee, SessionSnapshot, Severity, TrustSignal

SHARED_DEVICE_PENALTY = -45
BURST_PENALTY = -15
FOREIGN_DEVICE_PENALTY = -30
BURST_WINDOW_S = 3.0
BURST_MIN_CHECKINS = 3
GROUP_ID_LENGTH = 8


class DeviceCollusionStrategy(IAntiCheatSignalStrategy):
    """מכשיר אחד שרושם כמה סטודנטים, גם בגלישה פרטית, וגם לאורך שיעורים שונים באותו קורס."""

    name = "device_collusion"

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        signals: dict[str, list[TrustSignal]] = defaultdict(list)
        self._shared_devices(snapshot, signals)
        self._rapid_bursts(snapshot, signals)
        self._foreign_devices(snapshot, signals)
        return signals

    def _shared_devices(self, snapshot: SessionSnapshot, signals: dict) -> None:
        for device_hash, group in _group_by(snapshot.attendees, lambda a: a.device_hash).items():
            if len(group) < 2:
                continue
            for attendee in group:
                peers = sorted(
                    ({"student_id": p.student_id, "student_name": p.student_name} for p in group if p is not attendee),
                    key=lambda p: p["student_name"],
                )
                signals[attendee.student_id].append(TrustSignal(
                    self.name, SHARED_DEVICE_PENALTY, "SHARED_DEVICE",
                    f"מכשיר משותף עם {', '.join(p['student_name'] for p in peers)}", Severity.HIGH,
                    {"collusion_group": device_hash[:GROUP_ID_LENGTH], "peers": peers},
                ))

    def _rapid_bursts(self, snapshot: SessionSnapshot, signals: dict) -> None:
        by_origin = _group_by(
            snapshot.attendees, lambda a: (a.facts.network, a.facts.agent) if a.facts.network and a.facts.agent else None
        )
        for group in by_origin.values():
            group.sort(key=lambda a: a.checked_in_at)
            in_burst: set[str] = set()
            for i in range(len(group) - BURST_MIN_CHECKINS + 1):
                window = group[i:i + BURST_MIN_CHECKINS]
                if window[-1].checked_in_at - window[0].checked_in_at <= BURST_WINDOW_S:
                    in_burst.update(a.student_id for a in window)
            for student_id in in_burst:
                signals[student_id].append(TrustSignal(
                    self.name, BURST_PENALTY, "RAPID_SUBNET_BURST",
                    "רצף רישומים מהיר מאותה רשת ומאותו סוג דפדפן", Severity.LOW,
                ))

    def _foreign_devices(self, snapshot: SessionSnapshot, signals: dict) -> None:
        owners: dict[str, list[str]] = defaultdict(list)
        for student_id, devices in snapshot.device_history.items():
            for device_hash in devices:
                owners[device_hash].append(student_id)
        for attendee in snapshot.attendees:
            own_devices = snapshot.device_history.get(attendee.student_id)
            # רק למי שיש היסטוריה: סטודנט חדש, או מי שהחליף טלפון למכשיר שלא נראה בקורס, אינו חשוד
            if not own_devices or not attendee.device_hash or attendee.device_hash in own_devices:
                continue
            others = sorted(snapshot.names.get(s, "סטודנט אחר") for s in owners.get(attendee.device_hash, ()))
            if others:
                signals[attendee.student_id].append(TrustSignal(
                    self.name, FOREIGN_DEVICE_PENALTY, "FOREIGN_KNOWN_DEVICE",
                    f"נרשם ממכשיר ששימש בשיעורים קודמים את {', '.join(others)}", Severity.MEDIUM,
                    {"known_owners": others},
                ))


def _group_by(attendees: list[Attendee], key) -> dict:
    groups = defaultdict(list)
    for attendee in attendees:
        value = key(attendee)
        if value:
            groups[value].append(attendee)
    return groups
