"""בדיקות למנוע הרישום: מקביליות, אידמפוטנטיות, תור הכתיבה והתאוששות מתקלות."""
import asyncio
import re
import time

import pytest

from models.exceptions import (
    ConflictError, ExternalServiceError, InvalidCredentialsError, ResourceNotFoundError, SessionClosedError,
)

pytestmark = pytest.mark.asyncio


async def test_75_concurrent_checkins_with_15_duplicates(service, repo, course, add_students):
    students = add_students(60)
    session = await service.open_session(course, "שיעור 1")
    repo.write_delay_s = 0.005  # כתיבה איטית כמו ב-SQLite אמיתי
    arrivals = students + students[:15]

    started = time.perf_counter()
    results = await asyncio.gather(*(
        service.check_in(session.id, session.class_code, student_name=s.student_name) for s in arrivals
    ))
    answered_in = time.perf_counter() - started
    await service.writes.flush()
    total = time.perf_counter() - started

    assert sum(is_new for is_new, _ in results) == 60
    assert len({record.id for _, record in results}) == 60
    assert sorted(r["student_id"] for r in repo.rows("attendance")) == sorted(s.id for s in students)
    assert service.writes.pending == 0 and service.writes.rejected == []
    assert repo.max_parallel_writes == 1  # אין תחרות על הנעילה של SQLite
    assert answered_in < 0.5  # התשובות אינן ממתינות ל-60 הכתיבות
    assert total < 2


async def test_cold_start_stampede_loads_session_once(service, make_service, repo, course, add_students):
    """השרת הופעל מחדש באמצע השיעור, וכל הכיתה נרשמת יחד."""
    students = add_students(60)
    session = await service.open_session(course, "שיעור 1")
    await service.check_in(session.id, session.class_code, student_id=students[0].id)
    await service.writes.flush()

    restarted = make_service()
    loads = []
    original = restarted._load
    restarted._load = lambda sid: loads.append(sid) or original(sid)
    results = await asyncio.gather(*(
        restarted.check_in(session.id, session.class_code, student_id=s.id) for s in students
    ))
    await restarted.writes.flush()

    assert loads == [session.id]
    assert sum(is_new for is_new, _ in results) == 59  # הרישום שלפני ההפעלה מחדש נשמר
    assert len(repo.rows("attendance")) == 60


async def test_outage_is_retried_and_nothing_is_lost(service, repo, course, add_students):
    students = add_students(10)
    session = await service.open_session(course, "שיעור 1")
    repo.fail_next_writes = 5

    for student in students:
        await service.check_in(session.id, session.class_code, student_id=student.id)
    await service.writes.flush()

    assert len(repo.rows("attendance")) == 10
    assert service.writes.rejected == []


async def test_close_flushes_and_blocks_late_checkins(service, repo, course, add_students):
    students = add_students(3)
    session = await service.open_session(course, "שיעור 1")
    repo.write_delay_s = 0.01
    for student in students[:2]:
        await service.check_in(session.id, session.class_code, student_id=student.id)

    closed = await service.close_session(session.id)

    assert len(repo.rows("attendance")) == 2
    assert closed["status"] == "closed" and closed["final_headcount"] == 2 and closed["unsaved_records"] == 0
    stored = repo.get_record("sessions", session.id)
    assert stored["status"] == "closed" and stored["closed_at"]
    with pytest.raises(SessionClosedError):
        await service.check_in(session.id, session.class_code, student_id=students[2].id)


async def test_failed_close_keeps_session_open(service, repo, course, add_students):
    student, = add_students(1)
    session = await service.open_session(course, "שיעור 1")
    original, repo.update_record = repo.update_record, lambda *a: (_ for _ in ()).throw(ExternalServiceError("x", 503))
    with pytest.raises(ExternalServiceError):
        await service.close_session(session.id)

    repo.update_record = original
    is_new, _ = await service.check_in(session.id, session.class_code, student_id=student.id)
    assert is_new
    assert (await service.close_session(session.id))["status"] == "closed"


async def test_checkin_validation(service, course, add_students):
    add_students(1)
    session = await service.open_session(course, "שיעור 1")
    assert re.fullmatch(r"[A-Z0-9]{6}", session.class_code)

    with pytest.raises(InvalidCredentialsError):
        await service.check_in(session.id, "WRONG1", student_name="סטודנט 0")
    with pytest.raises(ResourceNotFoundError):
        await service.check_in(session.id, session.class_code, student_name="לא קיים")
    with pytest.raises(ResourceNotFoundError):
        await service.check_in("missing", session.class_code, student_name="סטודנט 0")
    is_new, _ = await service.check_in(session.id, f" {session.class_code.lower()} ", student_name=" סטודנט   0 ")
    assert is_new


async def test_open_sessions_get_different_codes(service, course, monkeypatch):
    codes = iter("AAAAAA" "AAAAAA" "BBBBBB")
    monkeypatch.setattr("services.attendance_service.secrets.choice", lambda _: next(codes))
    monkeypatch.setattr("services.attendance_service.new_record_id", iter(["s1", "s2"]).__next__)
    first = await service.open_session(course, "א")
    second = await service.open_session(course, "ב")
    assert (first.class_code, second.class_code) == ("AAAAAA", "BBBBBB")


async def test_students_with_the_same_name_are_told_apart(service, repo, course):
    for i, account in enumerate(["dana.one", "dana.two"]):
        repo.create_record("enrollments", {
            "id": f"d{i}", "course_id": course.id, "student_name": "דנה לוי", "student_email": f"{account}@x.co",
        })
    session = await service.open_session(course, "שיעור 1")
    with pytest.raises(ConflictError):
        await service.check_in(session.id, session.class_code, student_name="דנה לוי")

    names = await service.student_names(session.id, session.class_code)
    records = [(await service.check_in(session.id, session.class_code, student_name=n))[1] for n in names]
    assert {r.student_id for r in records} == {"d0", "d1"}


async def test_open_enrollment_adds_student_once(service, repo, course):
    course.open_enrollment = True
    session = await service.open_session(course, "שיעור 1")
    results = await asyncio.gather(*(
        service.check_in(session.id, session.class_code, student_name="אורח חדש") for _ in range(5)
    ))
    await service.writes.flush()
    assert sum(is_new for is_new, _ in results) == 1
    assert len(repo.rows("enrollments")) == len(repo.rows("attendance")) == 1


async def test_metrics_measure_speed_and_ignore_manual_override(service, course, add_students, monkeypatch):
    students = add_students(3)
    session = await service.open_session(course, "שיעור 1")
    times = iter(["2027-01-01 10:00:00.000Z", "2027-01-01 10:00:12.500Z", "2027-01-01 11:00:00.000Z"])
    monkeypatch.setattr("services.attendance_service.utc_now", lambda: next(times))
    await service.check_in(session.id, session.class_code, student_id=students[0].id)
    await service.check_in(session.id, session.class_code, student_id=students[1].id)
    await service.manual_override(session.id, students[2].id)

    metrics = (await service.attendance_view(session.id))["metrics"]
    assert metrics == {
        "checkin_count": 2, "elapsed_seconds": 12.5, "present_count": 3, "roster_size": 3,
        "first_checkin_at": "2027-01-01 10:00:00.000Z", "last_checkin_at": "2027-01-01 10:00:12.500Z",
    }


async def test_device_id_is_never_stored_raw(service, repo, course, add_students):
    student, = add_students(1)
    session = await service.open_session(course, "שיעור 1")
    await service.check_in(session.id, session.class_code, student_id=student.id, device_id="my-phone")
    await service.writes.flush()
    stored = repo.rows("attendance")[0]["device_hash"]
    assert len(stored) == 64 and "my-phone" not in stored
