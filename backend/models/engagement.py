"""מודלים של השתתפות חיה בשיעור: תבניות סקר מוכנות."""
from dataclasses import dataclass

CUSTOM_POLL = "custom"


@dataclass(frozen=True)
class PollTemplate:
    """סקר שנשלח בלחיצה אחת, בלי להקליד דבר באמצע ההרצאה."""
    id: str
    question: str
    options: tuple[str, ...]
    correct_answer: str = ""  # התשובה שמעידה על הבנה, אם היא ידועה מראש


POLL_TEMPLATES = {template.id: template for template in (
    PollTemplate("understood", "האם החומר עד כה ברור?", ("הבנתי לגמרי", "קצת לא ברור", "איבדתי אותך"), "הבנתי לגמרי"),
    PollTemplate("board_abcd", "שאלה מהלוח — בחר תשובה", ("א", "ב", "ג", "ד")),
    PollTemplate("pace", "איך קצב השיעור?", ("אפשר להמשיך", "עוד דוגמה בבקשה", "מהיר מדי")),
)}
# רק בסקרים האלה יש תשובה נכונה שהמרצה יכול לסמן בדיעבד
MARKABLE_POLLS = {"board_abcd", CUSTOM_POLL}
