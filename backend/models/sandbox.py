"""
שחקני מצב ההדגמה: 40 סטודנטים שיושבים בכיתה ו-10 רמאים.

כל שחקן מתואר רק לפי מה שהטלפון שלו היה עושה (מאיזו רשת, איזה מכשיר, האם סרק בזמן אמת).
הציונים והחשדות נקבעים על ידי מנוע האמון הרגיל, ולא כתובים כאן.
"""
from dataclasses import dataclass
from enum import Enum

HEADCOUNT = 40  # כמה ראשים באמת יש בכיתה המדומה
CLASSROOM_SUBNET = "198.51.100"


class Role(str, Enum):
    LEGIT = "legit"            # בכיתה, ברשת של הכיתה
    LEGIT_VPN = "legit_vpn"    # בכיתה, אבל הטלפון יוצא דרך רשת אחרת
    COLLUDER = "colluder"      # טלפון אחד שרושם כמה חברים
    REMOTE = "remote"          # בבית, עם צילום מסך ישן של ה-QR
    GHOST = "ghost"            # סרק ויצא מהכיתה


CHEATER_ROLES = {Role.COLLUDER, Role.REMOTE, Role.GHOST}


@dataclass(frozen=True)
class CastMember:
    key: str
    name: str
    role: Role
    index: int
    title: str = ""  # רק לשתי הדמויות שהמבקר מפעיל בעצמו

    @property
    def is_persona(self) -> bool:
        return bool(self.title)

    @property
    def is_cheater(self) -> bool:
        return self.role in CHEATER_ROLES

    @property
    def scans_live(self) -> bool:
        return self.role is not Role.REMOTE

    @property
    def device(self) -> str:
        return "sandbox:shared-phone" if self.role is Role.COLLUDER else f"sandbox:{self.key}"

    @property
    def ip(self) -> str:
        if self.role in (Role.LEGIT_VPN, Role.REMOTE):
            return f"100.64.{self.index}.7"  # לכל אחד תת-רשת משלו
        return f"{CLASSROOM_SUBNET}.{self.index + 1}"

    @property
    def agent(self) -> str:
        return f"Mozilla/5.0 (ClassPulse sandbox phone {self.index})"


DANA = CastMember("dana", "דנה לוי", Role.LEGIT, 0, title="סטודנטית בכיתה")
YOAV = CastMember("yoav", "יואב רמאי", Role.REMOTE, 1, title="חיבור חשוד מרחוק")

_FIRST = ("נועה", "איתי", "תמר", "עומר", "שירה", "יונתן", "מאיה", "אורי")
_LAST = ("כהן", "מזרחי", "פרץ", "ביטון", "אברהם", "פרידמן")
_NAMES = [f"{first} {last}" for last in _LAST for first in _FIRST]  # 48 שמות שונים
_ROLES = [Role.LEGIT] * 36 + [Role.LEGIT_VPN] * 3 + [Role.COLLUDER] * 3 + [Role.REMOTE] * 3 + [Role.GHOST] * 3

CAST: tuple[CastMember, ...] = (
    DANA,
    YOAV,
    *(CastMember(f"s{i}", name, role, i) for i, (name, role) in enumerate(zip(_NAMES, _ROLES), start=2)),
)
PERSONAS = {member.key: member for member in CAST if member.is_persona}
