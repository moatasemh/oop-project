import hashlib
import hmac
import ipaddress
import math
from collections import Counter

from interfaces.strategies import IAntiCheatSignalStrategy
from models.anti_cheat import RequestOrigin, SessionSnapshot, Severity, TrustSignal

OUTLIER_PENALTY = -25
BASELINE_CHECKINS = 5
MIN_CLUSTER = 3          # חמישה סטודנטים מחמש רשתות שונות אינם מעידים על רשת כיתה
MIN_CLUSTER_SHARE = 0.25  # כיתה יכולה להתחלק בין כמה רשתות, למשל IPv4 ו-IPv6
IPV4_PREFIX, IPV6_PREFIX = 24, 48


class ClientNetwork:
    """מזהה את הרשת שממנה הגיעה הבקשה. הכתובת עצמה לא נשמרת, אלא רק גיבוב של תת-הרשת."""

    def __init__(self, secret: str, trusted_proxies: str):
        self._secret = secret.encode("utf-8")
        self._trusted = [ipaddress.ip_network(cidr.strip()) for cidr in trusted_proxies.split(",") if cidr.strip()]

    def client_ip(self, origin: RequestOrigin) -> str:
        """
        X-Forwarded-For נקרא מימין לשמאל, ורק כל עוד מי שהוסיף את הרשומה הוא פרוקסי שלנו.
        הערך השמאלי ביותר מגיע מהלקוח, וסטודנט מרוחק היה יכול לכתוב שם את כתובת הכיתה.
        """
        hops = [h.strip() for h in origin.forwarded_for.split(",")] if origin.forwarded_for else []
        address = _parse(origin.peer_ip)
        while address and hops and self._is_trusted(address):
            address = _parse(hops.pop())
        return str(address) if address else ""

    def fingerprint(self, origin: RequestOrigin, session_id: str) -> tuple[str, str]:
        """(גיבוב הרשת, גיבוב הדפדפן). הגיבוב שונה בכל שיעור, ולכן לא ניתן לעקוב אחרי מיקום לאורך זמן."""
        ip = self.client_ip(origin)
        network = self._hash(session_id, _subnet(ip)) if ip else ""
        agent = self._hash(session_id, origin.user_agent) if origin.user_agent else ""
        return network, agent

    def _is_trusted(self, address) -> bool:
        return any(address in network for network in self._trusted)

    def _hash(self, session_id: str, value: str) -> str:
        message = f"origin:{session_id}:{value}".encode("utf-8")
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()[:16]


class NetworkCoLocationStrategy(IAntiCheatSignalStrategy):
    """
    מי שנרשם מחוץ לרשת של הכיתה. רק מוריד אמון ולעולם לא חוסם:
    גם סטודנט שיושב בכיתה עם VPN או גלישה סלולרית נראה כך.
    """

    name = "network_colocation"

    def evaluate(self, snapshot: SessionSnapshot) -> dict[str, list[TrustSignal]]:
        located = [a for a in snapshot.attendees if a.facts.network]
        classroom = self.dominant_networks([a.facts.network for a in located])
        if not classroom:
            return {}
        signal = TrustSignal(
            self.name, OUTLIER_PENALTY, "REMOTE_NETWORK_OUTLIER", "רשת חריגה: לא הרשת של רוב הכיתה", Severity.MEDIUM
        )
        return {a.student_id: [signal] for a in located if a.facts.network not in classroom}

    @staticmethod
    def dominant_networks(networks: list[str]) -> set[str]:
        if len(networks) < BASELINE_CHECKINS:
            return set()
        threshold = max(MIN_CLUSTER, math.ceil(len(networks) * MIN_CLUSTER_SHARE))
        return {network for network, size in Counter(networks).items() if size >= threshold}


def _parse(value: str):
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _subnet(ip: str) -> str:
    prefix = IPV4_PREFIX if ipaddress.ip_address(ip).version == 4 else IPV6_PREFIX
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
