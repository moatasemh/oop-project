import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from facade import SmartClassFacade
from factory import SystemFactory
from models.anti_cheat import RequestOrigin
from models.domain import ClassSession, Course, Lecturer
from models.exceptions import (
    ConflictError, DomainError, ExternalServiceError, InvalidCredentialsError, PermissionDeniedError,
    RateLimitedError, ResourceNotFoundError, StaleQrError,
)
from settings import DEMO_VIDEO, FRONTEND_DIR

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

QR_LIBRARY = "https://cdn.jsdelivr.net/npm/qrcodejs@1.0.0/qrcode.min.js"
PICO_CSS = "https://cdn.jsdelivr.net/npm/@picocss/pico@2/css/pico.min.css"
SECURITY_HEADERS = {
    # גם אם קלט של סטודנט יוזרק לדף, הדפדפן לא יריץ אותו: מותרים רק קבצי הסקריפט שלנו
    "Content-Security-Policy": (
        f"default-src 'self'; script-src 'self' {QR_LIBRARY}; style-src 'self' 'unsafe-inline' {PICO_CSS}; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    # כתובת הסטודנט מכילה את הקוד הכיתתי, ואסור שתדלוף ל-CDN
    "Referrer-Policy": "no-referrer",
}
API_DOCS_PATHS = {"/docs", "/redoc"}  # הדפים של FastAPI טוענים סקריפטים מ-CDN ואינם מציגים נתונים
WS_AUTH_TIMEOUT_S = 10
WS_MAX_MESSAGE_CHARS = 2048
WS_UNAUTHORIZED, WS_NOT_FOUND, WS_TRY_AGAIN = 4401, 4404, 1013


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.facade = await asyncio.to_thread(app.state.facade_builder)
    yield
    await app.state.facade.shutdown()


app = FastAPI(title="Smart Class Teaching Tool API", lifespan=lifespan)
app.state.facade_builder = SystemFactory.bootstrap  # הבדיקות מחליפות אותו במערכת מעל מסד נתונים בזיכרון
app.mount("/static", StaticFiles(directory=FRONTEND_DIR / "static", check_dir=False), name="static")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path not in API_DOCS_PATHS:
        response.headers.update(SECURITY_HEADERS)
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
    return response


@app.exception_handler(DomainError)
async def domain_exception_handler(request: Request, exc: DomainError):
    status_code, headers = 400, None
    if isinstance(exc, InvalidCredentialsError): status_code = 401
    elif isinstance(exc, (StaleQrError, PermissionDeniedError)): status_code = 403
    elif isinstance(exc, ResourceNotFoundError): status_code = 404
    elif isinstance(exc, ConflictError): status_code = 409
    elif isinstance(exc, RateLimitedError):
        status_code, headers = 429, {"Retry-After": str(exc.retry_after_s)}
    elif isinstance(exc, ExternalServiceError):
        status_code = 502
        logger.error("%s %s failed", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=status_code, content={"detail": str(exc)}, headers=headers)


# ==========================================
# הרשאות
# ==========================================
bearer = HTTPBearer(auto_error=False)


def get_facade(request: Request) -> SmartClassFacade:
    return request.app.state.facade


Facade = Annotated[SmartClassFacade, Depends(get_facade)]


async def get_current_lecturer(
    request: Request, facade: Facade,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Lecturer:
    if credentials is None:
        raise InvalidCredentialsError("נדרשת התחברות.")
    return await facade.authenticate(credentials.credentials, request.method, request.scope["route"].path)


CurrentLecturer = Annotated[Lecturer, Depends(get_current_lecturer)]


async def get_owned_course(course_id: str, lecturer: CurrentLecturer, facade: Facade) -> Course:
    return await facade.owned_course(lecturer.id, course_id, lecturer.course_scope)


async def get_owned_session(session_id: str, lecturer: CurrentLecturer, facade: Facade) -> ClassSession:
    return await facade.owned_session(lecturer.id, session_id, lecturer.course_scope)


OwnedCourse = Annotated[Course, Depends(get_owned_course)]
OwnedSession = Annotated[ClassSession, Depends(get_owned_session)]


async def get_sandbox_session(session: OwnedSession, lecturer: CurrentLecturer) -> ClassSession:
    # פעולות ההדגמה יוצרות סטודנטים מדומים, ולכן לעולם אינן רצות על שיעור אמיתי
    if not lecturer.course_scope:
        raise PermissionDeniedError("הפעולה זמינה רק במצב הדגמה.")
    return session


SandboxSession = Annotated[ClassSession, Depends(get_sandbox_session)]


# ==========================================
# דפים
# ==========================================
@app.get("/", include_in_schema=False)
def serve_landing_page(): return FileResponse(FRONTEND_DIR / "landing.html")


@app.get("/lecturer", include_in_schema=False)
def serve_lecturer_dashboard(): return FileResponse(FRONTEND_DIR / "lecturer.html")


@app.get("/student", include_in_schema=False)
def serve_student_portal(): return FileResponse(FRONTEND_DIR / "student.html")


@app.get("/sandbox", include_in_schema=False)
def serve_sandbox(): return FileResponse(FRONTEND_DIR / "sandbox.html")


@app.api_route("/demo/walkthrough.mp4", methods=["GET", "HEAD"], include_in_schema=False)
def serve_demo_video():
    """רק הקובץ הזה: demo_assets מכילה גם רשימות סטודנטים, ולכן התיקייה עצמה אינה מוגשת."""
    if not DEMO_VIDEO.is_file():
        return Response(status_code=404)
    return FileResponse(DEMO_VIDEO, media_type="video/mp4")


@app.get("/api/health")
async def health_check(): return {"status": "ok"}


# ==========================================
# התחברות מרצים
# ==========================================
class LoginBody(BaseModel):
    email: str
    password: str


class RegisterBody(LoginBody):
    name: str


@app.post("/api/auth/register", status_code=201)
async def register(body: RegisterBody, facade: Facade):
    return await facade.register_lecturer(body.email, body.password, body.name)


@app.post("/api/auth/login")
async def login(body: LoginBody, facade: Facade):
    return await facade.login_lecturer(body.email, body.password)


@app.get("/api/auth/me")
async def me(lecturer: CurrentLecturer): return lecturer.to_dict()


# ==========================================
# קורסים (מרצה)
# ==========================================
class CourseBody(BaseModel):
    name: str
    code: str = ""
    anti_cheat_mode: str = "balanced"
    privacy_hash_devices: bool = True
    open_enrollment: bool = False


class CoursePatch(BaseModel):
    name: str | None = None
    code: str | None = None
    anti_cheat_mode: str | None = None
    privacy_hash_devices: bool | None = None
    open_enrollment: bool | None = None


@app.get("/api/courses")
async def list_courses(lecturer: CurrentLecturer, facade: Facade):
    return {"courses": await facade.list_courses(lecturer.id)}


@app.post("/api/courses", status_code=201)
async def create_course(body: CourseBody, lecturer: CurrentLecturer, facade: Facade):
    return await facade.create_course(lecturer.id, body.model_dump())


@app.get("/api/courses/{course_id}")
async def get_course(course: OwnedCourse): return course.to_dict()


@app.patch("/api/courses/{course_id}")
async def update_course(body: CoursePatch, course: OwnedCourse, facade: Facade):
    return await facade.update_course(course, body.model_dump(exclude_none=True))


@app.delete("/api/courses/{course_id}", status_code=204)
async def delete_course(course: OwnedCourse, facade: Facade):
    await facade.delete_course(course)


@app.post("/api/courses/{course_id}/roster")
async def upload_roster(course: OwnedCourse, facade: Facade, file: UploadFile = File(...)):
    return await facade.import_roster(course, await file.read())


@app.get("/api/courses/{course_id}/roster")
async def get_roster(course: OwnedCourse, facade: Facade):
    return {"students": await facade.get_roster(course)}


@app.post("/api/courses/{course_id}/sessions", status_code=201)
async def open_session(course: OwnedCourse, facade: Facade, title: str = Form("שיעור")):
    return await facade.open_session(course, title)


@app.get("/api/courses/{course_id}/sessions")
async def list_sessions(course: OwnedCourse, facade: Facade):
    return {"sessions": await facade.list_sessions(course)}


@app.get("/api/courses/{course_id}/trends")
async def course_trends(course: OwnedCourse, facade: Facade):
    return await facade.course_trends(course)


@app.post("/api/courses/{course_id}/review-homework")
async def review_homework(course: OwnedCourse, facade: Facade, file: UploadFile = File(...)):
    return await facade.review_homework(course, await file.read())


@app.post("/api/courses/{course_id}/repos/import")
async def import_repos(course: OwnedCourse, facade: Facade, file: UploadFile = File(...)):
    return await facade.import_repos(course, await file.read())


@app.get("/api/courses/{course_id}/repos/status")
async def repos_status(course: OwnedCourse, facade: Facade):
    return await facade.repos_status(course)


@app.get("/api/courses/{course_id}/repos/compare")
async def compare_repos(my_repo_url: str, course: OwnedCourse, facade: Facade):
    return await facade.compare_repo(course, my_repo_url)


# ==========================================
# ניהול שיעור (מרצה)
# ==========================================
@app.get("/api/sessions/{session_id}/attendance")
async def get_attendance(session: OwnedSession, facade: Facade):
    return await facade.get_attendance(session.id)


@app.post("/api/sessions/{session_id}/close")
async def close_session(session: OwnedSession, facade: Facade, final_headcount: int | None = Form(None, ge=0)):
    return await facade.close_session(session.id, final_headcount)


@app.post("/api/sessions/{session_id}/override/{student_id}")
async def override_student(student_id: str, session: OwnedSession, facade: Facade):
    return await facade.override_attendance(session.id, student_id)


@app.get("/api/sessions/{session_id}/export")
async def export_attendance(session: OwnedSession, facade: Facade, format: Literal["xlsx", "csv"] = "xlsx"):
    content, media_type, filename = await facade.export_attendance(session.id, format)
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.post("/api/sessions/{session_id}/audit")
async def headcount_audit(session: OwnedSession, facade: Facade, photo: UploadFile = File(...)):
    return await facade.start_audit(
        session.lecturer_id, session.id, await photo.read(), photo.content_type or "image/jpeg"
    )


@app.post("/api/sessions/{session_id}/headcount")
async def set_headcount(session: OwnedSession, facade: Facade, count: int = Form(..., ge=0)):
    return await facade.set_headcount(session.id, count)


@app.get("/api/sessions/{session_id}/audit")
async def get_audit(session: OwnedSession, facade: Facade):
    return await facade.get_audit(session.id)


class ChallengeBody(BaseModel):
    target_mode: Literal["suspects_only", "all"] = "suspects_only"
    duration_seconds: int = Field(7, ge=3, le=60)


@app.post("/api/sessions/{session_id}/challenge", status_code=201)
async def start_challenge(session: OwnedSession, facade: Facade, body: ChallengeBody = ChallengeBody()):
    return await facade.start_challenge(session.id, body.target_mode, body.duration_seconds)


@app.post("/api/sessions/{session_id}/polls", status_code=201)
async def create_poll(session: OwnedSession, facade: Facade, question: str = Form(...), options: str = Form(...)):
    return await facade.create_poll(session.id, question, options.split(","))


class QuickPollBody(BaseModel):
    template: str


@app.post("/api/sessions/{session_id}/polls/quick", status_code=201)
async def create_quick_poll(body: QuickPollBody, session: OwnedSession, facade: Facade):
    return await facade.create_quick_poll(session.id, body.template)


@app.post("/api/sessions/{session_id}/polls/{poll_id}/close")
async def close_poll(poll_id: str, session: OwnedSession, facade: Facade, correct_answer: str = Form("")):
    return await facade.close_poll(session.id, poll_id, correct_answer)


@app.get("/api/polls/{poll_id}/results")
async def get_poll_results(poll_id: str, lecturer: CurrentLecturer, facade: Facade):
    return {"results": await facade.get_poll_results(lecturer.id, poll_id)}


@app.get("/api/sessions/{session_id}/feedback/summary")
async def feedback_summary(session: OwnedSession, facade: Facade):
    return await facade.feedback_summary(session.id)


@app.post("/api/sessions/{session_id}/brief")
async def generate_brief(session: OwnedSession, lecturer: CurrentLecturer, facade: Facade):
    # מבקרי הדגמה אנונימיים אינם צורכים את מכסת ה-AI
    return await facade.generate_brief(session, use_ai=not lecturer.course_scope)


@app.get("/api/sessions/{session_id}/brief")
async def get_brief(session: OwnedSession, facade: Facade):
    return await facade.get_brief(session.id)


@app.post("/api/sessions/{session_id}/summarize")
async def summarize_lecture(
    session: OwnedSession, facade: Facade, text: str = Form(""), file: UploadFile | None = File(None)
):
    if file is not None:
        return await facade.start_summary(session, await file.read(), file.content_type or "video/mp4")
    return await facade.start_summary(session, text.encode("utf-8"), "text/plain")


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, lecturer: CurrentLecturer, facade: Facade):
    return facade.get_job(lecturer.id, job_id)


@app.get("/api/public-url")
def get_public_url(lecturer: CurrentLecturer, facade: Facade):
    return {"url": facade.get_public_tunnel_url()}


# ==========================================
# סטודנטים (ציבורי, ללא התחברות)
# ==========================================
@app.get("/api/stats/public")
async def public_stats(facade: Facade): return await facade.public_stats()


@app.get("/api/sessions/active")
async def get_active_session(facade: Facade, session_id: str = "", course_id: str = ""):
    return {"session": await facade.get_public_session(session_id, course_id)}


@app.get("/api/sessions/{session_id}/names")
async def list_student_names(session_id: str, code: str, facade: Facade):
    return {"names": await facade.get_student_names(session_id, code)}


@app.post("/api/sessions/{session_id}/scan")
async def scan_qr(
    session_id: str,
    facade: Facade,
    class_code: str = Form(...),
    rolling_token: str = Form(...),
    device_fingerprint: str = Form(""),
):
    return await facade.scan_qr(session_id, class_code, rolling_token, device_fingerprint)


@app.post("/api/attendance/checkin")
async def check_in(
    request: Request,
    facade: Facade,
    session_id: str = Form(...),
    class_code: str = Form(...),
    student_name: str = Form(""),
    student_id: str = Form(""),
    device_id: str = Form(""),
    device_fingerprint: str = Form(""),
    rolling_token: str = Form(""),
    scan_ticket: str = Form(""),
):
    return await facade.check_in(
        session_id, class_code, student_name=student_name, student_id=student_id, device_id=device_id,
        device_fingerprint=device_fingerprint, rolling_token=rolling_token, scan_ticket=scan_ticket,
        origin=request_origin(request),
    )


def request_origin(request: Request) -> RequestOrigin:
    return RequestOrigin(
        peer_ip=request.client.host if request.client else "",
        forwarded_for=",".join(request.headers.getlist("x-forwarded-for")),
        user_agent=request.headers.get("user-agent", ""),
    )


@app.post("/api/sessions/{session_id}/challenge/{challenge_id}/respond")
async def respond_to_challenge(
    session_id: str, challenge_id: str, facade: Facade, student_token: str = Form(...), answer: str = Form(...)
):
    return await facade.respond_to_challenge(session_id, challenge_id, student_token, answer)


@app.post("/api/messages")
async def post_message(
    facade: Facade, session_id: str = Form(...), text: str = Form(...), student_token: str = Form("")
):
    # בקשה בלי אישור כניסה, למשל עם student_id בלבד, נדחית ב-401 בתוך ה-Facade
    return await facade.send_student_message(session_id, student_token, text)


@app.get("/api/polls/active")
async def get_active_poll(session_id: str, facade: Facade):
    return {"poll": await facade.get_active_poll(session_id)}


@app.post("/api/polls/vote")
async def vote(
    facade: Facade,
    session_id: str = Form(...),
    poll_id: str = Form(...),
    student_token: str = Form(...),
    answer: str = Form(...),
):
    return await facade.vote_in_poll(session_id, poll_id, student_token, answer)


@app.post("/api/sessions/{session_id}/pulse")
async def press_confusion_pulse(session_id: str, facade: Facade, student_token: str = Form(...)):
    return await facade.press_confusion_pulse(session_id, student_token)


class FeedbackBody(BaseModel):
    student_token: str
    clarity_rating: int
    pace_rating: str
    tags: list[str] = []
    comment: str = ""


@app.post("/api/sessions/{session_id}/feedback")
async def submit_feedback(session_id: str, body: FeedbackBody, facade: Facade):
    return await facade.submit_feedback(session_id, **body.model_dump())


@app.get("/api/student/repos/compare")
async def student_compare_repo(session_id: str, student_id: str, my_repo_url: str, facade: Facade):
    return await facade.compare_repo_for_student(session_id, student_id, my_repo_url)


# ==========================================
# מצב הדגמה (Sandbox)
# ==========================================
class SandboxBootstrapBody(BaseModel):
    reset: bool = False


@app.post("/api/sandbox/bootstrap")
async def bootstrap_sandbox(
    request: Request,
    facade: Facade,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    body: SandboxBootstrapBody = SandboxBootstrapBody(),
):
    """ציבורי ומוגבל בקצב. טוקן הדגמה קודם, אם נשלח, מחזיר את אותה הדגמה."""
    previous = credentials.credentials if credentials else ""
    return await facade.bootstrap_sandbox(request_origin(request), previous, body.reset)


@app.post("/api/sandbox/{session_id}/simulate-cheaters")
async def sandbox_simulate(session: SandboxSession, facade: Facade):
    return await facade.sandbox_simulate(session.id)


@app.post("/api/sandbox/{session_id}/challenge", status_code=201)
async def sandbox_challenge(session: SandboxSession, facade: Facade):
    return await facade.sandbox_challenge(session.id)


@app.post("/api/sandbox/{session_id}/polls", status_code=201)
async def sandbox_poll(body: QuickPollBody, session: SandboxSession, facade: Facade):
    return await facade.sandbox_poll(session.id, body.template)


@app.post("/api/sandbox/{session_id}/students/{persona}/checkin")
async def sandbox_check_in(persona: Literal["dana", "yoav"], session: SandboxSession, facade: Facade):
    return await facade.sandbox_check_in(session.id, persona)


# ==========================================
# WebSockets
# ==========================================
@app.websocket("/ws/lecturer/{session_id}")
async def lecturer_socket(socket: WebSocket, session_id: str):
    """הטוקן נשלח בהודעה הראשונה ולא בכתובת, כי כתובות נשמרות בלוגים של שרתים בדרך."""
    facade: SmartClassFacade = socket.app.state.facade
    await socket.accept()
    try:
        hello = await asyncio.wait_for(socket.receive_json(), WS_AUTH_TIMEOUT_S)
        lecturer = await facade.authenticate(str(hello["token"]), "WS", "/ws/lecturer/{session_id}")
        await facade.owned_session(lecturer.id, session_id, lecturer.course_scope)
    except WebSocketDisconnect:
        return
    except ResourceNotFoundError:
        return await socket.close(WS_NOT_FOUND)
    except ExternalServiceError:
        return await socket.close(WS_TRY_AGAIN)
    except (InvalidCredentialsError, PermissionDeniedError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
        return await socket.close(WS_UNAUTHORIZED)
    with facade.lecturer_events(session_id) as events:
        await _stream(socket, events, {"type": "ready"})


@app.websocket("/ws/student/{session_id}")
async def student_socket(socket: WebSocket, session_id: str):
    """
    ציבורי: נשלחים בו רק הסקר הפעיל וסגירת השיעור, ללא פרטי סטודנטים.
    סטודנט שמזדהה באישור הכניסה שלו מדווח בו גם נוכחות, ומקבל אתגרים שמיועדים רק לו.
    """
    facade: SmartClassFacade = socket.app.state.facade
    await socket.accept()
    try:
        await facade.get_active_poll(session_id)
    except ResourceNotFoundError:
        return await socket.close(WS_NOT_FOUND)
    except ExternalServiceError:
        return await socket.close(WS_TRY_AGAIN)
    async with facade.student_connection(session_id) as connection:
        # הסקר נקרא אחרי ההרשמה לאירועים, כדי שסקר שנוצר בדיוק עכשיו לא ילך לאיבוד
        poll = {"type": "poll", "poll": await facade.get_active_poll(session_id)}
        await _stream(socket, connection.events, poll, connection.receive)


async def _ignore(message: dict) -> None:
    """המרצה פועל דרך ה-API, ואין לו מה לשלוח בערוץ הזה."""


async def _stream(socket: WebSocket, events: asyncio.Queue, first_event: dict, on_message=_ignore) -> None:
    disconnected = asyncio.create_task(_receive_until_disconnect(socket, on_message))
    next_event = None
    try:
        await socket.send_json(first_event)
        while True:
            next_event = asyncio.create_task(events.get())
            await asyncio.wait({disconnected, next_event}, return_when=asyncio.FIRST_COMPLETED)
            if disconnected.done():
                return
            event = next_event.result()
            if event is None:
                return await socket.close(WS_TRY_AGAIN)
            await socket.send_json(event)
    except (WebSocketDisconnect, RuntimeError):
        pass  # הלקוח התנתק באמצע שליחה
    finally:
        disconnected.cancel()
        if next_event:
            next_event.cancel()


async def _receive_until_disconnect(socket: WebSocket, on_message) -> None:
    while (frame := await socket.receive())["type"] != "websocket.disconnect":
        text = frame.get("text") or ""
        if len(text) > WS_MAX_MESSAGE_CHARS:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if isinstance(message, dict):
            await on_message(message)
