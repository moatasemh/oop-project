from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import ChallengeOutcome, SessionSnapshot, Severity, TrustSignal
from models.domain import MAX_TRUST

CHALLENGE_PENALTY = -40
_PENALTIES = {
    ChallengeOutcome.FAILED.value: ("FAILED_LIVE_CHALLENGE", "נכשל באתגר האימות החי"),
    ChallengeOutcome.MISSED.value: ("MISSED_LIVE_CHALLENGE", "לא ענה לאתגר האימות החי"),
}


class LiveChallengeStrategy(IAntiCheatSignalStrategy):
    """תוצאת אתגר 7 השניות. מי שעבר פעם אחת מאומת: הזיכוי מכסה כל חשד קודם."""

    name = "live_challenge"

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        return {a.student_id: self._signals(a.facts.challenge_results) for a in snapshot.attendees}

    def _signals(self, results: list[str]) -> list[TrustSignal]:
        if ChallengeOutcome.PASSED.value in results:
            return [TrustSignal(
                self.name, MAX_TRUST, "PASSED_LIVE_CHALLENGE", "אומת באתגר חי", Severity.POSITIVE
            )]
        return [
            TrustSignal(self.name, CHALLENGE_PENALTY, code, reason, Severity.HIGH)
            for code, reason in (_PENALTIES[r] for r in results if r in _PENALTIES)
        ]
