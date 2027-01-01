import csv
import io

from models.exceptions import ValidationError


def decode_csv(content: bytes) -> str:
    """Excel בעברית שומר לעיתים ב-Windows-1255 ולא ב-UTF-8."""
    for encoding in ("utf-8-sig", "cp1255"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValidationError("קידוד הקובץ אינו נתמך. יש לשמור אותו כ-CSV UTF-8.")


def read_rows(csv_text: str) -> tuple[list[str], list[dict]]:
    try:
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
        rows = list(reader)
    except csv.Error as exc:
        raise ValidationError("קובץ ה-CSV אינו תקין.") from exc
    return list(reader.fieldnames or []), rows


def find_column(headers: list[str], exact: tuple[str, ...] = (), contains: tuple[str, ...] = ()) -> str | None:
    """מאתר עמודה לפי שם מדויק, ואם אין, לפי חלק מהשם. ללא תלות ברישיות."""
    normalized = {h: (h or "").strip().lower() for h in headers}
    return (
        next((h for h in headers if normalized[h] in exact), None)
        or next((h for h in headers if any(k in normalized[h] for k in contains)), None)
    )


def cell(row: dict, column: str | None) -> str:
    return (row.get(column) or "").strip() if column else ""
