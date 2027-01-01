# Smart Classroom — Web-Based Teaching Tool

**Course:** Introduction to Software Engineering (OOP / OOD) — Ariel University  
**Assignment:** Ex2 — Vibe Coding & Deep Designing: Web-Based Teaching Tool  

---
> **Try it without installing anything twice:** start the server and open `/sandbox`. One screen shows the lecturer view beside two student phones. See [Landing Page, Sandbox & Readiness Suite](#landing-page-sandbox--readiness-suite).

> **New to Smart Classroom?** For a quick, visual walkthrough of the entire classroom experience—designed for any reader with zero technical background—**[open the 3-Page Product Overview Presentation](./smart_classroom_presentation.pdf)**.

## 1. Problem Statement & Motivation

Existing digital classroom tools (video conferencing platforms, static LMS portals, and manual roll-call sheets) fail to support real-time, low-friction classroom interaction. Taking attendance wastes valuable lecture time, passive students rarely ask questions aloud, and lecturers lack immediate, LLM-ready tools to verify physical attendance, run instant comprehension checks, summarize recorded lectures, or detect similarity across code submissions.

**Smart Classroom** solves this by providing a **KISS (Keep It Simple, Stupid)**, mobile-first web application that requires zero student installation or registration, paired with an AI-augmented lecturer dashboard.

---

## 2. Project Scope & Core Features

### Implemented Features
1. **Hybrid Smart Attendance & Suspicion Auditing (Primary Feature):**
   * **Zero-Friction Student Check-In:** Students scan a QR code that carries the session and its 6-character class code, and pick their name (`POST /api/attendance/checkin`). Returning students are remembered per course and confirm with one tap.
   * **AI Vision Headcount:** The lecturer uploads a classroom photo; Gemini Vision counts visible students automatically.
   * **Automated Suspicion Scoring:** Compares registered check-ins against the AI headcount and individual student engagement (polls answered, questions asked) to assign suspicion levels (`NONE`, `LOW`, `MEDIUM`, `HIGH`) both class-wide and per student.
   * **Dynamic Trust Score & 7-Second Challenge:** Every check-in starts at 100 and is rescored live from independent anti-cheat signals. See [Trust Engine](#trust-engine).
   * **Live Dashboard & Spreadsheet Export:** Real-time attendance table powered by WebSockets with manual override, a live check-in speed timer, and one-click Excel or Moodle CSV export.
2. **Real-Time & Offline Student Q&A & Suggestions:**
   * Students submit questions, comments, or suggestions from their phones both in real time during class and offline (persisted in PocketBase for asynchronous lecturer review), appearing immediately in the lecturer's console when live and automatically upgrading their verification status to `VERIFIED_ACTIVE`.
3. **One-Click Live Polls, Confusion Pulse & Exit Tickets:**
   * **Polls:** one click opens "הבנתי / איבדתי", "לוח א-ד" or "קצב השיעור" on every phone, and the bars fill live. Custom polls are also available. Voting raises the student's trust score. See [Live Engagement](#live-engagement).
   * **"איבדתי אותך ✋":** an anonymous button that drives a live confusion meter, with an alert at 25% of the class.
   * **Exit ticket:** ending the lesson opens a 10-second anonymous form (clarity, pace, tags, comment) on every phone.
   * **Pre-lecture brief & trends:** a Hebrew summary of what to repeat next time, written by Gemini or by fixed rules when Gemini is unavailable, and charts of attendance, clarity and confusion across the course.
4. **AI Class Video & Transcript Summarizer:**
   * Asynchronous background processing of class recordings (`.mp4`) or transcripts (`.txt`) using Google Gemini (`gemini-3.5-flash-lite`) to generate structured Markdown lecture summaries.
5. **GitHub Homework Repository Comparison:**
   * Upload a CSV dataset of student GitHub assignment links (`POST /api/repos/import`) and compare any target repository URL (`GET /api/repos/compare`) against the stored corpus using structural $k$-shingle code similarity (`RepoComparisonService`, `GitHubClient`, and `TokenShingleSimilarity`).

6. **Multi-Lecturer & Multi-Course:**
   * Lecturers register their own accounts (JWT). Each lecturer manages several courses, and each course has its own roster, sessions, polls and homework corpus. A lecturer can never see another lecturer's data.

### Out of Scope (Per Assignment Guidelines)
* Direct integration with external institutional systems (Moodle, Zoom, or מידע אישי). Attendance can be exported as a CSV file that Moodle imports.
* Native iOS/Android mobile app stores (delivered purely as a responsive mobile web app).

---

## 3. System Architecture & Design Patterns

The system runs as a containerized microservices stack orchestrated with **Docker Compose**:

* **Reverse Proxy (`Caddy`):** Single entry point on port `8080`. Everything goes to FastAPI, including WebSockets. PocketBase is not reachable from outside the Docker network.
* **Backend (`FastAPI` — Python 3.12):** The only public gateway: asynchronous REST API, WebSockets (`/ws/*`), background jobs (`job_store`), and automatic database schema creation, upgrade and lockdown on startup. Runs as a single worker because check-in state lives in memory.
* **Database (`PocketBase` 0.25.9):** Embedded SQLite database. Every collection is superuser-only, and FastAPI is its sole client.
* **Public Connectivity (`Cloudflare Tunnel`):** Exposes the local server over HTTPS (`trycloudflare.com`) so students can connect immediately over cellular data (4G/5G) without university Wi-Fi isolation issues.

### Security Model
* Lecturers live in a dedicated `lecturers` collection (PBKDF2-HMAC-SHA256, random salt per user) and sign in with an HS256 JWT. They are never PocketBase superusers.
* Every lecturer endpoint checks the token and the ownership of the course. Another lecturer's resource answers `404`, exactly like one that does not exist.
* Public student endpoints never return the class code, emails or device hashes.
* Student input is rendered with `textContent` only, and a Content-Security-Policy blocks inline scripts.

### Trust Engine
Each signal is a class implementing `IAntiCheatSignalStrategy`. `AntiCheatService` recomputes the score from stored facts on every change, so the order of events does not matter.

| Signal | Code | Effect |
| :--- | :--- | :--- |
| `RollingQRStrategy` | `STALE_QR` | -45 in balanced mode, rejected with `403` in strict mode, ignored in fast mode |
| `DeviceCollusionStrategy` | `SHARED_DEVICE` / `FOREIGN_KNOWN_DEVICE` / `RAPID_SUBNET_BURST` | -45 / -30 / -15 |
| `NetworkCoLocationStrategy` | `REMOTE_NETWORK_OUTLIER` | -25 once 5 students form the classroom network. Never blocks |
| `PresenceEngagementStrategy` | `GHOST_DISCONNECT`, `POLL_PARTICIPATION`, `CLASS_ENGAGEMENT` | -20, +25, +10 (each credit once per session) |
| `HeadcountAuditStrategy` | `HEADCOUNT_SUSPECT` | No score change. Selects the Top-K suspects when more students checked in than were counted |
| `LiveChallengeStrategy` | `PASSED_` / `FAILED_` / `MISSED_LIVE_CHALLENGE` | Locked at 100 / -40 / -40 |

* **Statuses:** `trusted` (70 and up), `suspicious` (40-69), `flagged` (below 40), `verified_live`, `flagged_unverified`.
* **Rolling QR:** the token changes every 4 seconds. Opening the link exchanges it for a 3-minute ticket bound to that device, so time spent choosing a name is not penalized.
* **Student pass:** check-in returns a signed token to the device that checked in. Presence reports, challenge answers, questions, votes, confusion presses and exit tickets all require it, so knowing a classmate's name or ID is not enough to act for them.
* **Privacy:** fingerprints, subnets and browsers are stored only as keyed hashes. IP addresses are never stored.
* **Limits:** a low score is a reason to check, not proof. Two identical phones can produce the same fingerprint, a guess passes the challenge 1 time in 6, and a student whose phone stays locked misses it. Ask everyone to unlock their phone first, and run a poll before the audit: without one, students who leave right after checking in look like students who simply locked their phone.

### Live Engagement
Everything below is pushed over the existing WebSockets. Students act over HTTP with their signed student pass.

| Endpoint | Who | Purpose |
| :--- | :--- | :--- |
| `POST /api/sessions/{id}/polls/quick` | Lecturer | Open a template: `understood`, `board_abcd` or `pace` |
| `POST /api/sessions/{id}/polls/{poll_id}/close` | Lecturer | Close a poll and optionally mark the right answer |
| `POST /api/polls/vote` | Student | One vote per student per poll |
| `POST /api/sessions/{id}/pulse` | Student | "I'm lost", once every 60 seconds. Each press fades after 3 minutes |
| `POST /api/sessions/{id}/feedback` | Student | Exit ticket, until 15 minutes after the lesson ends |
| `GET /api/sessions/{id}/feedback/summary` | Lecturer | Ratings, tags, comments, polls and confusion peaks |
| `POST` / `GET /api/sessions/{id}/brief` | Lecturer | Create or read the pre-lecture brief |
| `GET /api/courses/{id}/trends` | Lecturer | One point per closed lesson |
| `GET /api/stats/public` | Anyone | System-wide totals only, cached for 5 minutes |

* **Anonymity:** the lecturer sees how many students pressed, never who. Exit tickets store a keyed hash that only blocks a second ticket, and no endpoint returns it. In a very small class the numbers themselves can still give a student away.
* **Poll votes are not anonymous:** they count as proof of participation. The names stay hidden until the lecturer opens the list, because that screen is usually projected.
* **Restart:** confusion presses live in memory until the lesson ends, so a server restart in the middle of a lesson loses them. Votes and exit tickets are saved as they arrive.

### Landing Page, Sandbox & Readiness Suite

* **`/`** is the product page: what the system does, a how-to for lecturers and students, live totals from `GET /api/stats/public`, and self-hosting steps. Put a recording at `demo_assets/demo_walkthrough.mp4` and it replaces the storyboard in the video section.
* **`/sandbox`** needs no account and no second device. `POST /api/sandbox/bootstrap` creates a temporary course with 50 fictional students and returns a token that reaches that course only. The page can simulate 40 students in class plus 10 cheaters, start the 7-second challenge on the suspect's phone, run polls, close the lesson and write a brief.

| Endpoint | Who | Purpose |
| :--- | :--- | :--- |
| `POST /api/sandbox/bootstrap` | Anyone, 5 new sandboxes per minute per IP | Create, resume or reset a sandbox |
| `POST /api/sandbox/{id}/simulate-cheaters` | Sandbox token | 50 check-ins and a head count of 40 |
| `POST /api/sandbox/{id}/challenge`, `/polls`, `/students/{persona}/checkin` | Sandbox token | The page's other controls |
| `POST /api/sessions/{id}/headcount` | Lecturer | Enter a head count without a classroom photo |

* **Isolation:** a sandbox token is refused on every route that is not on an explicit allow-list, and on any course but its own. Sandboxes belong to a service account nobody can log in to, expire after an hour, are left out of the public totals and never call Gemini.
* **Behind a reverse proxy:** set `TRUSTED_PROXIES` to include your proxy. Otherwise every visitor appears to come from one address, so they share one sandbox rate limit and the network-outlier signal has nothing to compare.

**Readiness and red-team suite.** `scripts/classroom_readiness_suite.py` drives a running server over real HTTP and WebSockets: 80 simultaneous check-ins, double-taps and dropped connections, rolling-QR timing, 40 students against 10 scripted cheaters, and one full lesson. It needs only the packages in `backend/requirements.txt`, takes about 80 seconds, and exits non-zero when an SLA fails.

```bash
.venv/Scripts/python.exe scripts/classroom_readiness_suite.py --url http://localhost:8080 --report docs/READINESS_REPORT.md
```

* It deletes every course it creates. Without `--email` and `--password` it registers a throwaway lecturer account, which stays on the server.
* Latency limits follow the host: 500 ms (p95) for `localhost`, 1500 ms otherwise.
* The latest run is in [`docs/READINESS_REPORT.md`](docs/READINESS_REPORT.md), which also states what that run did not cover.

### High-Concurrency Check-In
1. The session's roster and attendance are held in memory (`LiveSession`), and an `asyncio.Lock` per session makes "already checked in?" and "check in" one atomic step.
2. The student gets an answer immediately. The database write goes to a `WriteQueue` with a single writer, which retries with backoff while PocketBase is unavailable.
3. Attendance IDs are derived from (session, student), so the database itself also rejects duplicates and retries are safe.
4. Closing a session and shutting the server down both flush the queue first. A hard crash (power loss, `kill -9`) can still lose writes that were queued at that moment.

### Applied OOP & SOLID Design Patterns
* **Facade Pattern (`backend/facade.py`):** `SmartClassFacade` exposes a clean, unified interface to the HTTP layer, hiding the complexity of repositories, AI services, and strategy orchestration.
* **Factory Pattern (`backend/factory.py`):** `SystemFactory` centralizes object creation and dependency wiring across the application via `bootstrap()`.
* **Strategy Pattern (`backend/strategies/` & `backend/interfaces/strategies.py`):** Encapsulates interchangeable algorithms behind abstract interfaces (`IHeadcountStrategy`, `ISuspicionStrategy`, `IExportStrategy`, `ISimilarityStrategy`, `IAntiCheatSignalStrategy`, `IBriefStrategy`).
* **Repository Pattern (`backend/repositories/`):** Decouples business logic from PocketBase persistence details via `IDataRepository` (`backend/interfaces/repository.py`).

---

## 4. Project Structure & Backend Python Modules

```text
oop-project/
├── backend/
│   ├── interfaces/                    # Abstract contracts (SOLID DIP)
│   │   ├── repository.py              # IDataRepository
│   │   ├── security.py                # IPasswordHasher, ITokenSigner, IStudentPassSigner
│   │   └── strategies.py              # IHeadcountStrategy, ISuspicionStrategy, IExportStrategy, ISimilarityStrategy, IAntiCheatSignalStrategy, IBriefStrategy
│   ├── models/
│   │   ├── anti_cheat.py              # TrustSignal, CheckInFacts, SessionSnapshot, challenge symbols
│   │   ├── engagement.py              # Poll templates, confusion log, feedback rules
│   │   ├── domain.py                  # Lecturer, Course, Enrollment, ClassSession, AttendanceRecord, SuspicionReport
│   │   └── exceptions.py              # DomainError hierarchy
│   ├── repositories/
│   │   ├── pocketbase_repo.py         # PocketBaseRepository (pagination, token renewal)
│   │   ├── pocketbase_schema.py       # Collection schemas, upgrade and lockdown
│   │   └── query.py                   # Injection-safe filters and record IDs
│   ├── services/
│   │   ├── auth_service.py            # Lecturer registration and login
│   │   ├── course_service.py          # Courses and CSV rosters
│   │   ├── attendance_service.py      # Sessions, check-in, Q&A, polls, audit, export
│   │   ├── anti_cheat_service.py      # Trust score, evidence and audit mode
│   │   ├── challenge_service.py       # 7-second visual challenge
│   │   ├── confusion_pulse_service.py # Anonymous confusion meter
│   │   ├── feedback_service.py        # Exit tickets and pre-lecture brief
│   │   ├── analytics_service.py       # Course trends and public statistics
│   │   ├── student_presence.py        # Student WebSocket: identity and page visibility
│   │   ├── session_pulse.py           # Rotating QR token and time-based signals
│   │   ├── live_session.py            # In-memory state of one session
│   │   ├── write_queue.py             # Background writes with retry and flush
│   │   ├── realtime_hub.py            # WebSocket event fan-out
│   │   ├── insights_service.py        # Lecture summaries and homework reviews
│   │   ├── ai_service.py              # Gemini client
│   │   ├── repo_comparison_service.py # Homework similarity per course
│   │   ├── github_client.py           # GitHub API wrapper
│   │   ├── demo_seeder.py             # Demo lecturer and course
│   │   ├── csv_utils.py               # CSV decoding and column detection
│   │   └── job_store.py               # Background jobs, private to their owner
│   ├── strategies/                    # Vision, suspicion, brief, export (Excel, Moodle CSV), similarity, security
│   │   └── anti_cheat/                # One file per trust signal
│   ├── tests/                         # pytest suite, runs without PocketBase or network access
│   ├── facade.py                      # SmartClassFacade (single entry point for the HTTP layer)
│   ├── factory.py                     # SystemFactory (composition root)
│   ├── settings.py                    # Environment configuration
│   ├── main.py                        # FastAPI routes, authorization dependencies, WebSockets
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/
│   ├── landing.html                   # Product page (/)
│   ├── sandbox.html                   # Split-screen demo (/sandbox)
│   ├── lecturer.html                  # Login, registration and live dashboard
│   ├── student.html                   # Student mobile page (/student)
│   └── static/                        # common.js, charts.js, landing.js, sandbox(-*).js, lecturer(-*).js, student(-*).js, *.css
├── demo_assets/
│   └── students.csv                   # 60 fictional students for the demo course
├── docs/                              # Software engineering deliverables
├── scripts/
│   └── classroom_readiness_suite.py   # Load, chaos and red-team checks against a running server
├── .env.example                       # Environment variables template
├── Caddyfile                          # Reverse proxy rules
├── docker-compose.yml                 # Multi-container orchestration
├── load_test.py                       # 75 simultaneous check-ins against a running server
├── featur2test.py                     # 60 simultaneous student questions against a running server
└── README.md
```

### Automated Test Suite (`backend/tests/`)
The suite runs over an in-memory repository (`fakes.py`) that can simulate slow writes and outages:
* **`test_api.py`:** Tenant isolation on every lecturer route, authentication, data leaks, exports, WebSockets and frontend safety checks.
* **`test_checkin_engine.py`:** 75 concurrent check-ins with 15 duplicates, restart during a session, outage recovery and flush on close.
* **`test_anti_cheat.py`:** Every trust signal, the challenge, and a simulated class of 40 students and 10 cheaters. Add `-rP` to print its recall and false positive rate.
* **`test_polls_pulse_feedback.py`:** One-click polls, confusion decay and cooldown, exit tickets, briefs with and without Gemini, trends and public statistics.
* **`test_frontend.py`:** No `innerHTML`, no inline scripts, every element used by the scripts exists in its page.
* **`test_landing_and_sandbox.py`:** Landing and sandbox pages under the CSP, sandbox isolation and rate limit, the 40+10 simulation, and the readiness suite against a real server.
* **`test_write_queue.py`:** Ordering, retry, rejection and flush timeout of the write queue.
* **`test_persistence.py`:** Pagination beyond 500 records, token renewal, filter injection, and schema creation and upgrade.
* **`test_auth.py`**, **`test_services.py`**, **`test_strategies.py`**, **`test_facade_and_repos.py`:** Passwords and tokens, business rules, algorithms, homework comparison.

---

## 5. Engineering Documentation (`docs/`)

All required software engineering artifacts are maintained under the `docs/` directory:

1. **Technical Tools Report:** `docs/Tools_Report.md`
2. **Statement of Work (SoW):** `docs/SoW.md`
3. **Software Requirements Specification (SRS):** `docs/SRS.md`
4. **Main Use Cases (Client Stories):** `docs/Use_Cases.md`
5. **Software Components:** `docs/Components.md`
6. **Low-Level Class & Sequence Diagrams:** `docs/Diagrams.md`
7. **Testing Strategy:** `docs/Testing_Strategy.md`

---

## 6. Setup & Running the Application

> **Note:** To use the AI features (Vision headcount, video summary), you must provide a valid `GEMINI_API_KEY` in the `.env` file (obtainable from Google AI Studio).

### Prerequisites
* **Docker Desktop** (with Docker Compose v2)
* **Google Gemini API Key** (for Vision headcount, lecture summary)
* **GitHub Personal Access Token** (optional, increases GitHub API limit from 60 to 5,000 req/hr)

### 1. Environment Configuration
Copy `.env.example` to `.env` in the root directory (`cp .env.example .env`) and fill in your actual API keys (`.env` is excluded from Git via `.gitignore`):
```env
PB_ADMIN_EMAIL=admin@example.com
PB_ADMIN_PASSWORD=1234567890
POCKETBASE_URL=http://pocketbase:8090
PYTHONUNBUFFERED=1

# python -c "import secrets; print(secrets.token_hex(32))"
JWT_SECRET=
# Set to false on any deployment that real students use
SEED_DEMO=true

GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_VISION_MODEL=gemini-3.5-flash-lite
GEMINI_SUMMARY_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODEL=gemini-3.5-flash

GITHUB_TOKEN=your_github_token_here
```

### 2. Start the System
```bash
docker compose up -d --build
```

### 3. Access Endpoints
* **Product Page:** `http://localhost:8080/`
* **Sandbox Demo:** `http://localhost:8080/sandbox`
* **Lecturer Login & Dashboard:** `http://localhost:8080/lecturer`
* **Student Mobile View (Local):** `http://localhost:8080/student` is opened through the QR code on the lecturer dashboard, which carries the session and class code

### 4. Running Automated Tests & Demo Load Scripts
* **Unit & Service Test Suite (`pytest`):**
  ```bash
  .venv/Scripts/python.exe -m pytest     # Windows
  .venv/bin/python -m pytest             # Linux / macOS
  ```
* **Load Tests (need a running server with the demo lecturer):**
  ```bash
  python load_test.py      # 75 simultaneous check-ins, 15 of them duplicates
  python featur2test.py    # 60 simultaneous student questions
  ```

---

## 7. Demo & Usage Guide

Follow these steps to run a complete end-to-end demonstration of the Smart Classroom system.

### Step 1: Lecturer Setup & Session Initiation
1. Open `http://localhost:8080/lecturer` and log in with the demo account (`demo@classpulse.edu` / `demo1234`), or register a new one.
2. On the dashboard, click **"פתח רישום נוכחות"** (Open Attendance).
   - *Note: The demo account comes with a course of 60 fictional students. For other courses, upload a CSV roster.*
3. A dynamic QR code, a 6-character class code, and a live counter with the check-in speed will appear on the screen (for projector display).

### Step 2: Student Mobile Check-In (Feature 1)
1. Scan the QR code with a smartphone (or open the link directly).
2. Select a name from the list (the code is filled in by the QR link) and click **"אשר נוכחות"** (Confirm).
3. The lecturer's live counter and table will update instantly via WebSockets.

### Step 3: Live Q&A, Polls & Confusion Meter (Features 2 & 3)
1. **Student side:** Type a question in the text box and click **"שלח שאלה"**. The message will instantly appear in the lecturer's black console.
2. **Lecturer side:** In the bar that stays at the top of the screen, click **"הבנתי / איבדתי"**. **"סקר מותאם"** opens a form for your own question.
3. **Student side:** The poll appears automatically on the phone. Click an option to vote.
4. **Lecturer side:** The result bars fill live. After a board question, click **"זו הנכונה"** next to the right answer to see how many got it.
5. **Student side:** Click **"איבדתי אותך ✋"**. The confusion meter on the dashboard rises, and turns red at 25% of the class.

### Step 4: AI Lecture Summary (Feature 4)
1. Under "סיכום שיעור (AI)", upload a short `.mp4` video or `.txt` transcript.
2. Click **"צור סיכום"**. The system processes it asynchronously and automatically downloads a structured Markdown summary file.

### Step 5: AI Vision Headcount & Suspicion Audit (Feature 1)
1. Toward the end of the lecture (after students have participated in polls and Q&A), go to **"בקרת כמות היברידית"** on the lecturer dashboard and upload a classroom photo.
2. Click **"ספור ראשים וחשב דרגת חשד"**.
3. The background worker processes the image via Gemini Vision. If the registered student count exceeds the AI headcount, `SmartRatioSuspicionStrategy` computes the class-level suspicion score, headcount delta, and per-student suspicion breakdown (factoring in each student's live poll/Q&A participation).

4. If more students checked in than were counted, the **"לוח אמינות וזיהוי רמאויות"** panel shows the gap and the ranked suspects. Ask the class to unlock their phones and click **"הפעל אתגר אימות"**. Only the suspects get the challenge.

### Step 6: End the Lesson, Feedback & Excel Export (Features 1 & 3)
1. At the bottom of the attendance card, enter the final physical headcount and click **"סיים שיעור ושלח משוב"** (`POST /api/sessions/{session_id}/close`). This ends check-in, closes the open poll and opens the exit ticket on every phone, so click it at the end of the lesson.
2. Under **"משוב ומגמות"**, watch the answers arrive and click **"צור תדריך הכנה לשיעור הבא (AI)"**.
3. Click **"ייצוא CSV ל-Moodle"** (`GET /api/sessions/{session_id}/export?format=csv`) for a file that Moodle imports, or **"ייצוא Excel"** to generate and download a formatted Excel (`XLSX`) spreadsheet containing the full attendance roster, statuses, verification levels, and the uploaded classroom photo.

### Step 7: GitHub Homework Comparison (Feature 5)
1. At the bottom of the dashboard, upload a `.csv` of student GitHub links using **"העלה קובץ קישורים"**.
2. Paste a target repository URL and click **"השווה למטלות אחרות"** to run structural code similarity analysis.

---

## 8. Results & Conclusions

* **Concurrency:** `load_test.py` sends 75 simultaneous check-ins (15 duplicates) through the real HTTP stack and reports the total time, the response times and how many records the server saved.
* **AI Performance & Latency:** Offloading Gemini Vision headcounts and video summarization to an asynchronous background job store (`job_store.py`) eliminated HTTP timeouts and delivered headcount audits in ~1–3 seconds.
* **Architecture Takeaway:** Combining a strict OOP backend (`SmartClassFacade`, `SystemFactory`, Strategy & Repository patterns) with lightweight KISS frontend templates enabled rapid iteration ("vibe coding" + structured engineering) while keeping every core component isolated and unit-testable.