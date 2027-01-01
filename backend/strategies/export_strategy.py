import csv
import io
import logging
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Font, PatternFill

from interfaces.strategies import IExportStrategy
from models.domain import AttendanceRecord, Enrollment

logger = logging.getLogger(__name__)


def safe_cell(value: str) -> str:
    """שם סטודנט שמתחיל ב-= או דומיו היה רץ כנוסחה במחשב של המרצה. גרש מוביל הופך אותו לטקסט."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def _utc(timestamp: str) -> str:
    return f"{timestamp[:19]} UTC" if timestamp else ""


class ExcelExportStrategy(IExportStrategy):
    """ייצוא דוח נוכחות לקובץ Excel (XLSX) כולל תמונת הכיתה."""

    HEADERS = ["Student_Name", "Email", "Group", "Status", "Verification_Level", "Trust_Score", "Timestamp",
               "Trust_Status", "Evidence"]

    def __init__(self, uploads_dir: Path | None = None):
        self._uploads_dir = uploads_dir

    @property
    def media_type(self) -> str:
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    @property
    def file_extension(self) -> str:
        return "xlsx"

    def export(self, students: list[Enrollment], records: list[AttendanceRecord], session_id: str = None) -> bytes:
        wb = Workbook()
        ws = wb.active
        ws.title = "Attendance"
        ws.append(self.HEADERS)
        for header in ws[1]:
            header.fill = PatternFill(start_color="0172AD", end_color="0172AD", fill_type="solid")
            header.font = Font(color="FFFFFF", bold=True)

        records_by_student = {r.student_id: r for r in records}
        for st in students:
            rec = records_by_student.get(st.id)
            details = (
                [rec.status, rec.verification_level, rec.trust_score, _utc(rec.checked_in_at),
                 rec.trust_status.value, safe_cell("; ".join(s["reason_he"] for s in rec.audit_evidence))]
                if rec else ["ABSENT", "NONE", "", "-", "", ""]
            )
            ws.append([safe_cell(st.student_name), safe_cell(st.student_email), safe_cell(st.group), *details])

        for col in ws.columns:
            max_length = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = max_length + 4

        self._add_photo(ws, session_id, row=len(students) + 3)
        output = io.BytesIO()
        wb.save(output)
        return output.getvalue()

    def _add_photo(self, ws, session_id: str | None, row: int) -> None:
        if not (self._uploads_dir and session_id):
            return
        path = self._uploads_dir / f"{session_id}.jpg"
        if not path.exists():
            return
        try:
            img = XLImage(str(path))
        except OSError:  # קובץ שאינו תמונה לא ימנע מהמרצה לקבל את הדוח
            logger.warning("Skipping unreadable class photo for session %s", session_id)
            return
        img.width, img.height = 600, 400
        ws.add_image(img, f"A{row}")


class MoodleCsvExportStrategy(IExportStrategy):
    """
    CSV לייבוא ל-Moodle: התאמת סטודנטים לפי "Email address", סטטוס P/A כמו בתוסף Attendance,
    ועמודת Grade (0-100) לייבוא לגיליון הציונים.
    עמודות האמון הן למרצה. הן אינן משנות את הציון: חשד אינו הוכחה, וההחלטה נשארת אנושית.
    """

    HEADERS = ["Email address", "Full name", "Groups", "Status", "Grade", "Scan time",
               "Verification level", "Trust status", "Trust score"]

    @property
    def media_type(self) -> str:
        return "text/csv; charset=utf-8"

    @property
    def file_extension(self) -> str:
        return "csv"

    def export(self, students: list[Enrollment], records: list[AttendanceRecord], session_id: str = None) -> bytes:
        records_by_student = {r.student_id: r for r in records}
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(self.HEADERS)
        for st in students:
            rec = records_by_student.get(st.id)
            writer.writerow([
                safe_cell(st.student_email), safe_cell(st.student_name), safe_cell(st.group),
                "P" if rec else "A", 100 if rec else 0, _utc(rec.checked_in_at) if rec else "",
                *([rec.verification_level, rec.trust_status.value, rec.trust_score] if rec else ["", "", ""]),
            ])
        # BOM: בלעדיו Excel מציג עברית משובשת. Moodle מסיר אותו בעצמו
        return output.getvalue().encode("utf-8-sig")
