from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import Attendee, SessionSnapshot, Severity, TrustSignal

GHOST_PENALTY = -20
POLL_CREDIT = 25
ENGAGEMENT_CREDIT = 10
EARLY_EXIT_S = 30    # היעלמות סמוך לרישום
GHOST_GRACE_S = 30   # כמה זמן עליו להיעדר ברצף, כדי שניתוק רגעי לא ייחשב


class PresenceEngagementStrategy(IAntiCheatSignalStrategy):
    """
    הוכחת נוכחות מתמשכת: מי שנעלם מיד אחרי הרישום מאבד אמון, ומי שמשתתף מחזיר אותו.
    כל זיכוי ניתן פעם אחת, אחרת אפשר היה למחוק כל חשד בשליחת הרבה הודעות.
    """

    name = "presence_engagement"

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        return {a.student_id: self._signals(a, snapshot.now) for a in snapshot.attendees}

    def _signals(self, attendee: Attendee, now: float) -> list[TrustSignal]:
        signals = []
        if self._is_ghost(attendee, now):
            signals.append(TrustSignal(
                self.name, GHOST_PENALTY, "GHOST_DISCONNECT", "התנתק מיד לאחר הרישום ולא חזר", Severity.LOW
            ))
        if attendee.voted:
            signals.append(TrustSignal(
                self.name, POLL_CREDIT, "POLL_PARTICIPATION", 'זוכה ע"י השתתפות בסקר', Severity.POSITIVE
            ))
        if attendee.asked:
            signals.append(TrustSignal(
                self.name, ENGAGEMENT_CREDIT, "CLASS_ENGAGEMENT", 'זוכה ע"י שאלה למרצה', Severity.POSITIVE
            ))
        return signals

    @staticmethod
    def _is_ghost(attendee: Attendee, now: float) -> bool:
        absent_since = attendee.facts.absent_since
        if absent_since is None or attendee.voted or attendee.asked:
            return False
        return now - absent_since >= GHOST_GRACE_S
