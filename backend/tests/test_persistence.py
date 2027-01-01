"""בדיקות לשכבת מסד הנתונים: עימוד, חידוש טוקן, מסננים בטוחים ונעילת הסכמה."""
from unittest.mock import MagicMock

import pytest

from models.exceptions import ExternalServiceError, ValidationError
from repositories import pocketbase_schema as schema
from repositories.pocketbase_repo import PAGE_SIZE, PocketBaseRepository
from repositories.query import equals, stable_record_id


class FakeResponse:
    def __init__(self, body=None, status=200):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} http://pocketbase:8090/secret", response=self)


@pytest.fixture
def pb():
    repo = PocketBaseRepository("http://pb", "admin", "pw")
    repo._session = MagicMock()
    repo._session.post.return_value = FakeResponse({"token": "fresh"})
    return repo


def serve_pages(total):
    rows = [{"id": f"r{i}"} for i in range(total)]

    def respond(method, url, params=None, **_):
        start = (params["page"] - 1) * params["perPage"]
        return FakeResponse({"items": rows[start:start + params["perPage"]]})
    return respond


@pytest.mark.parametrize("total,pages", [(0, 1), (499, 1), (500, 2), (1203, 3)])
def test_get_records_paginates_beyond_500(pb, total, pages):
    pb._session.request.side_effect = serve_pages(total)
    records = pb.get_records("attendance", equals(session_id="s1"), "-created")

    assert [r["id"] for r in records] == [f"r{i}" for i in range(total)]
    assert pb._session.request.call_count == pages
    params = pb._session.request.call_args.kwargs["params"]
    assert params["perPage"] == PAGE_SIZE
    assert params["filter"] == 'session_id="s1"'
    assert params["sort"] == "-created,@rowid"


@pytest.mark.parametrize("status", [401, 403])
def test_expired_superuser_token_is_renewed(pb, status):
    pb._token = "stale"
    pb._session.request.side_effect = [FakeResponse(status=status), FakeResponse({"id": "r1"})]

    assert pb.get_record("courses", "r1") == {"id": "r1"}
    assert pb._session.request.call_args.kwargs["headers"] == {"Authorization": "Bearer fresh"}


def test_get_record_returns_none_for_missing_or_malformed_id(pb):
    pb._session.request.return_value = FakeResponse(status=404)
    assert pb.get_record("courses", "missing") is None
    pb._session.request.reset_mock()
    assert pb.get_record("courses", "../../lecturers/records/x") is None
    pb._session.request.assert_not_called()


def test_count_does_not_load_the_records(pb):
    pb._session.request.return_value = FakeResponse({"items": [{"id": "r1"}], "totalItems": 100_000})
    assert pb.count_records("attendance", equals(course_id="c1")) == 100_000
    assert pb._session.request.call_args.kwargs["params"] == {"perPage": 1, "fields": "id", "filter": 'course_id="c1"'}


def test_errors_do_not_leak_internal_urls(pb):
    pb._session.request.return_value = FakeResponse(status=500)
    with pytest.raises(ExternalServiceError) as err:
        pb.get_records("attendance")
    assert "pocketbase" not in str(err.value)
    assert err.value.is_transient


def test_filter_rejects_injection():
    assert equals(a="1", b="x y") == 'a="1" && b="x y"'
    for payload in ('x" || id!="', "x\\", "x\n"):
        with pytest.raises(ValidationError):
            equals(session_id=payload)


def test_stable_record_id_is_deterministic_and_valid():
    first = stable_record_id("s1", "st1")
    assert first == stable_record_id("s1", "st1")
    assert first != stable_record_id("s1s", "t1")
    assert len(first) == 15 and first.isalnum() and first == first.lower()


# ---------- סכמה ----------
class FakeCollectionsApi:
    base_url = "http://pb"

    def __init__(self, collections):
        self.collections = collections
        self.calls = []

    def request(self, method, path, json=None, params=None):
        if method == "GET":
            return {"items": self.collections}
        self.calls.append((method, path, json))
        return {}


def run_bootstrap(monkeypatch, collections):
    monkeypatch.setattr(schema.PocketBaseSchemaManager, "_wait_until_ready", lambda self: None)
    api = FakeCollectionsApi(collections)
    schema.PocketBaseSchemaManager(api).bootstrap()
    return api.calls


def test_new_collections_are_locked_and_have_timestamps(monkeypatch):
    calls = run_bootstrap(monkeypatch, [])
    assert {c[2]["name"] for c in calls} == set(schema.COLLECTIONS)
    for _, _, body in calls:
        assert all(rule in body and body[rule] is None for rule in schema.RULES)
        fields = {f["name"]: f for f in body["fields"]}
        assert fields["created"] == {"name": "created", "type": "autodate", "onCreate": True, "onUpdate": False}
        assert fields["updated"] == {"name": "updated", "type": "autodate", "onCreate": True, "onUpdate": True}


def test_old_public_collection_is_upgraded_without_losing_fields(monkeypatch):
    public = {rule: "" for rule in schema.RULES}
    old_fields = [{"id": "f1", "name": "id", "type": "text"}, {"id": "f2", "name": "legacy", "type": "text"}]
    calls = run_bootstrap(monkeypatch, [
        {"id": "c1", "name": "sessions", "type": "base", "fields": old_fields, "indexes": [], **public},
        {"id": "c2", "name": "students", "type": "base", "fields": [], **public},
        {"id": "c3", "name": "_superusers", "type": "auth", "system": True, **public},
    ])
    patches = {path.rsplit("/", 1)[1]: body for method, path, body in calls if method == "PATCH"}

    names = [f["name"] for f in patches["c1"]["fields"]]
    assert names[:2] == ["id", "legacy"]
    assert {"course_id", "lecturer_id", "opened_at", "created", "updated"} <= set(names)
    assert all(patches["c1"][rule] is None for rule in schema.RULES)
    # טבלת הסטודנטים הישנה מכילה פרטים אישיים וננעלת גם היא
    assert patches["c2"] == {rule: None for rule in schema.RULES}
    assert "c3" not in patches


def test_bootstrap_is_idempotent(monkeypatch):
    current = [
        {"id": name, "name": name, "type": "base", "fields": fields + schema.TIMESTAMPS,
         "indexes": schema.INDEXES.get(name, []), **schema.LOCKED_RULES}
        for name, fields in schema.COLLECTIONS.items()
    ]
    assert run_bootstrap(monkeypatch, current) == []
