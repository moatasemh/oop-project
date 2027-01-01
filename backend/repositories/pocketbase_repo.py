import logging
import threading

import requests

from interfaces.repository import IDataRepository
from models.exceptions import ExternalServiceError
from repositories.query import is_record_id

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
TIMEOUT_S = 8


class PocketBaseRepository(IDataRepository):
    """הלקוח היחיד של PocketBase. ניגש כ-superuser, מתוך הרשת הפנימית בלבד."""

    def __init__(self, base_url: str, admin_email: str, admin_password: str):
        self.base_url = base_url.rstrip("/")
        self.admin_email = admin_email
        self.admin_password = admin_password
        self._token: str | None = None
        self._auth_lock = threading.Lock()
        self._session = requests.Session()

    # ---------- אימות ותקשורת ----------
    def _authenticate(self, stale_token: str | None = None) -> str:
        with self._auth_lock:
            # תהליכון אחר כבר חידש את הטוקן בזמן שהמתנו
            if self._token and self._token != stale_token:
                return self._token
            try:
                res = self._session.post(
                    f"{self.base_url}/api/collections/_superusers/auth-with-password",
                    json={"identity": self.admin_email, "password": self.admin_password},
                    timeout=TIMEOUT_S,
                )
                res.raise_for_status()
                self._token = res.json()["token"]
                return self._token
            except requests.RequestException as exc:
                logger.error("PocketBase superuser authentication failed: %s", exc)
                # תמיד תקלה זמנית: כתיבה בתור צריכה להמתין לתיקון האימות ולא להיזרק
                raise ExternalServiceError("כשל באימות מול מסד הנתונים.") from exc

    def request(self, method: str, path: str, **kwargs) -> dict:
        """בקשה מאומתת ל-API של PocketBase, עם חידוש טוקן אוטומטי פעם אחת."""
        url = f"{self.base_url}{path}"
        token = self._token or self._authenticate()
        try:
            res = self._send(method, url, token, **kwargs)
            # טוקן שפג נחשב לאורח, וטבלה נעולה (rule=null) עונה לאורח 403 ולא 401
            if res.status_code in (401, 403):
                res = self._send(method, url, self._authenticate(stale_token=token), **kwargs)
            res.raise_for_status()
            return res.json() if res.status_code != 204 else {}
        except requests.RequestException as exc:
            # הפרטים (כתובת פנימית ומסנן) נשארים בלוג ולא נשלחים למשתמש
            status = _status_of(exc)
            if status != 404:
                logger.warning("PocketBase %s %s failed: %s", method, path, _error_details(exc))
            raise ExternalServiceError("שגיאת תקשורת מול מסד הנתונים.", status) from exc

    def _send(self, method: str, url: str, token: str, **kwargs):
        return self._session.request(
            method, url, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT_S, **kwargs
        )

    # ---------- IDataRepository ----------
    def get_records(self, collection: str, filter_str: str = "", sort_str: str = "") -> list[dict]:
        params: dict = {
            "perPage": PAGE_SIZE,
            "skipTotal": 1,
            # ‏@rowid כשובר שוויון: בלעדיו רשומה עלולה להופיע פעמיים או להיעלם במעבר בין עמודים
            "sort": f"{sort_str},@rowid" if sort_str else "@rowid",
        }
        if filter_str:
            params["filter"] = filter_str

        records: list[dict] = []
        page = 1
        while True:
            data = self.request(
                "GET", f"/api/collections/{collection}/records", params={**params, "page": page}
            )
            items = data.get("items", [])
            records.extend(items)
            if len(items) < PAGE_SIZE:
                return records
            page += 1

    def count_records(self, collection: str, filter_str: str = "") -> int:
        params = {"perPage": 1, "fields": "id", **({"filter": filter_str} if filter_str else {})}
        return self.request("GET", f"/api/collections/{collection}/records", params=params)["totalItems"]

    def get_record(self, collection: str, record_id: str) -> dict | None:
        if not is_record_id(record_id):
            return None
        try:
            return self.request("GET", f"/api/collections/{collection}/records/{record_id}")
        except ExternalServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

    def create_record(self, collection: str, data: dict) -> dict:
        return self.request("POST", f"/api/collections/{collection}/records", json=data)

    def update_record(self, collection: str, record_id: str, data: dict) -> dict:
        return self.request("PATCH", f"/api/collections/{collection}/records/{record_id}", json=data)

    def delete_record(self, collection: str, record_id: str) -> None:
        self.request("DELETE", f"/api/collections/{collection}/records/{record_id}")


def _status_of(exc: requests.RequestException) -> int | None:
    return exc.response.status_code if exc.response is not None else None


def _error_details(exc: requests.RequestException) -> str:
    return f"{exc} {exc.response.text[:500]}" if exc.response is not None else str(exc)
