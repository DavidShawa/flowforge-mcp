# Load test baseline

[baseline.json](baseline.json) was measured on 24 December 2026 on the product code of commit `9d98d7a`, before any work on its speed. It is the "before" that later changes are compared with. To repeat it, run this and leave the machine alone for a quarter of an hour:

```sh
uv run python -m bench.baseline --out report.json
```

- **Machine:** Apple M6 with 12 cores and 16 GB, macOS (Darwin 27.3.0), Python 3.11.17, SQLite 3.53.1. Other programs were running, with a load average of 2 to 4.
- **Dataset, at full scale:** 100,000 requests, 1,000,000 audit rows, 1,010 people. 93,947 requests are completed, 4,030 are running and 2,023 are returned. It takes 414 MB on disk. The sample of 1% had projected 418 MB.
- **How the data is made:** the engine of the product moves every request, one command at a time, and the rows are then written in batches. A test replays the calls of a small dataset through the real tools and compares every table.

## One client

Five runs. The range is that of the medians of the runs. The p99 of the two pending lists is their slowest call, because they have fewer than 100.

| Call | Calls | Direct: median (range), p99 | HTTP: median (range), p99 | Answer |
| --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver with 1,405 tasks | 5 | 10,224 ms (10,036 to 10,608), 10,608 | 10,622 ms (10,179 to 11,875), 11,875 | 437,035 bytes |
| `list_pending_approvals`, department manager with 167 tasks | 25 | 1,238 ms (1,221 to 1,275), 1,380 | 1,299 ms (1,269 to 1,414), 1,543 | 59,849 bytes |
| `search_requests` with text, admin | 100 | 323 ms (318 to 326), 404 | 342 ms (330 to 374), 488 | 4,922 bytes |
| `search_requests` with text, applicant | 100 | 49 ms (46 to 49), 66 | 54 ms (52 to 58), 80 | 955 bytes |
| `get_audit_log` of one request | 100 | 150 ms (150 to 152), 172 | 158 ms (152 to 169), 247 | 3,135 bytes |
| `get_instance` | 100 | 18 ms (18 to 18), 31 | 22 ms (21 to 24), 43 | 935 bytes |

The answer is the envelope as JSON. Over MCP it is sent twice, as text and as structured content, so the longest list is a result of 926,602 bytes. The audit log answers grow during the test, because each call adds a row to the request that it reads. That is why they are 4,982 bytes in the later HTTP runs.

## 16 clients, 80% reads

Five runs of 20 seconds in each mode.

| | Direct | HTTP |
| --- | --- | --- |
| Successful calls per second, median (range) | 1.18 (0.35 to 11.1) | 0.75 (0.38 to 1.37) |
| Calls: successful, `BUSY`, `INTERNAL_ERROR` | 399, 143, 0 | 95, 152, 0 |
| Latency of all calls: median, p99 | 171 ms, 15,610 ms | 10,267 ms, 19,794 ms |
| Calls that left no audit row, because the log was locked too | 134 | 93 |

**The throughput is not precise.** It depends on how often a finance or IT approver asks for their list, because one such call stops everyone for about ten seconds. The ranges of the two modes overlap, so they do not show that HTTP is slower. A change has to be far outside of these ranges to count. What does hold is that 26% of the direct calls and 62% of the HTTP calls ended with `BUSY`.

## Races

Five runs of each race in each mode. Every time there was exactly one winner, in the answers and in the database.

| Race | Direct: seconds (range), codes of all runs | HTTP: seconds (range), codes of all runs |
| --- | --- | --- |
| 100 approvals of one any-of task | 3.31 to 3.42, 5 `ok`, 495 `INVALID_STATE` | 7.59 to 8.18, 5 `ok`, 483 `INVALID_STATE`, 12 `BUSY` |
| 50 starts with one `idempotency_key` | 2.05 to 2.16, 250 `ok` for 5 new requests | 1.52 to 1.93, 250 `ok` for 5 new requests |
| 16 publishes of one draft | 0.12 to 0.20, 5 `ok`, 75 `INVALID_STATE` | 0.45 to 0.60, 5 `ok`, 75 `INVALID_STATE` |

The task of the first race has 106 candidates, of whom 100 take part.

## What limits the numbers

Measured with a profiler and with a clock on the write lock, in a separate run. `limits` in the report has the statements and their query plans.

- **`list_pending_approvals`:** 91% of the time is inside SQLite. For each request in the list, one statement reads the whole `tasks` table, because `tasks.instance_id` has no index. These scans are 83% of the call, at about 6 ms each.
- **`get_audit_log`:** 96% is inside SQLite, in two scans of the whole `audit_log`, one for the rows and one for their count.
- **`search_requests` as an admin:** 35% is inside SQLite. Most of the rest is Python, which decodes the forms of all 100,000 requests to compare their text.
- **`search_requests` as an applicant, and `get_instance`:** 88% and 75% are inside SQLite, mostly in scans of `tasks`.
- **Mixed load:** some call holds the write lock 99% of the time, and callers spend 93% of their time waiting for it. Look-ups take this lock too, because each one writes its audit row in the same transaction. The longest hold was 10.8 seconds, and SQLite gives up after 5, which is where `BUSY` comes from. The load generator used 1 to 2% of a core over HTTP, so it was not the limit.

Not measured, only concluded from the code or guessed:

- A `BUSY` call takes about ten seconds and not five, because after the first wait the server waits for the lock again to write the audit row. This fits the code and the latencies.
- Guess: approvals race more slowly over HTTP because every call also loads all users to find its caller, and because the MCP layer shares one Python process with the tools.

## What the numbers depend on

- The mix is an assumption. One of eight clients is a finance approver and one is in IT, and they open their list as often as anyone else. With four people in finance for a thousand employees, their lists are long. The manager with 167 tasks is the more usual case.
- The rows of one request lie next to each other in the file, except in `audit_log`, `notifications` and `reminders`, which are in the order of time. In a database that grew by itself, the tasks of a request would be more scattered.
- Caches are warm, and the file fits into memory.
