import os
from concurrent.futures import ThreadPoolExecutor

from interfaces.repository import IDataRepository
from interfaces.strategies import ISimilarityStrategy
from models.exceptions import ResourceNotFoundError
from repositories.query import equals, new_record_id
from services.csv_utils import cell, find_column, read_rows
from services.github_client import GitHubClient

MAX_WORKERS = 8


class RepoComparisonService:
    COLLECTION = "repos"

    def __init__(self, repo: IDataRepository, github_client: GitHubClient, similarity_strategy: ISimilarityStrategy):
        self.repo = repo
        self.github = github_client
        self.similarity = similarity_strategy
        self.threshold = float(os.getenv("SIMILARITY_THRESHOLD", "0.6"))
        self._fingerprint_cache: dict[str, set[int]] = {}

    # ---------- ייבוא CSV של המרצה ----------
    def import_repos_csv(self, course_id: str, csv_text: str) -> dict:
        headers, rows = read_rows(csv_text)
        url_col = find_column(headers, contains=("github",))
        if not url_col:
            raise ResourceNotFoundError("לא נמצאה עמודת קישור GitHub בקובץ ה-CSV.")
        name_col = (
            find_column(headers, exact=("name", "שם", "שם מלא", "full name"), contains=("name", "שם"))
            or find_column(headers, contains=("email", "דוא"))
        )

        existing = {r.get("repo_url"): r["id"] for r in self._records(course_id)}
        added = updated = skipped = 0

        for row in rows:
            url = cell(row, url_col)
            if not url:
                skipped += 1
                continue
            data = {"course_id": course_id, "student_name": cell(row, name_col), "repo_url": url}
            if url in existing:
                self.repo.update_record(self.COLLECTION, existing[url], data)
                updated += 1
            else:
                existing[url] = self.repo.create_record(self.COLLECTION, {"id": new_record_id(), **data})["id"]
                added += 1

        self._fingerprint_cache.clear()
        return {"added": added, "updated": updated, "skipped": skipped}

    # ---------- עזרים ----------
    def _records(self, course_id: str) -> list[dict]:
        return self.repo.get_records(self.COLLECTION, equals(course_id=course_id))

    def count(self, course_id: str) -> int:
        return len(self._records(course_id))

    @staticmethod
    def _key(url: str) -> tuple:
        parsed = GitHubClient.parse_repo_url(url)
        return (parsed[0].lower(), parsed[1].lower()) if parsed else (url.strip().lower(),)

    def _fingerprint(self, url: str) -> set[int]:
        if url not in self._fingerprint_cache:
            sources = self.github.fetch_code(url)
            if not sources:
                raise ResourceNotFoundError(f"לא נמצאו קבצי קוד במאגר: {url}")
            self._fingerprint_cache[url] = self.similarity.fingerprint(sources)
        return self._fingerprint_cache[url]

    # ---------- ציון אחד: המטלה מול כל מטלות הקורס ----------
    def compare(self, course_id: str, my_repo_url: str) -> dict:
        records = self._records(course_id)
        if not records:
            raise ResourceNotFoundError("המאגר ריק. המרצה צריך להעלות קובץ קישורים קודם.")

        my_fp = self._fingerprint(my_repo_url)  # שגיאה במטלה עצמה מוחזרת למשתמש
        my_key = self._key(my_repo_url)

        others = [
            r["repo_url"] for r in records
            if r.get("repo_url") and self._key(r["repo_url"]) != my_key
        ]

        def safe_fingerprint(url: str):
            try:
                return self._fingerprint(url)
            except Exception:
                return None

        # הורדה וניתוח של כל המטלות במקביל
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            fingerprints = list(pool.map(safe_fingerprint, others))

        scores = [self.similarity.score(my_fp, fp) for fp in fingerprints if fp]
        best = max(scores) if scores else 0.0

        return {
            "similarity": round(best * 100, 1),
            "flagged": best >= self.threshold,
            "threshold": round(self.threshold * 100),
            "compared_count": len(scores),
            "failed_count": len(others) - len(scores),
        }

    # ---------- גרסה לסטודנט: אותו ציון, בלי פרטים נוספים ----------
    def compare_for_student(self, course_id: str, my_repo_url: str) -> dict:
        full = self.compare(course_id, my_repo_url)
        return {
            "similarity": full["similarity"],
            "flagged": full["flagged"],
            "threshold": full["threshold"],
            "compared_count": full["compared_count"],
        }
