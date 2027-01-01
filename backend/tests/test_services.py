"""בדיקות לשירות הנוכחות (שאלות, סקרים, בקרה) ולשירות הקורסים."""
import asyncio

import pytest

from models.exceptions import ConflictError, ResourceNotFoundError, ValidationError
from services.course_service import CourseService
from services.csv_utils import decode_csv


@pytest.fixture
def courses(repo):
    return CourseService(repo)


async def open_with_checkins(service, course, students):
    session = await service.open_session(course, "שיעור 1")
    for student in students:
        await service.check_in(session.id, session.class_code, student_id=student.id)
    return session


# ---------- שאלות וסקרים ----------
@pytest.mark.asyncio
async def test_message_upgrades_verification_after_the_record_is_created(service, repo, course, add_students):
    student, = add_students(1)
    session = await open_with_checkins(service, course, [student])
    await service.send_message(session.id, student.id, "שאלה?")
    await service.writes.flush()

    assert repo.rows("messages")[0]["student_name"] == student.student_name
    assert repo.rows("attendance")[0]["verification_level"] == "VERIFIED_ACTIVE"


@pytest.mark.asyncio
async def test_only_checked_in_students_can_participate(service, course, add_students):
    add_students(1)
    session = await service.open_session(course, "שיעור 1")
    poll = await service.create_poll(session.id, "ברור?", ["כן", "לא"])
    with pytest.raises(ConflictError):
        await service.send_message(session.id, "st0", "שאלה?")
    with pytest.raises(ConflictError):
        await service.vote(session.id, poll["id"], "st0", "כן")


@pytest.mark.asyncio
async def test_poll_flow(service, repo, course, add_students):
    first, second = add_students(2)
    session = await open_with_checkins(service, course, [first, second])
    old = await service.create_poll(session.id, "ישן", ["א", "ב"])
    poll = await service.create_poll(session.id, "ברור?", ["כן", " לא ", "כן", ""])
    assert poll["options"] == ["כן", "לא"]

    votes = await asyncio.gather(*(service.vote(session.id, poll["id"], first.id, "כן") for _ in range(5)))
    assert sum(votes) == 1
    with pytest.raises(ValidationError):
        await service.vote(session.id, poll["id"], second.id, "אולי")
    with pytest.raises(ConflictError):
        await service.vote(session.id, old["id"], second.id, "א")

    await service.writes.flush()
    assert repo.get_record("polls", old["id"])["status"] == "closed"
    assert await service.poll_results(session.id, poll["id"]) == [
        {"student_id": first.id, "student_name": first.student_name, "answer": "כן"}
    ]
    assert len(repo.rows("poll_votes")) == 1


@pytest.mark.asyncio
async def test_live_state_survives_restart(service, make_service, course, add_students):
    student, = add_students(1)
    session = await open_with_checkins(service, course, [student])
    poll = await service.create_poll(session.id, "ברור?", ["כן", "לא"])
    await service.send_message(session.id, student.id, "שאלה?")
    await service.vote(session.id, poll["id"], student.id, "כן")
    await service.writes.flush()

    before = await service.live(session.id)
    after = await make_service().live(session.id)
    for attribute in ("session", "course", "roster", "records", "messages", "votes", "active_poll"):
        assert getattr(after, attribute) == getattr(before, attribute), attribute


@pytest.mark.asyncio
async def test_lecturer_events_are_not_sent_to_students(service, course, add_students):
    student, = add_students(1)
    session = await service.open_session(course, "שיעור 1")
    hub = service.hub
    with hub.subscribe(hub.lecturer_channel(session.id)) as lecturer, \
            hub.subscribe(hub.student_channel(session.id)) as students:
        await service.check_in(session.id, session.class_code, student_id=student.id)
        await service.send_message(session.id, student.id, "שאלה?")
        await service.create_poll(session.id, "ברור?", ["כן", "לא"])
        assert [lecturer.get_nowait()["type"] for _ in range(3)] == ["attendance", "message", "attendance"]
        assert students.get_nowait()["type"] == "poll_opened"
        assert students.empty()
    assert not hub._channels


# ---------- בקרת נוכחות ----------
@pytest.mark.asyncio
async def test_audit_headcount(service, repo, course, add_students):
    active, passive, manual, _ = add_students(4)
    session = await open_with_checkins(service, course, [active, passive])
    await service.manual_override(session.id, manual.id)
    await service.send_message(session.id, active.id, "שאלה?")

    result = await asyncio.to_thread(service.audit_headcount, await service.live(session.id), b"img", "image/jpeg")

    assert result.report.registered_count == 3
    assert result.report.ai_headcount == 20  # MockHeadcountStrategy מחזיר 20
    # הסטודנט הלא פעיל מקבל דרגת חשד גבוהה יותר ולכן מופיע ראשון
    assert result.students[0]["student_id"] == passive.id
    assert {s["student_id"]: s["level"] for s in result.students[1:]} == {active.id: "NONE", manual.id: "NONE"}
    assert repo.get_record("sessions", session.id)["ai_headcount"] == 20


@pytest.mark.asyncio
async def test_override_rejects_student_of_another_course(service, course, add_students):
    add_students(1)
    session = await service.open_session(course, "שיעור 1")
    with pytest.raises(ResourceNotFoundError):
        await service.manual_override(session.id, "stranger")


# ---------- קורסים ----------
HEBREW_ROSTER = 'שם פרטי,שם משפחה,"דוא""ל",קבוצות\nדנה,לוי,Dana@x.co,1\nיוסי,כהן,yossi@x.co,2\n,,,\n'


def test_roster_import_is_idempotent_and_updates(courses, course):
    assert courses.import_roster(course.id, HEBREW_ROSTER) == {"added": 2, "updated": 0, "skipped": 1, "total": 2}
    assert courses.import_roster(course.id, HEBREW_ROSTER)["added"] == 0
    changed = courses.import_roster(course.id, "Full name,Email address,Group\nדנה לוי כהן,dana@x.co,3\n")
    assert changed == {"added": 0, "updated": 1, "skipped": 0, "total": 2}
    dana = next(e for e in courses.roster(course.id) if e.student_email == "dana@x.co")
    assert (dana.student_name, dana.group) == ("דנה לוי כהן", "3")


def test_roster_import_links_self_enrolled_student(courses, repo, course):
    repo.create_record("enrollments", {"id": "walkin", "course_id": course.id, "student_name": "דנה לוי"})
    courses.import_roster(course.id, HEBREW_ROSTER)
    assert repo.get_record("enrollments", "walkin")["student_email"] == "dana@x.co"


def test_roster_import_accepts_excel_hebrew_encoding_and_rejects_garbage(courses, course):
    assert courses.import_roster(course.id, decode_csv(HEBREW_ROSTER.encode("cp1255")))["added"] == 2
    for bad in ("", "a,b\n1,2\n", "שם מלא\n"):
        with pytest.raises(ValidationError):
            courses.import_roster(course.id, bad)


def test_demo_roster_imports_60_students(courses, course):
    from settings import DEMO_ROSTER_CSV
    assert courses.import_roster(course.id, decode_csv(DEMO_ROSTER_CSV.read_bytes()))["added"] == 60


def test_course_validation(courses):
    for bad in ({"name": " "}, {"name": "x", "anti_cheat_mode": "none"}, {"name": "x", "code": "c" * 51}):
        with pytest.raises(ValidationError):
            courses.create("lec1", **bad)
