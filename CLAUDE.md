# Smart Class: Engineering Rules

These rules are binding for every session and every branch. Some existing code predates them:
bring code into line when a branch touches it, and never add new violations.

## Git Workflow

- The default branch is `master`. Never commit directly to `master`.
- One branch per feature: `feat/...`, `fix/...`, `chore/...`, `ops/...`.
- Use atomic Conventional Commits: `feat(scope): ...`, `fix(scope): ...`, `test(scope): ...`, `chore(scope): ...`.
- Never merge to `master` locally. Push the branch so a Pull Request can be reviewed and merged on GitHub.

## Architecture & SOLID

- Strictly preserve and extend `interfaces/`, `models/`, `repositories/`, `strategies/`, `services/`, `facade.py` and `factory.py` (all under `backend/`).
- Never bypass `SmartClassFacade` or `SystemFactory` from `main.py`.
- Every Anti-Cheat signal must implement a clean Strategy interface.

## Security Invariants (Non-Negotiable)

- FastAPI is the ONLY public gateway. Never expose `/pb/*` externally in Caddy.
- All PocketBase collection API rules must be superuser-only (`null`). An empty string (`""`) means public.
- Lecturers authenticate via signed JWT backed by a dedicated `lecturers` collection (bcrypt/PBKDF2 password hashing), NEVER as PocketBase superusers.
- Every lecturer endpoint must verify the JWT AND ownership (`course.lecturer_id == current_lecturer.id`).
- NEVER insert untrusted student input into `innerHTML`. Use `textContent` or strict DOM builders.
- NEVER expose session class codes or rolling tokens in public unauthenticated endpoints.

## PocketBase 0.25.9 Rules

- Explicitly define `autodate` fields (`created`, `updated`) in every collection schema.
- Always paginate beyond 500 records in `PocketBaseRepository`.
- Never assume a single global active session. All queries must be scoped by `lecturer_id`, `course_id` or `session_id`.

## Concurrency & Realtime

- Run FastAPI as a single async uvicorn process (`--workers 1`, no `--reload` in production) so in-memory caches, asyncio locks, rolling QR state and WebSocket hubs remain consistent.
- Replace PocketBase SSE and heavy frontend polling with FastAPI native WebSockets (`/ws/...`).
- Never execute blocking I/O or sync HTTP calls inside `async def` routes. Use `asyncio.to_thread` or `httpx.AsyncClient`.
- The check-in flow must be idempotent, lock-protected against duplicates, and sustain 60+ concurrent check-ins in <30s.

## Testing

- Always run tests with the local `.venv` Python, from the repo root:
  - Windows: `.venv\Scripts\python.exe -m pytest`
  - Linux/macOS: `.venv/bin/python -m pytest`
- To create it: `python -m venv .venv`, then use its Python to run `-m pip install -r backend/requirements.txt pytest pytest-asyncio httpx`.
- Every branch must maintain 100% passing tests and add tests for all new logic.
