# ClassPulse classroom readiness report

- Run at: 2027-01-01 15:34:32 UTC
- Target: `http://127.0.0.1:8765` (local latency limits)
- Result: **5/5 suites passed**
- Environment: uvicorn 0.34.0 with one worker on the same Windows 11 machine as the suite (Python 3.13.5). An in-memory repository stands in for PocketBase, so database latency, persistence and the Caddy proxy are not covered by this run.

## Suite 1: Thundering herd load test: PASS (4.2 s)

| SLA | Measured | Result |
| --- | --- | --- |
| 0% 5xx errors | 0 server errors | PASS |
| p95 check-in < 500 ms | 160 ms | PASS |
| 80 check-ins + WebSockets in < 15 s | 80/80 in 0.29 s | PASS |
| exactly 80 unique records after close | 80 rows, 80 unique, 80 in CSV, 0 unsaved | PASS |

- Check-in latency: p50 91 ms, p95 160 ms, p99 177 ms, max 177 ms.

## Suite 2: Wi-Fi chaos and idempotency: PASS (3.8 s)

| SLA | Measured | Result |
| --- | --- | --- |
| 50 double-taps (10 x 5) all answered | 50/50, 10 new | PASS |
| 0 duplicate attendance rows | 10 rows, 0 duplicates | PASS |
| 100% dropped sockets reconnect and resync | 2/2 got the missed poll | PASS |
| connected sockets miss nothing | 8/8 got poll_opened | PASS |
| every student can act after the reconnect | 10/10 votes | PASS |

## Suite 3: Rolling QR boundary timing: PASS (20.3 s)

| SLA | Measured | Result |
| --- | --- | --- |
| strict: current token accepted in full | trust 100 | PASS |
| strict: grace-window token (~5 s) accepted in full | trust 100 | PASS |
| strict: expired token (>12 s) rejected | HTTP 403 | PASS |
| balanced: current token accepted in full | trust 100 | PASS |
| balanced: grace-window token (~5 s) accepted in full | trust 100 | PASS |
| balanced: expired token (>12 s) accepted but penalized | HTTP 200, trust 55, STALE_QR True | PASS |

## Suite 4: Red team: 40 legitimate + 10 cheaters: PASS (46.2 s)

| SLA | Measured | Result |
| --- | --- | --- |
| cheater recall >= 90% | 100% (10/10) | PASS |
| legitimate false positive rate == 0% | 0% (0/40) | PASS |
| precision >= 90% | 100% | PASS |

- Before the challenge: recall 70%, FPR 0%, precision 100%. Challenge prompts received: 10 (ghosts are disconnected and receive none).
- Network-outlier signal: observed (the server honoured the simulated X-Forwarded-For addresses).
- Cheaters here follow a fixed script; remote cheaters always guess the challenge wrong (a real guess succeeds 1 time in 6).

## Suite 5: End-to-end lesson smoke test: PASS (1.4 s)

| SLA | Measured | Result |
| --- | --- | --- |
| lecturer login | HTTP 200 | PASS |
| create course and upload CSV roster | 10 students | PASS |
| open session and check in | 8/8 present | PASS |
| 1-click poll | 8/8 votes, closed | PASS |
| confusion pulse alerts at >= 25% | 37% alert=True | PASS |
| close session | closed, 0 unsaved | PASS |
| anonymous exit tickets | 5/5 | PASS |
| pre-lecture brief | source=rules | PASS |
| export Excel and Moodle CSV | xlsx 5627 bytes, CSV 8 P of 10 | PASS |
| cleanup: delete the test course | HTTP 404 | PASS |
