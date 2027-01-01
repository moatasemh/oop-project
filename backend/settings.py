import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent
MIN_SECRET_LENGTH = 32
# המחשב עצמו והרשתות הפנימיות של Docker, שבהן רצים Caddy ו-cloudflared. רק להם מותר לדווח על כתובת הלקוח
DEFAULT_TRUSTED_PROXIES = "127.0.0.0/8,::1/128,172.16.0.0/12"


def _asset_dir(name: str) -> Path:
    """בקונטיינר התיקייה נמצאת ליד הקוד (/app/frontend), ובהרצה מקומית ליד backend."""
    inside = BACKEND_DIR / name
    return inside if inside.exists() else BACKEND_DIR.parent / name


FRONTEND_DIR = _asset_dir("frontend")
DEMO_ROSTER_CSV = _asset_dir("demo_assets") / "students.csv"
# לא חובה: כשהקובץ קיים, דף הבית מציג אותו במקום הסטוריבורד
DEMO_VIDEO = _asset_dir("demo_assets") / "demo_walkthrough.mp4"
UPLOADS_DIR = BACKEND_DIR / "uploads"


@dataclass(frozen=True)
class Settings:
    pocketbase_url: str
    pb_admin_email: str
    pb_admin_password: str
    jwt_secret: str
    gemini_api_key: str | None
    use_mock_ai: bool
    seed_demo: bool
    trusted_proxies: str = DEFAULT_TRUSTED_PROXIES

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            pocketbase_url=os.getenv("POCKETBASE_URL", "http://pocketbase:8090"),
            pb_admin_email=os.getenv("PB_ADMIN_EMAIL", "admin@example.com"),
            pb_admin_password=os.getenv("PB_ADMIN_PASSWORD", "1234567890"),
            jwt_secret=_jwt_secret(),
            gemini_api_key=os.getenv("GEMINI_API_KEY"),
            use_mock_ai=_flag("USE_MOCK_AI", False),
            seed_demo=_flag("SEED_DEMO", True),
            trusted_proxies=os.getenv("TRUSTED_PROXIES", "").strip() or DEFAULT_TRUSTED_PROXIES,
        )


def _flag(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() == "true"


def _jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET", "").strip()
    if not secret:
        # סוד קבוע בקוד היה מאפשר לכל מי שקרא את המאגר לזייף התחברות. סוד אקראי רק מנתק בהפעלה מחדש
        logger.warning("JWT_SECRET is not set. Using a random one: lecturers must log in again after a restart")
        return secrets.token_hex(32)
    if len(secret) < MIN_SECRET_LENGTH:
        logger.warning("JWT_SECRET is shorter than %d characters and is easy to guess", MIN_SECRET_LENGTH)
    return secret
