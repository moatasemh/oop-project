import math

from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import HeadcountAudit, SessionSnapshot, Severity, TrustSignal

MIN_MARGIN = 2
MARGIN_SHARE = 0.25


class HeadcountAuditStrategy(IAntiCheatSignalStrategy):
    """
    השכבה הפיזית: נרשמו יותר סטודנטים ממספר הראשים בכיתה.
    פועלת על הציונים שכבר חושבו, ולכן האות שלה מסמן מי נבחר לבדיקה ואינו משנה את הציון.
    """

    name = "headcount_audit"

    def audit(self, snapshot: SessionSnapshot) -> HeadcountAudit:
        delta = 0 if snapshot.headcount is None else max(0, snapshot.checked_in_count - snapshot.headcount)
        candidates = sorted(
            (a for a in snapshot.attendees if not a.is_verified),
            key=lambda a: (a.trust_score, a.checked_in_at, a.student_id),
        )
        k = min(len(candidates), delta + max(MIN_MARGIN, math.ceil(delta * MARGIN_SHARE))) if delta else 0
        return HeadcountAudit(
            headcount=snapshot.headcount,
            checked_in=snapshot.checked_in_count,
            delta=delta,
            suspect_ids=[a.student_id for a in candidates[:k]],
        )

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        audit = self.audit(snapshot)
        signal = TrustSignal(
            self.name, 0, "HEADCOUNT_SUSPECT", f"נבחר לבדיקה: פער של {audit.delta} מול ספירת הראשים", Severity.INFO
        )
        return {student_id: [signal] for student_id in audit.suspect_ids}
