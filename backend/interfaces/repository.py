from abc import ABC, abstractmethod


class IDataRepository(ABC):
    """חוזה מופשט לגישה למסד נתונים (מאפשר החלפה ל-InMemory בבדיקות)."""

    @abstractmethod
    def get_records(self, collection: str, filter_str: str = "", sort_str: str = "") -> list[dict]:
        """מחזיר את כל הרשומות התואמות, ללא תלות בגודל העמוד של מסד הנתונים."""

    def count_records(self, collection: str, filter_str: str = "") -> int:
        """מספר הרשומות. מימוש שיודע לספור בלי לטעון אותן צריך לדרוס את המתודה."""
        return len(self.get_records(collection, filter_str))

    @abstractmethod
    def get_record(self, collection: str, record_id: str) -> dict | None:
        """מחזיר רשומה בודדת לפי מזהה, או None אם אינה קיימת."""

    @abstractmethod
    def create_record(self, collection: str, data: dict) -> dict:
        pass

    @abstractmethod
    def update_record(self, collection: str, record_id: str, data: dict) -> dict:
        pass

    @abstractmethod
    def delete_record(self, collection: str, record_id: str) -> None:
        pass
