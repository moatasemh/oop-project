import time
from collections import Counter
from dataclasses import replace

from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import (
    ChallengeOutcome, CheckInFacts, HeadcountAudit, QrStatus, RequestOrigin, SessionSnapshot, TrustSignal,
)
from models.domain import MAX_TRUST, AntiCheatMode, AttendanceRecord, TrustStatus, VerificationLevel
from models.exceptions import StaleQrError
from services.live_session import LiveSession
from services.realtime_hub import RealtimeHub
from services.write_queue import WriteQueue
from strategies.anti_cheat.headcount_audit import HeadcountAuditStrategy
from strategies.anti_cheat.network_colocation import ClientNetwork
from strategies.anti_cheat.presence_engagement import EARLY_EXIT_S
from strategies.anti_cheat.rolling_qr import BUCKET_S, RollingQRStrategy

UNTRUSTED = {TrustStatus.SUSPICIOUS, TrustStatus.FLAGGED, TrustStatus.FLAGGED_UNVERIFIED}


class AntiCheatService:
    """
    מנוע האמון. הציון אינו מצטבר אלא מחושב מחדש מהעובדות בכל שינוי, ולכן אינו תלוי בסדר האירועים:
    מי שנרשם לפני שהתגבשה רשת הכיתה נבחן בדיוק כמו מי שנרשם אחריה.

    stages: קבוצות של אסטרטגיות. הציון נחתך ל-0..100 אחרי כל קבוצה, כך שכישלון באתגר
    מוריד מהציון שהסטודנט באמת הגיע אליו, ולא מזיכויים שנצברו מעל 100.
    כל המתודות שמקבלות LiveSession ומשנות אותו חייבות לרוץ ב-event loop תחת live.lock.
    """

    def __init__(
        self,
        writes: WriteQueue,
        hub: RealtimeHub,
        stages: list[list[IAntiCheatSignalStrategy]],
        headcount_audit: HeadcountAuditStrategy,
        rolling_qr: RollingQRStrategy,
        client_network: ClientNetwork,
        clock=time.time,
    ):
        self._writes = writes
        self._hub = hub
        self._stages = stages
        self._headcount_audit = headcount_audit
        self._rolling_qr = rolling_qr
        self._client_network = client_network
        self.clock = clock

    # ==========================================
    # קוד QR מתחלף
    # ==========================================
    def rolling_token(self, live: LiveSession) -> dict | None:
        """למרצה בלבד. None כשהרישום סגור."""
        if not live.session.is_open:
            return None
        now = self.clock()
        return {
            "token": self._rolling_qr.issue(live.session.id, now),
            "expires_in_ms": round(self._rolling_qr.seconds_left(now) * 1000),
            "period_ms": BUCKET_S * 1000,
        }

    def seconds_to_next_token(self) -> float:
        return self._rolling_qr.seconds_left(self.clock())

    def exchange_token(self, live: LiveSession, token: str, device_hash: str) -> str:
        """מחליף טוקן טרי בכרטיס סריקה. מחזיר מחרוזת ריקה אם הטוקן ישן."""
        now = self.clock()
        if not self._rolling_qr.is_fresh(live.session.id, token, live.course.anti_cheat_mode, now):
            return ""
        return self._rolling_qr.issue_ticket(live.session.id, device_hash, now)

    # ==========================================
    # רישום ונוכחות
    # ==========================================
    def admit(
        self, live: LiveSession, token: str, ticket: str, device_hash: str, origin: RequestOrigin | None
    ) -> CheckInFacts:
        """אוסף את העובדות על רישום חדש, או חוסם אותו במצב מחמיר."""
        mode = live.course.anti_cheat_mode
        qr_status = self._rolling_qr.classify(live.session.id, mode, token, ticket, device_hash, self.clock())
        if mode == AntiCheatMode.STRICT.value and qr_status is not QrStatus.FRESH:
            raise StaleQrError("קוד ה-QR כבר התחלף. יש לסרוק שוב את הקוד שעל המקרן.")
        network, agent = self._client_network.fingerprint(origin or RequestOrigin(), live.session.id)
        # נחשב נעדר עד שהדפדפן שלו מתחבר: סקריפט שרק שולח רישום לעולם לא יתחבר
        return CheckInFacts(qr_status=qr_status.value, network=network, agent=agent, absent_since=self.clock())

    def set_presence(self, live: LiveSession, student_id: str, connection: object, visible: bool | None) -> None:
        """visible=None: החיבור נותק. סטודנט נוכח אם לפחות אחת מהלשוניות שלו גלויה."""
        connections = live.presence.setdefault(student_id, {})
        was_present = any(connections.values())
        if visible is None:
            connections.pop(connection, None)
        else:
            connections[connection] = visible
        is_present = any(connections.values())
        record = live.records.get(student_id)
        if record is None or is_present == was_present:
            return

        now = self.clock()
        early = now - live.checked_in_at(record) <= EARLY_EXIT_S
        facts = CheckInFacts.from_dict(record.checkin_facts)
        changed = replace(facts, absent_since=now if early and not is_present else None)
        if changed != facts:
            record.checkin_facts = changed.to_dict()
            self._save(live, record)
            self.refresh(live)

    def set_absent_since(self, live: LiveSession, student_id: str, since: float | None) -> None:
        """לרישומים בלי דפדפן שמדווח נוכחות (סטודנטים מדומים). None = נוכח."""
        record = live.records[student_id]
        facts = CheckInFacts.from_dict(record.checkin_facts)
        record.checkin_facts = replace(facts, absent_since=since).to_dict()
        self._save(live, record)
        self.refresh(live)

    # ==========================================
    # ניקוד
    # ==========================================
    def refresh(self, live: LiveSession, unsaved: AttendanceRecord | None = None) -> bool:
        """
        מחשב מחדש את כל הציונים, ושומר ומפרסם רק את מה שהשתנה. מחזיר האם משהו השתנה.
        unsaved: רישום חדש שהקורא עצמו עומד לשמור ולפרסם.
        """
        changed = False
        for student_id, (score, signals) in self._score(live.snapshot(self.clock())).items():
            record = live.records[student_id]
            evidence = [s.to_dict() for s in signals]
            if (record.trust_score, record.audit_evidence) == (score, evidence):
                continue
            record.trust_score, record.audit_evidence = score, evidence
            changed = True
            if record is not unsaved:
                self._save(live, record)
                self._hub.publish(self._hub.lecturer_channel(live.session.id), live.attendance_event(record))
        self._publish_audit(live)
        return changed

    def publish_trust_panel(self, live: LiveSession) -> None:
        """שולח את הפאנל המלא, כך שהמרצה רואה אמון שחוזר בלי לטעון אותו מחדש."""
        self._hub.publish(
            self._hub.lecturer_channel(live.session.id), {"type": "trust_panel", **self.audit_view(live)}
        )

    def record_challenge(self, live: LiveSession, outcomes: dict[str, ChallengeOutcome]) -> None:
        for student_id, outcome in outcomes.items():
            record = live.records[student_id]
            facts = CheckInFacts.from_dict(record.checkin_facts)
            record.checkin_facts = replace(facts, challenge_results=[*facts.challenge_results, outcome.value]).to_dict()
            record.verification_level = (
                VerificationLevel.VERIFIED_LIVE if outcome is ChallengeOutcome.PASSED
                else VerificationLevel.FLAGGED_UNVERIFIED
            ).value
        self.refresh(live)  # כל תוצאה מוסיפה ראיה, ולכן כל הרישומים האלה נשמרים ומתפרסמים כאן

    def _score(self, snapshot: SessionSnapshot) -> dict[str, tuple[int, list[TrustSignal]]]:
        scores = {a.student_id: MAX_TRUST for a in snapshot.attendees}
        evidence: dict[str, list[TrustSignal]] = {student_id: [] for student_id in scores}
        for stage in self._stages:
            results = [strategy.evaluate(snapshot) for strategy in stage]
            for student_id in scores:
                signals = [signal for result in results for signal in result.get(student_id, ())]
                total = scores[student_id] + sum(s.delta for s in signals)
                scores[student_id] = max(0, min(MAX_TRUST, total))
                evidence[student_id].extend(signals)
        return {student_id: (scores[student_id], evidence[student_id]) for student_id in scores}

    def _save(self, live: LiveSession, record: AttendanceRecord) -> None:
        self._writes.update("attendance", record.id, {
            "trust_score": record.trust_score,
            "verification_level": record.verification_level,
            "audit_evidence": record.audit_evidence,
            "checkin_facts": record.checkin_facts,
        }, scope=live.session.id)

    # ==========================================
    # בקרת ספירת ראשים
    # ==========================================
    def audit(self, live: LiveSession) -> HeadcountAudit:
        return self._headcount_audit.audit(live.snapshot(self.clock()))

    def suspect_ids(self, live: LiveSession) -> list[str]:
        """מי שייבחן באתגר: החשודים מספירת הראשים, וכל מי שהציון שלו נמוך. מהחשוד ביותר."""
        chosen = set(self.audit(live).suspect_ids)
        chosen.update(r.student_id for r in live.records.values() if r.trust_status in UNTRUSTED)
        return sorted(chosen, key=lambda s: (live.records[s].trust_score, live.records[s].checked_in_at, s))

    def audit_view(self, live: LiveSession) -> dict:
        audit = self.audit(live)
        statuses = Counter(r.trust_status.value for r in live.records.values())
        return {
            **self._audit_numbers(audit),
            "trust_distribution": {status.value: statuses[status.value] for status in TrustStatus},
            "collusion_pairs": self._collusion_pairs(live),
            "suspects": self._cards(live, self.suspect_ids(live), audit),
        }

    def _publish_audit(self, live: LiveSession) -> None:
        """התראה רק כשמשהו השתנה, וגם כשהפער נסגר."""
        if live.headcount is None and live.last_audit_alert is None:
            return
        audit = self.audit(live)
        alert = {
            "type": "audit_alert",
            **self._audit_numbers(audit),
            "suspects": self._cards(live, audit.suspect_ids, audit),
            "collusion_pairs": self._collusion_pairs(live),
        } if audit.audit_mode else None
        if alert == live.last_audit_alert:
            return
        live.last_audit_alert = alert
        self._hub.publish(
            self._hub.lecturer_channel(live.session.id), alert or {"type": "audit_alert", **self._audit_numbers(audit)}
        )

    @staticmethod
    def _audit_numbers(audit: HeadcountAudit) -> dict:
        return {
            "audit_mode": audit.audit_mode,
            "headcount": audit.headcount,
            "checked_in": audit.checked_in,
            "delta": audit.delta,
        }

    def _cards(self, live: LiveSession, student_ids: list[str], audit: HeadcountAudit) -> list[dict]:
        selected = self._headcount_audit.evaluate(live.snapshot(self.clock())) if audit.audit_mode else {}
        return [
            {
                **live.attendance_row(student_id),
                "evidence": live.records[student_id].audit_evidence
                + [s.to_dict() for s in selected.get(student_id, ())],
            }
            for student_id in student_ids
        ]

    @staticmethod
    def _collusion_pairs(live: LiveSession) -> list[dict]:
        """הקשתות בגרף: כל זוג סטודנטים שנרשמו מאותו מכשיר."""
        pairs = []
        for record in live.records.values():
            for signal in record.audit_evidence:
                for peer in signal["metadata"].get("peers", ()):
                    if record.student_id < peer["student_id"]:
                        pairs.append({
                            "collusion_group": signal["metadata"]["collusion_group"],
                            "students": [{"student_id": record.student_id, "student_name": record.student_name}, peer],
                        })
        return sorted(pairs, key=lambda p: (p["collusion_group"], *(s["student_name"] for s in p["students"])))
