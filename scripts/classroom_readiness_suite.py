"""
בדיקת מוכנות לכיתה וצוות אדום, מול שרת ClassPulse אמיתי דרך HTTP ו-WebSocket.

    python scripts/classroom_readiness_suite.py --url http://localhost:8000 --report docs/READINESS_REPORT.md

כל קורס שהבדיקה יוצרת נמחק בסיומה. בלי --email ו---password נרשם חשבון מרצה חד-פעמי,
והוא נשאר בשרת כי אין מחיקת חשבונות. קוד היציאה: 0 הכל עבר, 1 יעד לא עמד, 2 אין גישה לשרת.
"""
import argparse
import asyncio
import csv
import io
import json
import math
import secrets
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
P95_LIMIT_MS = {"local": 500, "cloud": 1500}
HERD_LIMIT_S = 15
STALE_AFTER_S = 12.5      # מעבר לחלון החסד: 3 תקופות של 4 שניות
GHOST_WAIT_S = 31         # השרת מסמן נעדר רק אחרי 30 שניות רצופות
CHALLENGE_S = 7
TRUSTED = {"trusted", "verified_live"}
CLASSROOM_NET, VPN_NETS, REMOTE_NET = "198.51.100", ("192.0.2", "203.0.113", "100.64.7"), "100.99.3"
USER_AGENTS = [f"Mozilla/5.0 (Linux; Android {v}) ClassPulseReadiness" for v in range(10, 16)]


class SuiteError(Exception):
    """בקשה או אירוע שלא התנהגו כמצופה."""


# ==========================================
# חישובים
# ==========================================
def percentile(values: list[float], q: float) -> float:
    """nearest-rank: הערך הקטן ביותר ש-q אחוז מהמדידות אינן עולות עליו."""
    if not values:
        return math.nan
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def classify_metrics(flagged: set, cheaters: set, legit: set) -> dict:
    caught, alarms = len(flagged & cheaters), len(flagged & legit)
    return {
        "recall": caught / len(cheaters) if cheaters else 0.0,
        "precision": caught / (caught + alarms) if caught + alarms else 0.0,
        "fpr": alarms / len(legit) if legit else 0.0,
        "caught": caught,
        "false_alarms": alarms,
    }


def profile_for(url: str) -> str:
    return "local" if urlsplit(url).hostname in LOCAL_HOSTS else "cloud"


@dataclass
class Check:
    sla: str
    measured: str
    passed: bool


@dataclass
class SuiteResult:
    title: str
    checks: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    error: str = ""
    duration_s: float = 0.0

    def check(self, sla: str, measured, passed: bool) -> None:
        self.checks.append(Check(sla, str(measured), bool(passed)))

    @property
    def passed(self) -> bool:
        return not self.error and bool(self.checks) and all(c.passed for c in self.checks)


@dataclass
class Options:
    profile: str = "local"
    herd: int = 80
    email: str = ""
    password: str = ""


# ==========================================
# לקוח
# ==========================================
class Target:
    """שרת אחד וחשבון מרצה אחד."""

    def __init__(self, url: str, http: httpx.AsyncClient, options: Options):
        self.url = url.rstrip("/")
        self.http = http
        self.options = options
        self.token = ""
        self.email = self.password = ""
        self.server_errors = 0
        self.requests = 0

    async def call(self, method: str, path: str, *, auth: bool = False, expect=(200, 201, 204), **kwargs):
        headers = kwargs.pop("headers", {})
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        self.requests += 1
        res = await self.http.request(method, self.url + path, headers=headers, **kwargs)
        if res.status_code >= 500:
            self.server_errors += 1
        if res.status_code not in expect:
            raise SuiteError(f"{method} {path.split('?')[0]} -> {res.status_code}: {res.text[:200]}")
        return res

    async def sign_in(self) -> None:
        self.email = self.options.email or f"readiness-{secrets.token_hex(6)}@example.invalid"
        self.password = self.options.password or secrets.token_urlsafe(18)
        credentials = {"email": self.email, "password": self.password}
        if self.options.email:
            res = await self.call("POST", "/api/auth/login", json=credentials, expect=(200, 401))
            if res.status_code == 200:
                self.token = res.json()["token"]
                return
        res = await self.call("POST", "/api/auth/register", json={**credentials, "name": "Readiness Suite"})
        self.token = res.json()["token"]

    def ws_url(self, path: str) -> str:
        return "ws" + self.url.removeprefix("http") + path  # https הופך ל-wss


class Listener:
    """חיבור WebSocket שאוסף את כל האירועים, כמו הדפדפן של המרצה או של הסטודנט."""

    def __init__(self, url: str, hello: dict):
        self._url, self._hello = url, hello
        self.events: list[dict] = []
        self.token, self.token_at = "", 0.0
        self._arrived = asyncio.Event()
        self._socket = self._reader = None

    async def open(self):
        self._socket = await connect(self._url, open_timeout=30, max_size=4 * 1024 * 1024)
        await self._socket.send(json.dumps(self._hello))
        self._reader = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        try:
            async for raw in self._socket:
                event = json.loads(raw)
                if event.get("type") == "qr_token":
                    self.token, self.token_at = event["token"], time.monotonic()
                self.events.append(event)
                self._arrived.set()
        except Exception:  # נתק הוא חלק מהבדיקה, ומי שממתין לאירוע ייכשל בזמן קצוב
            pass

    async def wait(self, kind: str, timeout: float = 15, after: int = 0, where=lambda event: True) -> dict:
        async def scan():
            index = after
            while True:
                while index < len(self.events):
                    event = self.events[index]
                    index += 1
                    if event.get("type") == kind and where(event):
                        return event
                self._arrived.clear()
                await self._arrived.wait()

        try:
            return await asyncio.wait_for(scan(), timeout)
        except asyncio.TimeoutError:
            raise SuiteError(f"no '{kind}' event within {timeout}s") from None

    async def fresh_token(self) -> tuple[str, float]:
        """הטוקן הבא שמתפרסם, כלומר קרוב לתחילת התקופה שלו."""
        await self.wait("qr_token", after=len(self.events))
        return self.token, self.token_at

    async def close(self, abort: bool = False) -> None:
        """abort: נתק פתאומי כמו Wi-Fi שנפל, בלי הודעת סגירה."""
        if self._socket is None:
            return
        if abort:
            self._socket.transport.abort()
        else:
            await self._socket.close()
        if self._reader:
            await asyncio.gather(self._reader, return_exceptions=True)
        self._socket = None


class Classroom:
    """קורס זמני עם רשימה ושיעור פתוח. נמחק ביציאה, גם אם הבדיקה נכשלה."""

    def __init__(self, target: Target, names: list[str], mode: str = "balanced"):
        self.target, self.names, self.mode = target, names, mode
        self.sockets: list[Listener] = []
        self.course_id = self.session_id = self.class_code = ""
        self.feed: Listener | None = None

    async def __aenter__(self):
        try:
            await self._open()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def _open(self) -> None:
        call = self.target.call
        course = (await call("POST", "/api/courses", auth=True, json={
            "name": f"Readiness {secrets.token_hex(3)}", "code": "READINESS", "anti_cheat_mode": self.mode,
        })).json()
        self.course_id = course["id"]
        res = await call("POST", f"/api/courses/{self.course_id}/roster", auth=True,
                         files={"file": ("roster.csv", roster_csv(self.names), "text/csv")})
        self.imported = res.json()
        session = (await call("POST", f"/api/courses/{self.course_id}/sessions", auth=True,
                              data={"title": "Readiness"})).json()
        self.session_id, self.class_code = session["id"], session["class_code"]
        self.feed = await Listener(self.target.ws_url(f"/ws/lecturer/{self.session_id}"),
                                   {"token": self.target.token}).open()
        self.sockets.append(self.feed)
        await self.feed.wait("qr_token")

    async def __aexit__(self, exc_type=None, *_) -> None:
        await asyncio.gather(*(s.close() for s in self.sockets), return_exceptions=True)
        if not self.course_id:
            return
        try:
            await self.delete()
        except Exception:
            if exc_type is None:  # כשל בניקוי לא יסתיר את השגיאה שגרמה לו
                raise

    async def delete(self) -> None:
        # השרת לא מוחק קורס ששיעור בו פתוח
        if self.session_id:
            await self.target.call("POST", f"{self.path}/close", auth=True, expect=(200, 404))
        await self.target.call("DELETE", f"/api/courses/{self.course_id}", auth=True, expect=(204, 404))

    @property
    def path(self) -> str:
        return f"/api/sessions/{self.session_id}"

    async def check_in(self, name: str, device: str, token: str | None = None, ip: str = "", agent: int = 0,
                       expect=(200,)) -> httpx.Response:
        headers = {"User-Agent": USER_AGENTS[agent % len(USER_AGENTS)]}
        if ip:
            headers["X-Forwarded-For"] = ip
        return await self.target.call("POST", "/api/attendance/checkin", headers=headers, expect=expect, data={
            "session_id": self.session_id, "class_code": self.class_code, "student_name": name,
            "device_fingerprint": f"readiness-{self.session_id}-{device}",
            "rolling_token": self.feed.token if token is None else token,
        })

    async def connect_student(self, student_token: str) -> Listener:
        socket = Listener(self.target.ws_url(f"/ws/student/{self.session_id}"),
                          {"type": "hello", "student_token": student_token, "state": "visible"})
        self.sockets.append(socket)
        await socket.open()
        await socket.wait("poll")  # האירוע הראשון: החיבור רשום ומקבל עדכונים
        return socket

    async def join(self, name: str, **kwargs) -> tuple[str, Listener]:
        token = (await self.check_in(name, kwargs.pop("device", name), **kwargs)).json()["student_token"]
        return token, await self.connect_student(token)

    async def view(self) -> dict:
        return (await self.target.call("GET", f"{self.path}/attendance", auth=True)).json()

    async def vote(self, token: str, poll: dict, answer: str) -> None:
        await self.target.call("POST", "/api/polls/vote", data={
            "session_id": self.session_id, "poll_id": poll["id"], "student_token": token, "answer": answer,
        })

    async def quick_poll(self, template: str = "understood") -> dict:
        return (await self.target.call("POST", f"{self.path}/polls/quick", auth=True,
                                       json={"template": template})).json()


def roster_csv(names: list[str]) -> bytes:
    rows = "".join(f"{name},r{i}@example.invalid,1\n" for i, name in enumerate(names))
    return f'שם מלא,"דוא""ל",קבוצות\n{rows}'.encode("utf-8-sig")


def present(view: dict) -> list[dict]:
    return [row for row in view["students"] if row["status"] == "PRESENT"]


def csv_rows(content: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))


# ==========================================
# 1. עומס
# ==========================================
async def suite_thundering_herd(target: Target, result: SuiteResult) -> None:
    size, limit = target.options.herd, P95_LIMIT_MS[target.options.profile]
    names = [f"Load Student {i:03}" for i in range(size)]
    errors_before = target.server_errors
    async with Classroom(target, names) as room:
        latencies, failures = [], []

        async def student(i: int) -> None:
            started = time.perf_counter()
            res = await room.check_in(names[i], f"load-{i}", agent=i)
            latencies.append((time.perf_counter() - started) * 1000)
            await room.connect_student(res.json()["student_token"])

        started = time.perf_counter()
        for outcome in await asyncio.gather(*(student(i) for i in range(size)), return_exceptions=True):
            if isinstance(outcome, BaseException):
                failures.append(f"{type(outcome).__name__}: {outcome}")
        elapsed = time.perf_counter() - started

        closed = (await target.call("POST", f"{room.path}/close", auth=True)).json()
        rows = present(await room.view())
        exported = csv_rows((await target.call("GET", f"{room.path}/export?format=csv", auth=True)).content)

    errors = target.server_errors - errors_before
    unique = len({row["student_id"] for row in rows})
    exported_present = sum(1 for row in exported if row["Status"] == "P")
    result.check("0% 5xx errors", f"{errors} server errors", errors == 0)
    result.check(f"p95 check-in < {limit} ms", f"{percentile(latencies, 95):.0f} ms",
                 percentile(latencies, 95) < limit)
    result.check(f"{size} check-ins + WebSockets in < {HERD_LIMIT_S} s",
                 f"{size - len(failures)}/{size} in {elapsed:.2f} s", not failures and elapsed < HERD_LIMIT_S)
    result.check(f"exactly {size} unique records after close",
                 f"{len(rows)} rows, {unique} unique, {exported_present} in CSV, "
                 f"{closed['unsaved_records']} unsaved",
                 len(rows) == unique == exported_present == size and closed["unsaved_records"] == 0)
    result.notes.append(
        f"Check-in latency: p50 {percentile(latencies, 50):.0f} ms, p95 {percentile(latencies, 95):.0f} ms, "
        f"p99 {percentile(latencies, 99):.0f} ms, max {max(latencies, default=math.nan):.0f} ms."
    )
    result.notes.extend(failures[:3])


# ==========================================
# 2. Wi-Fi לא יציב
# ==========================================
async def suite_wifi_chaos(target: Target, result: SuiteResult) -> None:
    names = [f"Chaos Student {i}" for i in range(10)]
    async with Classroom(target, names) as room:
        taps = await asyncio.gather(*(
            room.check_in(name, f"chaos-{i}", agent=i) for i, name in enumerate(names) for _ in range(5)
        ), return_exceptions=True)
        ok = [t for t in taps if not isinstance(t, BaseException)]
        statuses = [t.json()["status"] for t in ok]
        tokens = [next(t.json()["student_token"] for t in ok if t.json()["record"]["student_name"] == name)
                  for name in names]
        rows = present(await room.view())
        duplicates = len(rows) - len({row["student_id"] for row in rows})
        result.check("50 double-taps (10 x 5) all answered", f"{len(ok)}/50, {statuses.count('registered')} new",
                     len(ok) == 50 and statuses.count("registered") == 10)
        result.check("0 duplicate attendance rows", f"{len(rows)} rows, {duplicates} duplicates",
                     len(rows) == 10 and duplicates == 0)

        sockets = await asyncio.gather(*(room.connect_student(token) for token in tokens))
        dropped = [0, 1]  # 20%
        await asyncio.gather(*(sockets[i].close(abort=True) for i in dropped))
        seen = [len(s.events) for s in sockets]
        poll = await room.quick_poll()  # קורה בזמן שהם מנותקים
        for i in dropped:
            sockets[i] = await room.connect_student(tokens[i])
        resynced = sum(1 for i in dropped
                       if any(e["type"] == "poll" and (e.get("poll") or {}).get("id") == poll["id"]
                              for e in sockets[i].events))
        live = await asyncio.gather(*(
            s.wait("poll_opened", after=seen[i]) for i, s in enumerate(sockets) if i not in dropped
        ), return_exceptions=True)
        delivered = sum(1 for e in live if not isinstance(e, BaseException))
        result.check("100% dropped sockets reconnect and resync", f"{resynced}/{len(dropped)} got the missed poll",
                     resynced == len(dropped))
        result.check("connected sockets miss nothing", f"{delivered}/8 got poll_opened", delivered == 8)
        await asyncio.gather(*(room.vote(token, poll, poll["options"][0]) for token in tokens))
        total = (await room.view())["poll"]["total"]
        result.check("every student can act after the reconnect", f"{total}/10 votes", total == 10)


# ==========================================
# 3. גבולות הזמן של קוד ה-QR
# ==========================================
async def _qr_boundaries(target: Target, mode: str, result: SuiteResult) -> None:
    names = [f"QR {mode} {label}" for label in ("current", "grace", "expired")]
    async with Classroom(target, names, mode) as room:
        token, issued = await room.feed.fresh_token()
        await room.check_in(names[0], f"{mode}-0", token=token, agent=0)
        await asyncio.sleep(max(0, issued + 5 - time.monotonic()))
        await room.check_in(names[1], f"{mode}-1", token=token, agent=1)
        await asyncio.sleep(max(0, issued + STALE_AFTER_S - time.monotonic()))
        expired = await room.check_in(names[2], f"{mode}-2", token=token, agent=2, expect=(200, 403))
        scores = {row["student_name"]: row["trust_score"] for row in present(await room.view())}
        audit = (await target.call("GET", f"{room.path}/audit", auth=True)).json()
        stale = {card["student_name"] for card in audit["suspects"]
                 if any(e["code"] == "STALE_QR" for e in card["evidence"])}

    result.check(f"{mode}: current token accepted in full", f"trust {scores.get(names[0])}",
                 scores.get(names[0]) == 100)
    result.check(f"{mode}: grace-window token (~5 s) accepted in full", f"trust {scores.get(names[1])}",
                 scores.get(names[1]) == 100)
    if mode == "strict":
        result.check("strict: expired token (>12 s) rejected", f"HTTP {expired.status_code}",
                     expired.status_code == 403 and names[2] not in scores)
    else:
        result.check("balanced: expired token (>12 s) accepted but penalized",
                     f"HTTP {expired.status_code}, trust {scores.get(names[2])}, STALE_QR {names[2] in stale}",
                     expired.status_code == 200 and names[2] in stale and scores.get(names[2], 100) < 70)


async def suite_rolling_qr(target: Target, result: SuiteResult) -> None:
    await asyncio.gather(_qr_boundaries(target, "balanced", result), _qr_boundaries(target, "strict", result))


# ==========================================
# 4. צוות אדום: 40 אמיתיים ו-10 רמאים
# ==========================================
def red_team_cast() -> list[tuple[str, str]]:
    kinds = ["legit"] * 37 + ["legit_vpn"] * 3 + ["colluder"] * 3 + ["remote"] * 4 + ["ghost"] * 3
    return [(f"{kind} {i:02}", kind) for i, kind in enumerate(kinds)]


async def suite_red_team(target: Target, result: SuiteResult) -> None:
    cast = red_team_cast()
    async with Classroom(target, [name for name, _ in cast]) as room:
        stale_token, stale_issued = await room.feed.fresh_token()
        tokens: dict[str, str] = {}
        sockets: dict[str, Listener] = {}

        async def arrive(index: int, name: str, kind: str) -> None:
            vpn = VPN_NETS[index % 3] if kind == "legit_vpn" else ""
            ip = f"{vpn}.9" if vpn else f"{REMOTE_NET}.9" if kind == "remote" else f"{CLASSROOM_NET}.{index + 10}"
            tokens[name], sockets[name] = await room.join(
                name, device="one-phone" if kind == "colluder" else f"phone-{index}", ip=ip, agent=index,
                token=stale_token if kind == "remote" else None,
            )

        await asyncio.gather(*(arrive(i, n, k) for i, (n, k) in enumerate(cast) if k != "remote"))
        await asyncio.gather(*(sockets[n].close() for n, k in cast if k == "ghost"))
        ghosts_left = time.monotonic()
        await asyncio.sleep(max(0, stale_issued + STALE_AFTER_S - time.monotonic()))
        await asyncio.gather(*(arrive(i, n, k) for i, (n, k) in enumerate(cast) if k == "remote"))

        await target.call("POST", f"{room.path}/headcount", auth=True, data={"count": 40})
        poll = await room.quick_poll()
        await asyncio.gather(*(room.vote(tokens[n], poll, poll["options"][0]) for n, k in cast if k == "legit_vpn"))
        await asyncio.sleep(max(0, ghosts_left + GHOST_WAIT_S - time.monotonic()))

        ids = {row["student_name"]: row["student_id"] for row in present(await room.view())}
        cheaters = {ids[n] for n, k in cast if k in ("colluder", "remote", "ghost")}
        legit = set(ids.values()) - cheaters

        def flagged(view: dict) -> set:
            return {row["student_id"] for row in present(view) if row["trust_status"] not in TRUSTED}

        before = classify_metrics(flagged(await room.view()), cheaters, legit)
        audit = (await target.call("GET", f"{room.path}/audit", auth=True)).json()
        network_seen = any(e["code"] == "REMOTE_NETWORK_OUTLIER" for c in audit["suspects"] for e in c["evidence"])

        marks = {name: len(socket.events) for name, socket in sockets.items()}
        challenge = (await target.call("POST", f"{room.path}/challenge", auth=True, json={
            "target_mode": "suspects_only", "duration_seconds": CHALLENGE_S,
        })).json()
        challenge_id, right = challenge["challenge_id"], challenge["target"]["id"]

        async def answer(name: str, kind: str) -> bool:
            try:
                prompt = await sockets[name].wait("challenge_prompt", timeout=4, after=marks[name])
            except SuiteError:
                return False  # לא נבחר לאתגר
            if kind in ("colluder", "ghost"):
                return True  # אין מי שיענה
            # מי שלא רואה את המקרן מנחש. כאן הניחוש תמיד שגוי, ובמציאות הוא צודק ב-1 מ-6
            choice = right if kind.startswith("legit") else next(o["id"] for o in prompt["options"] if o["id"] != right)
            await target.call("POST", f"{room.path}/challenge/{challenge_id}/respond",
                              data={"student_token": tokens[name], "answer": choice})
            return True

        challenged = await asyncio.gather(*(answer(n, k) for n, k in cast if k != "ghost"))
        await room.feed.wait("challenge_resolved", timeout=CHALLENGE_S + 15,
                             where=lambda e: e["challenge_id"] == challenge_id)
        after = classify_metrics(flagged(await room.view()), cheaters, legit)

    result.check("cheater recall >= 90%", f"{after['recall']:.0%} ({after['caught']}/10)", after["recall"] >= 0.9)
    result.check("legitimate false positive rate == 0%", f"{after['fpr']:.0%} ({after['false_alarms']}/40)",
                 after["false_alarms"] == 0 and len(legit) == 40)
    result.check("precision >= 90%", f"{after['precision']:.0%}", after["precision"] >= 0.9)
    result.notes.append(
        f"Before the challenge: recall {before['recall']:.0%}, FPR {before['fpr']:.0%}, "
        f"precision {before['precision']:.0%}. Challenge prompts received: {sum(challenged)} "
        "(ghosts are disconnected and receive none)."
    )
    result.notes.append(
        "Network-outlier signal: observed (the server honoured the simulated X-Forwarded-For addresses)."
        if network_seen else
        "Network-outlier signal: NOT exercised. The server's proxy chain ignored the simulated "
        "X-Forwarded-For addresses, as it should for untrusted clients, so this run proves nothing about it."
    )
    result.notes.append("Cheaters here follow a fixed script; remote cheaters always guess the challenge wrong "
                        "(a real guess succeeds 1 time in 6).")


# ==========================================
# 5. שיעור שלם
# ==========================================
async def suite_full_lesson(target: Target, result: SuiteResult) -> None:
    call = target.call
    login = await call("POST", "/api/auth/login", json={"email": target.email, "password": target.password})
    target.token = login.json()["token"]
    result.check("lecturer login", "HTTP 200", bool(target.token))

    names = [f"Lesson Student {i}" for i in range(10)]
    async with Classroom(target, names) as room:
        roster = (await call("GET", f"/api/courses/{room.course_id}/roster", auth=True)).json()["students"]
        result.check("create course and upload CSV roster", f"{len(roster)} students", len(roster) == 10)

        joined = [await room.join(name, device=f"lesson-{i}", agent=i) for i, name in enumerate(names[:8])]
        tokens = [token for token, _ in joined]
        result.check("open session and check in", f"{len(present(await room.view()))}/8 present",
                     len(present(await room.view())) == 8)

        poll = await room.quick_poll()
        await asyncio.gather(*(room.vote(t, poll, poll["options"][i % 2]) for i, t in enumerate(tokens)))
        report = (await call("POST", f"{room.path}/polls/{poll['id']}/close", auth=True)).json()
        result.check("1-click poll", f"{report['total']}/8 votes, {report['status']}",
                     report["total"] == 8 and report["status"] != "active")

        mark = len(room.feed.events)
        for token in tokens[:3]:
            await call("POST", f"{room.path}/pulse", data={"student_token": token})
        await room.feed.wait("confusion_pulse", after=mark, where=lambda e: e["alert"])
        confusion = (await room.view())["confusion"]
        result.check("confusion pulse alerts at >= 25%",
                     f"{confusion['active_percent']}% alert={confusion['alert']}",
                     confusion["alert"] and confusion["active_percent"] >= 25)

        closed = (await call("POST", f"{room.path}/close", auth=True)).json()
        result.check("close session", f"{closed['status']}, {closed['unsaved_records']} unsaved",
                     closed["status"] == "closed" and closed["unsaved_records"] == 0)

        for i, token in enumerate(tokens[:5]):
            await call("POST", f"{room.path}/feedback", json={
                "student_token": token, "clarity_rating": 3 + i % 3, "pace_rating": "just_right",
                "comment": f"readiness comment {i}",
            })
        summary = (await call("GET", f"{room.path}/feedback/summary", auth=True)).json()
        result.check("anonymous exit tickets", f"{summary['ticket_count']}/5",
                     summary["ticket_count"] == 5 and "student_id" not in json.dumps(summary))

        brief = (await call("POST", f"{room.path}/brief", auth=True, timeout=90)).json()["brief"]
        result.check("pre-lecture brief", f"source={brief['source']}", bool(brief["headline"]))

        xlsx = (await call("GET", f"{room.path}/export?format=xlsx", auth=True)).content
        rows = csv_rows((await call("GET", f"{room.path}/export?format=csv", auth=True)).content)
        marked = sum(1 for row in rows if row["Status"] == "P")
        result.check("export Excel and Moodle CSV", f"xlsx {len(xlsx)} bytes, CSV {marked} P of {len(rows)}",
                     xlsx.startswith(b"PK") and len(rows) == 10 and marked == 8)

        await room.delete()
        gone = await call("GET", f"/api/courses/{room.course_id}", auth=True, expect=(200, 404))
        result.check("cleanup: delete the test course", f"HTTP {gone.status_code}", gone.status_code == 404)
        room.course_id = ""


SUITES = {
    1: ("Thundering herd load test", suite_thundering_herd),
    2: ("Wi-Fi chaos and idempotency", suite_wifi_chaos),
    3: ("Rolling QR boundary timing", suite_rolling_qr),
    4: ("Red team: 40 legitimate + 10 cheaters", suite_red_team),
    5: ("End-to-end lesson smoke test", suite_full_lesson),
}


# ==========================================
# הרצה ודוח
# ==========================================
async def run_suites(url: str, options: Options, selected=tuple(SUITES), log=print) -> list[SuiteResult]:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(timeout=30, limits=limits) as http:
        target = Target(url, http, options)
        await target.call("GET", "/api/health")
        await target.sign_in()
        results = []
        for number in selected:
            title, run = SUITES[number]
            result = SuiteResult(f"Suite {number}: {title}")
            log(f"Running {result.title} ...")
            started = time.perf_counter()
            try:
                await run(target, result)
            except Exception as error:  # כשל בחבילה אחת לא מסתיר את התוצאות של האחרות
                result.error = f"{type(error).__name__}: {error}"
            result.duration_s = time.perf_counter() - started
            results.append(result)
        return results


def render_console(results: list[SuiteResult]) -> str:
    lines = []
    for result in results:
        lines.append(f"\n{result.title}  [{'PASS' if result.passed else 'FAIL'}]  {result.duration_s:.1f}s")
        width = max((len(c.sla) for c in result.checks), default=0)
        lines += [f"  {'PASS' if c.passed else 'FAIL'}  {c.sla:<{width}}  {c.measured}" for c in result.checks]
        if result.error:
            lines.append(f"  FAIL  {result.error}")
        lines += [f"        {note}" for note in result.notes]
    passed = sum(r.passed for r in results)
    lines.append(f"\n{passed}/{len(results)} suites passed.")
    return "\n".join(lines)


def render_report(results: list[SuiteResult], url: str, profile: str, note: str, when: datetime) -> str:
    cell = lambda text: str(text).replace("|", "\\|").replace("\n", " ")
    passed = sum(r.passed for r in results)
    lines = [
        "# ClassPulse classroom readiness report",
        "",
        f"- Run at: {when:%Y-%m-%d %H:%M:%S} UTC",
        f"- Target: `{url}` ({profile} latency limits)",
        f"- Result: **{passed}/{len(results)} suites passed**",
    ]
    if note:
        lines.append(f"- Environment: {note}")
    for result in results:
        lines += ["", f"## {result.title}: {'PASS' if result.passed else 'FAIL'} ({result.duration_s:.1f} s)", "",
                  "| SLA | Measured | Result |", "| --- | --- | --- |"]
        lines += [f"| {cell(c.sla)} | {cell(c.measured)} | {'PASS' if c.passed else 'FAIL'} |" for c in result.checks]
        if result.error:
            lines += ["", f"**Suite stopped:** {cell(result.error)}"]
        if result.notes:
            lines += [""] + [f"- {cell(n)}" for n in result.notes]
    return "\n".join(lines) + "\n"


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassPulse classroom readiness and red-team suite")
    parser.add_argument("--url", default="http://localhost:8000", help="server to test")
    parser.add_argument("--report", type=Path, help="write a Markdown report to this path")
    parser.add_argument("--profile", choices=tuple(P95_LIMIT_MS), help="latency limits (default: by host)")
    parser.add_argument("--email", default="", help="lecturer account to use instead of a throwaway one")
    parser.add_argument("--password", default="")
    parser.add_argument("--note", default="", help="environment description for the report")
    parser.add_argument("--suites", default="1,2,3,4,5", help="comma-separated suite numbers")
    args = parser.parse_args(argv)
    args.selected = tuple(int(n) for n in args.suites.split(","))
    if not set(args.selected) <= set(SUITES):
        parser.error(f"--suites takes numbers from {sorted(SUITES)}")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # מסוף Windows לא תמיד יודע להציג עברית
    options = Options(profile=args.profile or profile_for(args.url), email=args.email, password=args.password)
    try:
        results = asyncio.run(run_suites(args.url, options, args.selected))
    except (httpx.HTTPError, SuiteError) as error:
        print(f"Cannot run against {args.url}: {error}", file=sys.stderr)
        return 2
    print(render_console(results))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        report = render_report(results, args.url, options.profile, args.note, datetime.now(timezone.utc))
        args.report.write_text(report, encoding="utf-8")
        print(f"Report written to {args.report}")
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
