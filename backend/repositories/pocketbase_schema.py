"""הגדרת הסכמה של PocketBase 0.25.9, ויצירה / שדרוג / נעילה שלה בעליית השרת."""
import logging
import time

import requests

from models.engagement import MAX_COMMENT_LENGTH
from models.exceptions import ExternalServiceError
from repositories.pocketbase_repo import PocketBaseRepository

logger = logging.getLogger(__name__)

RULES = ("listRule", "viewRule", "createRule", "updateRule", "deleteRule")
LOCKED_RULES = {rule: None for rule in RULES}  # None = superuser בלבד. מחרוזת ריקה = ציבורי!

# ברירת המחדל של שדה טקסט ב-PocketBase היא 5,000 תווים, פחות מדי לסיכום שיעור
LONG_TEXT_MAX = 200_000


def _text(name: str, required: bool = False, max_length: int = 0) -> dict:
    return {"name": name, "type": "text", "required": required, "max": max_length}


def _number(name: str) -> dict:
    # required במספר פוסל את הערך 0, ולכן השדה תמיד רשות
    return {"name": name, "type": "number", "required": False}


def _bool(name: str) -> dict:
    # required בבוליאני פוסל את הערך false
    return {"name": name, "type": "bool", "required": False}


def _date(name: str) -> dict:
    return {"name": name, "type": "date", "required": False}


def _json(name: str, required: bool = False) -> dict:
    return {"name": name, "type": "json", "required": required}


TIMESTAMPS = [
    {"name": "created", "type": "autodate", "onCreate": True, "onUpdate": False},
    {"name": "updated", "type": "autodate", "onCreate": True, "onUpdate": True},
]

COLLECTIONS: dict[str, list[dict]] = {
    "lecturers": [
        _text("email", required=True),
        _text("name", required=True),
        _text("password_hash", required=True),
    ],
    "courses": [
        _text("lecturer_id", required=True),
        _text("name", required=True),
        _text("code"),
        _text("anti_cheat_mode", required=True),
        _bool("privacy_hash_devices"),
        _bool("open_enrollment"),
    ],
    "enrollments": [
        _text("course_id", required=True),
        _text("student_name", required=True),
        _text("student_email"),
        _text("group"),
    ],
    "sessions": [
        _text("course_id", required=True),
        _text("lecturer_id", required=True),
        _text("title", required=True),
        _text("class_code", required=True),
        _text("status", required=True),
        _number("ai_headcount"),
        _number("final_headcount"),
        _date("opened_at"),
        _date("closed_at"),
        _json("confusion_timeline"),
        _number("checkin_seconds"),
    ],
    "attendance": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("student_id", required=True),
        _text("student_name", required=True),
        _text("status", required=True),
        _text("verification_level", required=True),
        _number("trust_score"),
        _text("device_hash"),
        _date("checked_in_at"),
        _json("audit_evidence"),
        _json("checkin_facts"),
    ],
    "challenges": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("status", required=True),
        _text("target", required=True),
        _text("target_mode", required=True),
        _number("duration_seconds"),
        _date("started_at"),
        _json("results"),
    ],
    "messages": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("student_id", required=True),
        _text("student_name", required=True),
        _text("text", required=True),
        _text("status"),
    ],
    "polls": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("question", required=True),
        _json("options", required=True),
        _text("status", required=True),
        _text("kind"),
        _text("correct_answer"),
        _date("opened_at"),
    ],
    "poll_votes": [
        _text("poll_id", required=True),
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("student_id", required=True),
        _text("student_name"),
        _text("answer", required=True),
    ],
    "exit_tickets": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        {**_number("clarity_rating"), "onlyInt": True, "min": 1, "max": 5},
        _text("pace_rating", required=True),
        _json("tags"),
        _text("comment", max_length=MAX_COMMENT_LENGTH),
        _text("voter_hash", required=True),
    ],
    "session_briefs": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _json("content", required=True),
    ],
    "summaries": [
        _text("session_id", required=True),
        _text("course_id", required=True),
        _text("content", required=True, max_length=LONG_TEXT_MAX),
    ],
    "homework_reviews": [
        _text("course_id", required=True),
        _text("student_name", required=True),
        _text("repo_url", required=True),
        _text("feedback", required=True, max_length=LONG_TEXT_MAX),
    ],
    "repos": [
        _text("course_id", required=True),
        _text("student_name"),
        _text("repo_url", required=True),
    ],
}

INDEXES: dict[str, list[str]] = {
    "lecturers": ["CREATE UNIQUE INDEX `idx_lecturers_email` ON `lecturers` (`email`)"],
    "courses": ["CREATE INDEX `idx_courses_lecturer` ON `courses` (`lecturer_id`)"],
    "enrollments": ["CREATE INDEX `idx_enrollments_course` ON `enrollments` (`course_id`)"],
    "sessions": [
        "CREATE INDEX `idx_sessions_course` ON `sessions` (`course_id`)",
        "CREATE INDEX `idx_sessions_code` ON `sessions` (`class_code`, `status`)",
    ],
    "attendance": [
        "CREATE INDEX `idx_attendance_session` ON `attendance` (`session_id`)",
        "CREATE INDEX `idx_attendance_course` ON `attendance` (`course_id`)",
    ],
    "challenges": ["CREATE INDEX `idx_challenges_session` ON `challenges` (`session_id`)"],
    "messages": ["CREATE INDEX `idx_messages_session` ON `messages` (`session_id`)"],
    "polls": ["CREATE INDEX `idx_polls_session` ON `polls` (`session_id`)"],
    "poll_votes": ["CREATE INDEX `idx_poll_votes_session` ON `poll_votes` (`session_id`)"],
    "exit_tickets": [
        "CREATE UNIQUE INDEX `idx_exit_tickets_voter` ON `exit_tickets` (`voter_hash`)",
        "CREATE INDEX `idx_exit_tickets_session` ON `exit_tickets` (`session_id`)",
        "CREATE INDEX `idx_exit_tickets_course` ON `exit_tickets` (`course_id`)",
    ],
    "session_briefs": ["CREATE UNIQUE INDEX `idx_session_briefs_session` ON `session_briefs` (`session_id`)"],
    "repos": ["CREATE INDEX `idx_repos_course` ON `repos` (`course_id`)"],
}


class PocketBaseSchemaManager:
    def __init__(self, repo: PocketBaseRepository, ready_timeout_s: float = 90):
        self.repo = repo
        self.ready_timeout_s = ready_timeout_s

    def bootstrap(self) -> None:
        """
        מביא את מסד הנתונים למצב תקין ונעול. כשל כאן עוצר את השרת בכוונה:
        עדיף שרת שלא עולה על שרת שרץ מול טבלאות פתוחות לציבור.
        """
        self._wait_until_ready()
        existing = {c["name"]: c for c in self._list_collections()}
        for name, fields in COLLECTIONS.items():
            if name in existing:
                self._upgrade(existing[name], fields + TIMESTAMPS, INDEXES.get(name, []))
            else:
                self._create(name, fields + TIMESTAMPS, INDEXES.get(name, []))
        # גם טבלאות שאינן שלנו: students הישנה (פרטים אישיים) ו-users שנוצרת כברירת מחדל
        for name, collection in existing.items():
            if name not in COLLECTIONS and not collection.get("system"):
                self._lock(collection)

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self.ready_timeout_s
        while True:
            try:
                requests.get(f"{self.repo.base_url}/api/health", timeout=2).raise_for_status()
                return
            except requests.RequestException as exc:
                if time.monotonic() >= deadline:
                    raise ExternalServiceError("PocketBase אינו זמין.") from exc
                time.sleep(1)

    def _list_collections(self) -> list[dict]:
        return self.repo.request("GET", "/api/collections", params={"perPage": 500})["items"]

    def _create(self, name: str, fields: list[dict], indexes: list[str]) -> None:
        logger.info("Creating collection %s", name)
        self.repo.request("POST", "/api/collections", json={
            "name": name, "type": "base", "fields": fields, "indexes": indexes, **LOCKED_RULES,
        })

    def _upgrade(self, collection: dict, wanted: list[dict], indexes: list[str]) -> None:
        # PATCH מחליף את כל רשימת השדות, ולכן תמיד שולחים גם את הקיימים: שדה שחסר ברשימה נמחק עם הנתונים
        fields = [dict(f) for f in collection.get("fields", [])]
        by_name = {f["name"]: f for f in fields}
        patch: dict = {}

        for field in wanted:
            current = by_name.get(field["name"])
            if current is None:
                fields.append(field)
                patch["fields"] = fields
            elif field.get("max", 0) > (current.get("max") or 0):
                current["max"] = field["max"]
                patch["fields"] = fields

        current_indexes = collection.get("indexes") or []
        missing = [ix for ix in indexes if not any(_index_name(ix) in cur for cur in current_indexes)]
        if missing:
            patch["indexes"] = current_indexes + missing
        if _is_exposed(collection):
            patch.update(LOCKED_RULES)

        if patch:
            logger.info("Upgrading collection %s: %s", collection["name"], sorted(patch))
            self.repo.request("PATCH", f"/api/collections/{collection['id']}", json=patch)

    def _lock(self, collection: dict) -> None:
        if not _is_exposed(collection):
            return
        logger.warning("Locking collection %s to superusers only", collection["name"])
        rules = RULES if collection.get("type") != "view" else ("listRule", "viewRule")
        self.repo.request(
            "PATCH", f"/api/collections/{collection['id']}", json={rule: None for rule in rules}
        )


def _is_exposed(collection: dict) -> bool:
    return any(collection.get(rule) is not None for rule in RULES)


def _index_name(statement: str) -> str:
    return statement.split("`")[1]
