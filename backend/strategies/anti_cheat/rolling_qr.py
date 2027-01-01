import base64
import hashlib
import hmac

from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import QrStatus, SessionSnapshot, Severity, TrustSignal
from models.domain import AntiCheatMode

BUCKET_S = 4
GRACE_BUCKETS = {AntiCheatMode.STRICT.value: 1, AntiCheatMode.BALANCED.value: 2}
TICKET_TTL_S = 180  # הזמן שיש לסטודנט לבחור שם אחרי הסריקה
STALE_PENALTY = -45
MAC_BYTES = 12      # 96 ביט: לא ניתן לניחוש, ושומר על קוד QR קטן וקריא מהשורה האחרונה


class RollingQRStrategy(IAntiCheatSignalStrategy):
    """
    קוד QR שמתחלף כל 4 שניות, כך שצילום מסך שנשלח בוואטסאפ פג לפני שמישהו סורק אותו.

    הטוקן דטרמיניסטי (HMAC של השיעור והזמן), ולכן אין מה לשמור ואין מה לאבד בהפעלה מחדש.
    הטריות נבדקת ברגע הסריקה: סטודנט שסרק מקבל כרטיס סריקה קצר מועד, כדי שהזמן
    שלוקח לו להקליד את שמו לא ייחשב לו כקוד ישן. הכרטיס קשור למכשיר ואינו ניתן להעברה.
    """

    name = "rolling_qr"

    def __init__(self, secret: str):
        self._secret = secret.encode("utf-8")

    # ---------- הנפקה ----------
    def issue(self, session_id: str, now: float) -> str:
        return self._token(session_id, _bucket(now))

    @staticmethod
    def seconds_left(now: float) -> float:
        return BUCKET_S - now % BUCKET_S

    def issue_ticket(self, session_id: str, device_hash: str, now: float) -> str:
        return f"{int(now)}.{self._ticket_mac(session_id, device_hash, int(now))}"

    # ---------- אימות ----------
    def is_fresh(self, session_id: str, token: str, mode: str, now: float) -> bool:
        given = (token or "").encode("utf-8")
        current = _bucket(now)
        return any(
            hmac.compare_digest(given, self._token(session_id, current - age).encode("ascii"))
            for age in range(GRACE_BUCKETS.get(mode, 0) + 1)
        )

    def is_valid_ticket(self, session_id: str, ticket: str, device_hash: str, now: float) -> bool:
        issued, _, mac = (ticket or "").partition(".")
        if not (issued.isascii() and issued.isdigit() and len(issued) <= 12):
            return False
        expected = self._ticket_mac(session_id, device_hash, int(issued))
        return hmac.compare_digest(mac.encode("utf-8"), expected.encode("ascii")) and 0 <= now - int(issued) <= TICKET_TTL_S

    def classify(
        self, session_id: str, mode: str, token: str, ticket: str, device_hash: str, now: float
    ) -> QrStatus:
        if mode == AntiCheatMode.FAST.value:
            return QrStatus.NOT_REQUIRED
        if self.is_fresh(session_id, token, mode, now) or self.is_valid_ticket(session_id, ticket, device_hash, now):
            return QrStatus.FRESH
        return QrStatus.STALE

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        signal = TrustSignal(
            self.name, STALE_PENALTY, "STALE_QR", "נרשם בלי סריקה חיה של ה-QR (קוד ישן או הקלדה)", Severity.HIGH
        )
        return {a.student_id: [signal] for a in snapshot.attendees if a.facts.qr_status == QrStatus.STALE.value}

    # ---------- פנימי ----------
    def _token(self, session_id: str, bucket: int) -> str:
        return self._mac(f"rolling-qr:{session_id}:{bucket}")

    def _ticket_mac(self, session_id: str, device_hash: str, issued: int) -> str:
        return self._mac(f"scan-ticket:{session_id}:{device_hash}:{issued}")

    def _mac(self, message: str) -> str:
        digest = hmac.new(self._secret, message.encode("utf-8"), hashlib.sha256).digest()[:MAC_BYTES]
        return base64.urlsafe_b64encode(digest).decode("ascii")


def _bucket(now: float) -> int:
    return int(now // BUCKET_S)
