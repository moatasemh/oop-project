from interfaces.repository import IDataRepository
from models.exceptions import ValidationError
from repositories.query import new_record_id
from services.ai_service import AIService
from services.csv_utils import cell, find_column, read_rows


class InsightsService:
    """סיכום שיעורים ומשוב על מטלות בעזרת AI. כל הפעולות חוסמות ומיועדות לתהליכון רקע."""

    def __init__(self, repo: IDataRepository, ai_service: AIService):
        self.repo = repo
        self.ai = ai_service

    def summarize_lecture(self, session_id: str, course_id: str, content: bytes, mime_type: str) -> dict:
        summary = self.ai.summarize_content("", is_file=True, file_bytes=content, mime_type=mime_type)
        self.repo.create_record("summaries", {
            "id": new_record_id(), "session_id": session_id, "course_id": course_id, "content": summary,
        })
        return {"summary": summary}

    def review_homework(self, course_id: str, csv_text: str) -> dict:
        headers, rows = read_rows(csv_text)
        url_column = find_column(headers, contains=("github", "repo"))
        name_column = find_column(headers, contains=("mail", "דוא", "name", "שם"))
        if not url_column:
            raise ValidationError("לא נמצאה עמודת קישור GitHub בקובץ ה-CSV.")

        reviews = []
        for row in rows:
            name, repo_url = cell(row, name_column) or "Unknown", cell(row, url_column)
            if not repo_url:
                continue
            feedback = self.ai.review_homework(repo_url)
            self.repo.create_record("homework_reviews", {
                "id": new_record_id(), "course_id": course_id,
                "student_name": name, "repo_url": repo_url, "feedback": feedback,
            })
            reviews.append({"name": name, "repo": repo_url, "feedback": feedback})
        return {"reviews": reviews}
