# Load test baseline

[baseline.json](baseline.json) was measured on 24 December 2026 on the product code of commit `9d98d7a`, before any work on its speed. It is the "before" that later changes are compared with. To repeat it, run this and leave the machine alone for a quarter of an hour:

```sh
uv run python -m bench.baseline --out report.json
```

- **Machine:** Apple M6 with 12 cores and 16 GB, macOS (Darwin 27.3.0), Python 3.11.17, SQLite 3.53.1. Other programs were running, with a load average of 2 to 4.
- **Dataset, at full scale:** 100,000 requests, 1,000,000 audit rows, 1,010 people. 93,947 requests are completed, 4,030 are running and 2,023 are returned. It takes 414 MB on disk. The sample of 1% had projected 418 MB.
- **The same seed gives other requests today.** Since the example `supplier_onboarding` has `resubmission` set to `reroute`, some of its requests take more steps. At full scale, 93,928 are completed, 4,029 are running and 2,043 are returned.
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

# After unit 1.2: look-ups read without the write lock

A look-up now runs in a read transaction and takes the write lock only for its audit row. [after-1.2.json](after-1.2.json) was measured on commit `bc486ba` with the command of the baseline. The bench had meanwhile learned to report each run and who holds the lock, so the old product code was measured again with it, just before: [before-1.2.json](before-1.2.json), commit `0d493b6`. Same machine, same evening, five runs each. Ranges are those of the runs.

| 16 clients, 80% reads | Before | After |
| --- | --- | --- |
| `BUSY`, direct | 140 of 213 calls (46% to 82%) | 0 of 2,213 (0% in every run) |
| `BUSY`, HTTP | 151 of 302 calls (35% to 65%) | 0 of 1,472 (0% in every run) |
| Calls without an audit row, direct | 132 (25 to 28 per run) | 0 (0 in every run) |
| Calls without an audit row, HTTP | 84 (8 to 27 per run) | 0 (0 in every run) |
| Write lock held, share of the time, direct | 99.6% (99.3% to 99.8%) | 28% (28% to 30%) |
| Successful calls per second, direct | 0.28 (0.26 to 1.27) | 11.52 (10.62 to 12.68) |
| Successful calls per second, HTTP | 1.18 (0.75 to 2.34) | 8.11 (7.12 to 8.74) |
| p99 of `list_pending_approvals`, direct and HTTP | 20.4 s, 12.3 s | **36.1 s, 33.4 s** |
| Highest p99 of any other tool, direct and HTTP | 15.7 s, 21.1 s | 3.0 s, 4.5 s |

- **The 28% is low because of how a run ends.** Clients start no call after 20 seconds, but the last long lists take a run to about 39. If all the holding fell into the first 20 seconds, the share there would be 53% to 58%.
- **The direct baseline was 11.1 calls per second in its best run.** The old throughput depends on chance, so the gain is a range and not a factor.

| One client, median (range of the runs) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver | 11,361 ms (10,789 to 11,677) | 10,063 ms (10,031 to 10,089) | 10,955 ms (10,366 to 11,472) | 10,186 ms (10,158 to 10,246) |
| `list_pending_approvals`, department manager | 1,282 ms (1,255 to 1,354) | 1,214 ms (1,210 to 1,216) | 1,323 ms (1,245 to 1,404) | 1,233 ms (1,230 to 1,239) |
| `search_requests` with text, admin | 338 ms (331 to 348) | 320 ms (317 to 323) | 346 ms (330 to 360) | 330 ms (325 to 331) |
| `search_requests` with text, applicant | 50 ms (48 to 52) | 49 ms (46 to 49) | 53 ms (53 to 56) | 53 ms (49 to 53) |
| `get_audit_log` of one request | 155 ms (153 to 158) | 149 ms (148 to 149) | 160 ms (156 to 166) | 153 ms (153 to 154) |
| `get_instance` | 19.0 ms (18.8 to 19.2) | 18.3 ms (18.2 to 18.3) | 22.5 ms (21.8 to 23.3) | 21.5 ms (21.4 to 21.6) |

No call got slower for one client. The small gains are not a result: the first baseline had almost the same times as the new code, and the machine was busier during the second.

| Races, seconds (range) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| 100 approvals of one any-of task | 3.51 to 3.71 | 3.01 to 3.42 | 7.29 to 8.20, 14 `BUSY` | 7.23 to 7.80, 11 `BUSY` |
| 50 starts with one `idempotency_key` | 1.94 to 2.17 | 1.49 to 2.16 | 1.72 to 2.00 | 1.54 to 1.94 |
| 16 publishes of one draft | 0.12 to 0.27 | 0.13 to 0.17 | 0.46 to 0.61 | 0.49 to 0.60 |

Every race still had exactly one winner, in the answers and in the database, and every call left its audit row.

## What limits it now

Measured in separate runs with a clock on the write lock, for HTTP inside the server.

- **Who still holds the lock in the mixed load:** `start_process_instance`, 21% to 24% of the time at about 125 ms per call, then `approve_request`, 3% to 8% with its preview. The audit rows of all look-ups together hold it for less than 1%, at about 0.5 ms each.
- **The `BUSY` that is left, in the HTTP race of 100 approvals:** the previews of the approvals. In a repeat with five of them, each call waited 5.4 seconds, and previews of others held the lock for 4.4 to 4.8 of these. A preview changes nothing, but takes `BEGIN IMMEDIATE`.
- **Why the long lists got slower:** they used to run one at a time, while others gave up. Now several run at once and compete for the machine. The list of a department manager takes 1.2 s alone, 2.2 s when four run and 4.9 s when eight run. It is the same in eight processes as in eight threads, so Python's lock is not the reason. That leaves cores and memory, which was not measured further. Fewer table scans would help.
- **Waiting for the lock is not in turn.** The longest wait in each run was 1.0 to 3.5 s, while nobody held the lock longer than 0.6 s at a time. SQLite lets waiting callers retry, not queue. Nothing reached the limit of 5 s in the mixed load.

## A long list can fail in the client

One of the 1,472 HTTP calls, a `list_pending_approvals`, ended with an `MCPError` in the client. A repeat of 1,456 calls had none. The message was not recorded, so this cause is inferred: an answer that takes more than 15 seconds is sent as an event stream, and the Python client refuses an event above 1 MiB. In a test with a delay of 16 seconds, a result of 1.00 MB arrived and the next larger one, about 1.1 MB, failed with `Server-sent event exceeded the 1048576 byte limit`. The longest list of the dataset has 1,489 tasks and about 0.98 MB, and it grows during the load. The limit is older than this change, but slower lists reach it more easily.

# After unit 1.3: every hot query has an index

[after-1.3.json](after-1.3.json) was measured on commit `0da399c` with the command and the bench of 1.2, on the same machine, five runs each. "Before" is [after-1.2.json](after-1.2.json), from about an hour earlier. Ranges are those of the runs.

| One client, median (range of the runs) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver | 10,063 ms (10,031 to 10,089) | 415 ms (399 to 436) | 10,186 ms (10,158 to 10,246) | 485 ms (482 to 505) |
| `list_pending_approvals`, department manager | 1,214 ms (1,210 to 1,216) | 53 ms (52 to 58) | 1,233 ms (1,230 to 1,239) | 65 ms (65 to 66) |
| `search_requests` with text, admin | 320 ms (317 to 323) | 184 ms (179 to 195) | 330 ms (325 to 331) | 188 ms (186 to 190) |
| `search_requests` with text, applicant | 49 ms (46 to 49) | 3.5 ms (3.3 to 3.6) | 53 ms (49 to 53) | 6.4 ms (6.4 to 6.5) |
| `get_audit_log` of one request | 149 ms (148 to 149) | 2.9 ms (2.8 to 3.0) | 153 ms (153 to 154) | 6.4 ms (6.2 to 6.5) |
| `get_instance` | 18.3 ms (18.2 to 18.3) | 2.5 ms (2.5 to 2.8) | 21.5 ms (21.4 to 21.6) | 5.3 ms (5.3 to 5.4) |

| 16 clients, 80% reads | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| Successful calls per second | 11.5 (10.6 to 12.7) | 16.4 (13.9 to 18.2) | 8.1 (7.1 to 8.7) | 11.7 (10.8 to 12.5) |
| `BUSY` | 0 of 2,213 | 0 of 1,707 | 0 of 1,472 | **2 of 1,271** |
| Calls without an audit row | 0 | 0 | 0 | 0 |
| p99 of `list_pending_approvals` | 36.1 s | 6.2 s | 33.4 s | 7.4 s |
| p99 of `search_requests` | 2.2 s | **9.2 s** | 4.5 s | **12.3 s** |
| `start_process_instance`: median, p99 | 150 ms, 0.6 s | **251 ms, 2.1 s** | 403 ms, 2.3 s | **772 ms, 3.7 s** |
| `approve_request`: median, p99 | 501 ms, 2.4 s | 442 ms, **3.5 s** | 2,124 ms, 3.7 s | **2,779 ms, 6.8 s** |
| Write lock held, share of the time | 28% (28% to 30%) | **76% (72% to 85%)** | not measured | not measured |

| Races, seconds (range) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| 100 approvals of one any-of task | 3.01 to 3.42 | 1.01 to 1.52 | 7.23 to 7.80, 11 `BUSY` | 1.96 to 2.11, 0 `BUSY` |
| 50 starts with one `idempotency_key` | 1.49 to 2.16 | 0.59 to 0.90 | 1.54 to 1.94 | 0.76 to 1.06 |
| 16 publishes of one draft | 0.13 to 0.17 | 0.15 to 0.37 | 0.49 to 0.60 | 0.48 to 0.58 |

Every race still had exactly one winner, in the answers and in the database. The direct publish race is not slower: in 15 runs each of the old and the new code, taking turns, it took 0.11 to 0.51 s before and 0.14 to 0.42 s after.

**One client is much faster. Many clients gained little, and writes and searches got slower under load.** The next limit is the Python process, see below.

## What the indexes cost

| | Before | After |
| --- | --- | --- |
| Dataset on disk | 414 MB | 496 MB, or 487 MB when an old file gets its indexes |
| Seed time, one run each | 84 s | 90 s |
| Audit row of a look-up, alone | 0.13 ms (0.11 to 0.14) | 0.14 ms (0.14 to 0.14) |
| `start_process_instance`, alone | 20.2 ms (20.1 to 20.4) | 2.6 ms (2.6 to 2.6) |
| `approve_request` with its preview, department manager, alone | 113 ms (112 to 113) | 7.0 ms (6.9 to 7.1) |
| `approve_request` with its preview, finance approver, alone | 180 ms (178 to 187) | 7.5 ms (7.3 to 8.1) |

The last four rows are medians of four runs of the old and the new code, taking turns on copies of one dataset. No write got slower by itself.

An old file of this size gets its indexes at the next start, in 1.3 s. Five processes that started on it at once each took 1.3 to 1.5 s, and none reached the limit of 5 s. A start on a file that has them takes 4 ms.

## The queries and their indexes

| Index | For |
| --- | --- |
| `tasks_by_instance` | loading a request, checking who may see it |
| `task_candidates_by_user` | the pending list, searches by anyone but an admin |
| `task_handovers_by_giver`, `instances_by_applicant` | searches by anyone but an admin |
| `tasks_by_actor` | searches with `acted_on_by_me` |
| `instances_by_age` | the id of a new request, the live page |
| `instances_open` | a search for running or returned requests |
| `notifications_by_instance`, `reminders_by_instance` | showing a request, the pending list |
| `audit_log_by_target`, `audit_log_by_task` | the log of one request, the live page |
| `audit_log_by_actor`, `audit_log_not_ok` | the log of one person, the log of refused calls |

An index can also make a query slower. SQLite has no statistics here, so it can choose one that matches nearly every row. All 240 combinations of filters that were tried gave the same results with the old and the new code on this dataset. A first version made the lookup of earlier decisions up to 3.5 times slower, so some conditions are now written so that they only filter. What is left is a finance approver who searches the requests of one process, at 96 to 102 ms instead of 86 ms.

Measured and left out:

- **Pending tasks by request:** SQLite does not use it beside `task_candidates_by_user`. Alone it would make the first query of the pending list faster, 2 ms instead of 18 ms, but searches need the other one.
- **Audit rows by tool:** 58 ms would become 2 ms for an admin who filters by nothing else. It takes 27 MB, and SQLite preferred it to the index of the request, at 124 ms.
- **Requests by version:** 26 ms instead of 30 ms.
- **Sign-in tokens by sign-in:** not used alone. With a second index by expiry, issuing tokens would take 3 ms instead of 22 ms, with 177,000 made-up tokens. That happens once an hour for each client.

## What limits it now

- **Many clients: one Python process.** The same 16 clients on the same database got about 380 calls per second as 16 processes, and 16 to 19 as threads of one process (two runs of 12 seconds each). In processes a start held the write lock for 5 ms, in threads for 106 to 188 ms. So the database is not the limit. The likely reason is Python's global lock: a call that holds the write lock waits for its turn to run Python. Before, most threads were inside a table scan, which does not need that lock. A shorter switch interval of Python did not help.
- **The two `BUSY` over HTTP:** not traced one by one. In the direct load with a clock on the lock, the longest wait was 5.2 s and one call got `BUSY`, while nobody held the lock for longer than 0.63 s. Waiting callers retry and do not queue, so one can be unlucky for 5 s.
- **The pending lists:** 6% of the time is inside SQLite. The rest is Python, mostly SQLAlchemy, for 9,806 statements in the longest list. Loading the requests together would remove most of them.
- **`search_requests` as an admin:** 9% is inside SQLite. The rest decodes the forms of all 100,000 requests and compares their text. A finance approver can see 63,000 requests and waits 191 ms alone. Under load, these searches are the likely reason for the p99 of 9 and 12 s.
- **`get_instance`, `get_audit_log` and the search of an applicant:** 7% to 8% is inside SQLite. The rest is Python, spread over many functions.

These still read a whole table, and no index would change that:

- An admin's search over all requests, because Python compares the text.
- The log filtered by `ok`, which matches 99% of the rows (54 ms), or by a tool alone (58 ms). The number of all rows is counted from an index, in 2 ms.
- `get_comment_context` reads the log from its end until it has enough earlier decisions. For an approver that takes 7 to 26 ms, which was 22 to 47 ms. **When a step has no earlier decision, it reads the whole log:** 0.5 to 1.4 s for an approver and 2.8 s for an admin, as before. It would need a table of decisions.

# After unit 1.4: lists and searches do no work per row in Python

[after-1.4.json](after-1.4.json) was measured on commit `7e7a7b7` with the same command, on the same machine, five runs each. "Before" is [after-1.3.json](after-1.3.json), from about 45 minutes earlier. Ranges are those of the runs.

| One client, median (range of the runs) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver | 415 ms (399 to 436) | 62 ms (47 to 64) | 485 ms (482 to 505) | 127 ms (127 to 144) |
| `list_pending_approvals`, department manager | 53 ms (52 to 58) | 9.3 ms (9.2 to 9.5) | 65 ms (65 to 66) | 21 ms (20 to 21) |
| `search_requests` with text, admin | 184 ms (179 to 195) | 8.4 ms (8.3 to 8.5) | 188 ms (186 to 190) | 10 ms (10 to 10) |
| `search_requests` with text, applicant | 3.5 ms (3.3 to 3.6) | 1.1 ms (1.1 to 1.1) | 6.4 ms (6.4 to 6.5) | 2.3 ms (2.3 to 2.3) |
| `get_audit_log` of one request | 2.9 ms (2.8 to 3.0) | 1.1 ms (1.0 to 1.1) | 6.4 ms (6.2 to 6.5) | 3.0 ms (2.9 to 3.2) |
| `get_instance` | 2.5 ms (2.5 to 2.8) | 0.8 ms (0.8 to 0.8) | 5.3 ms (5.3 to 5.4) | 2.0 ms (2.0 to 2.1) |

| 16 clients, 80% reads | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| Successful calls per second | 16.4 (13.9 to 18.2) | 338 (304 to 345) | 11.7 (10.8 to 12.5) | 128 (120 to 136) |
| `BUSY` | 0 of 1,707 | 0 of 33,345 | 2 of 1,271 | 0 of 12,897 |
| Calls without an audit row | 0 | 0 | 0 | 0 |
| p99 of `list_pending_approvals` | 6.2 s | 0.71 s | 7.4 s | 0.69 s |
| p99 of `search_requests` | 9.2 s | 0.53 s | 12.3 s | 0.31 s |
| `start_process_instance`: median, p99 | 251 ms, 2.1 s | 7 ms, 0.18 s | 772 ms, 3.7 s | 81 ms, 0.38 s |
| `approve_request`: median, p99 | 442 ms, 3.5 s | 11 ms, 0.22 s | 2,779 ms, 6.8 s | 221 ms, 0.65 s |
| Write lock held, share of the time | 76% (72% to 85%) | 61% (59% to 62%) | not measured | not measured |

The direct clients were so fast that some approvers ran out of tasks. 402 of the 33,345 calls were look-ups that should have been approvals.

| Races, seconds (range) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| 100 approvals of one any-of task | 1.01 to 1.52 | 0.27 to 0.60 | 1.96 to 2.11 | 0.36 to 0.53 |
| 50 starts with one `idempotency_key` | 0.59 to 0.90 | 0.19 to 0.51 | 0.76 to 1.06 | 0.24 to 0.38 |
| 16 publishes of one draft | 0.15 to 0.37 | 0.15 to 0.24 | 0.48 to 0.58 | 0.08 to 0.14 |

Every race still had exactly one winner, in the answers and in the database.

## What changed

- **Requests are loaded together.** The pending list, the hits of a search and the live page take the same number of statements for one request as for thousands. For the longest list that is 13 instead of 9,841, both counted on a new dataset. The live page takes 28 instead of 820, and 8 ms instead of 48 ms.
- **The text of a search is compared in SQL.** The table `instance_texts` has the folded id and values of each request.
- **The directory is decoded only when its rows changed.** This was 1.6 ms of every call, with 1,010 people. The rows are still read each time, in 0.1 ms, and they are the key of the cache. So it cannot be out of date after a reset. A definition takes 0.013 ms to decode and has no cache.
- **A save writes only the tasks that changed.** With several tasks, an approval took 2.9 ms instead of 3.4 ms. With one task there was no gain.
- **The tasks of a list arrive as one value.** Python lets go of its global lock for every row that it fetches, and a list had 24,000 rows. Beside 12 busy threads the longest list took 0.5 to 0.9 s, and now 0.13 to 0.17 s.

The last change is also a trade. Two runs of 10 seconds each of the code before and after it, taking turns, over HTTP:

| 16 clients over HTTP | Before the last change | After it |
| --- | --- | --- |
| Calls per second | 215 and 219 | 134 and 136 |
| Lists above 100 kB: number, median | 27 and 26, 2.1 and 2.3 s | 91 and 86, 0.29 and 0.31 s |
| All other calls: median, p99 | 23 and 22 ms, 0.38 and 0.38 s | 94 and 94 ms, 0.34 and 0.41 s |

The approvers with long lists used to wait while the others worked. Now they get their turn, and the other calls wait for them. A limit on the length of the list would help both.

## What it cost

| | Before | After |
| --- | --- | --- |
| Dataset on disk | 496 MB | 505 MB |
| Seed time, one run each | 90 s | 84 s |
| Start on a file that has everything | 4 ms at first, then 1 ms | 16 ms |
| Audit row of a look-up, alone | 0.12 and 0.15 ms | 0.14 and 0.14 ms |
| `start_process_instance`, alone | 2.5 ms (2.5 to 2.5) | 1.0 ms (1.0 to 1.0) |
| `approve_request` with its preview, department manager, alone | 6.8 ms (6.8 to 6.8) | 2.3 ms (2.3 to 2.4) |
| `approve_request` with its preview, finance approver, alone | 7.8 ms (7.6 to 7.8) | 2.3 ms (2.3 to 2.4) |
| `reject_request` with its preview, finance approver, alone | 7.6 ms (7.5 to 7.6) | 2.1 ms (2.1 to 2.2) |
| `resubmit_request`, alone | 3.2 ms (3.2 to 3.2) | 1.3 ms (1.3 to 1.3) |

The last five rows are medians of four runs of the old and the new code, taking turns on copies of one dataset. The audit row has two runs of each. No write got slower, alone or under load.

A file from after 1.3 gets the texts of its 100,000 requests at the next start, in 0.4 s. Five processes that started on it at once took 0.45 to 0.85 s. On a file without the indexes of 1.3 they took 2.0 to 2.3 s. None reached the limit of 5 s, and every request had its text once.

**Restart every server process after the upgrade.** One that still runs the old code does not write texts. The next start adds a text that is missing, but it does not notice one that is outdated because the old code resubmitted the request.

The old and the new code gave the same answers to 1,112 look-ups on this dataset: 928 searches, with every combination of status, involvement and two of the processes, 33 pending lists, 150 requests and the live page. The same 450 writes left the same rows in every table except the log and the new one.

## What limits it now

- **Many clients: still one Python process.** Its threads used 2.6 to 2.8 cores in the direct mode, SQLite included, and the server 1.5 to 1.7 over HTTP. The long lists take much of that. Alone, one takes 62 ms, and 65 ms more to be sent as 0.9 MB over HTTP.
- **The pending lists:** 39% is inside SQLite for the longest one. 34% decodes the JSON of its tasks and forms. The rest builds the answer.
- **`search_requests` as an admin:** 81% is inside SQLite, which reads all texts. An index cannot find a text that starts anywhere in a value.
- **`search_requests` with text by a finance approver:** 85 ms instead of 187 ms. The time is inside SQLite, which looks up each of the 63,000 requests that this person can see.
- **`get_instance`, `get_audit_log` and the search of an applicant:** 9% to 19% is inside SQLite. The rest is Python, spread over many functions.
- **Writes under load:** the longest wait for the write lock was 1.5 to 2.3 s, while nobody held it for longer than 0.1 s. Waiting callers retry and do not queue, as before.

Not changed, and older than this unit: the store has at most 15 connections. In a test with 16 threads that never paused, one call got none for 30 seconds and ended with `INTERNAL_ERROR`. In the mixed load, 32 connections gave the same throughput as 15.

# After unit 1.5: the pending list has a limit

[after-1.5.json](after-1.5.json) was measured on commit `83ef6c1` with the same command, on the same machine, five runs each. "Before" is [after-1.4.json](after-1.4.json). Ranges are those of the runs.

`list_pending_approvals` now returns 20 tasks by default and at most 50, with the total and a note that says how to reach the others. Tasks with a reminder come first, then those of the oldest requests.

| Size of the answer | Before | After |
| --- | --- | --- |
| Finance approver with 1,405 tasks: answer, MCP result | 437,035 and 926,602 bytes | 7,209 and 15,424 bytes |
| Department manager with 167 tasks: answer, MCP result | 59,849 and 126,770 bytes | 8,062 and 17,240 bytes |

With `limit` 50, the data of the finance approver is 17,228 bytes, without the envelope.

| One client, median (range of the runs) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver | 62 ms (47 to 64) | 21 ms (21 to 23) | 127 ms (127 to 144) | 24 ms (24 to 24) |
| `list_pending_approvals`, department manager | 9.3 ms (9.2 to 9.5) | 7.4 ms (7.2 to 7.5) | 21 ms (20 to 21) | 9.7 ms (9.6 to 9.7) |
| `search_requests` with text, admin | 8.4 ms (8.3 to 8.5) | 8.4 ms (8.3 to 8.5) | 10 ms (10 to 10) | 10 ms (10 to 10) |
| `search_requests` with text, applicant | 1.1 ms (1.1 to 1.1) | 1.1 ms (1.0 to 1.1) | 2.3 ms (2.3 to 2.3) | 2.3 ms (2.3 to 2.3) |
| `get_audit_log` of one request | 1.1 ms (1.0 to 1.1) | 1.1 ms (1.1 to 1.1) | 3.0 ms (2.9 to 3.2) | 3.0 ms (2.8 to 3.2) |
| `get_instance` | 0.8 ms (0.8 to 0.8) | 0.8 ms (0.8 to 0.8) | 2.0 ms (2.0 to 2.1) | 2.0 ms (2.0 to 2.1) |

| 16 clients, 80% reads | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| Successful calls per second | 338 (304 to 345) | 569 (566 to 583) | 128 (120 to 136) | 379 (366 to 391) |
| `BUSY` | 0 of 33,345 | 0 of 57,431 | 0 of 12,897 | 0 of 38,036 |
| Calls without an audit row | 0 | 0 | 0 | 0 |
| `list_pending_approvals`, everyone: median, p99 | 12 ms, 0.71 s | 11 ms, 0.27 s | 137 ms, 0.69 s | 21 ms, 0.41 s |
| `get_instance`: median, p99 | 11 ms, 0.49 s | 8 ms, 0.27 s | 83 ms, 0.39 s | 13 ms, **0.47 s** |
| `search_requests`: median, p99 | 29 ms, 0.53 s | 20 ms, 0.31 s | 109 ms, 0.31 s | 34 ms, **0.46 s** |
| `start_process_instance`: median, p99 | 7 ms, 0.18 s | 5 ms, 0.15 s | 81 ms, 0.38 s | 11 ms, 0.39 s |
| `approve_request`: median, p99 | 11 ms, 0.22 s | 7 ms, 0.17 s | 221 ms, 0.65 s | 35 ms, 0.60 s |
| Slowest call | 3.5 s | 2.3 s | 1.1 s | **2.3 s** |

Approvers ran out of tasks more often, because more calls fit into a run. 1,216 direct calls and 467 HTTP calls were look-ups that should have been approvals.

| Races, seconds (range) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| 100 approvals of one any-of task | 0.27 to 0.60 | 0.18 to 0.40 | 0.36 to 0.53 | 0.30 to 0.57 |
| 50 starts with one `idempotency_key` | 0.19 to 0.51 | 0.24 to 0.63 | 0.24 to 0.38 | 0.17 to 0.46 |
| 16 publishes of one draft | 0.15 to 0.24 | 0.14 to 0.30 | 0.08 to 0.14 | 0.08 to 0.31 |

Every race still had exactly one winner, in the answers and in the database.

The report mixes the lists of all clients. So the code before and after was also run in turns over HTTP, on fresh copies of one dataset. Each comparison has three runs of 10 seconds of each version. The numbers are those of the runs.

| 16 clients over HTTP | Before | After |
| --- | --- | --- |
| The list with 1,489 tasks, median | 311, 371 and 365 ms | 49, 53 and 47 ms |
| The list with 1,405 tasks, median | 296, 256 and 389 ms | 42, 43 and 51 ms |
| All calls except lists above 100 kB: median | 84, 88 and 79 ms | 16, 17 and 17 ms |
| All calls except lists above 100 kB: p99 | 0.42, 0.41 and 0.44 s | 0.48, 0.48 and 0.47 s |

Each of the two long lists was asked for only 9 to 12 times in a run before, and 18 to 44 times after. **The median of the other calls is below the 22 to 23 ms from before the last change of 1.4. Their p99 is not better.**

## What limits it now

- **The longest list alone:** 87% is inside SQLite. The first query looks up the status of all 65,904 tasks that this person ever had, to find the 1,405 that wait. That takes 18 to 19 ms, with or without the order and the reminders. The length of the list and the limit hardly matter: 19 ms for one task and 21 ms for 50. So the time still grows with the history of a person. An index of the pending tasks would help, and is not part of this unit.
- **The p99 over HTTP:** not traced. In the direct load with a clock on the write lock, callers spent about 59% of their time waiting for it, and the longest wait was up to 2.4 s, while nobody held it for longer than about 0.04 s. Waiting callers retry and do not queue, as before.

# After unit 1.6: the loose ends

[after-1.6.json](after-1.6.json) was measured on commit `7d29bf8` with the same command, on the same machine, five runs each. [phase1.md](phase1.md) compares it with the baseline. This section says what changed since 1.5, and what each change costs.

## Writers take turns

SQLite does not queue the callers that wait for its write lock. Each one sleeps and tries again. Now the writers of one process queue in the `Store`, in the order in which they came, and only the first one asks SQLite for the lock. The old and the new code took turns, five runs of 10 seconds each on fresh copies of one dataset. Both sides had the new connection pool and the new queries.

| 16 clients, 80% reads, median (range of the runs) | Without the queue, direct | With it, direct | Without the queue, HTTP | With it, HTTP |
| --- | --- | --- | --- | --- |
| Successful calls per second | 529 (520 to 533) | 535 (533 to 546) | 355 (345 to 367) | 366 (364 to 369) |
| p99 | 283 ms (278 to 341) | 157 ms (155 to 161) | 469 ms (462 to 481) | 156 ms (153 to 161) |
| Slowest call | 1,130 ms (1,010 to 1,537) | 216 ms (202 to 245) | 1,695 ms (1,500 to 2,059) | 225 ms (215 to 231) |
| Median | 9 ms (9 to 10) | **23 ms (22 to 23)** | 18 ms (17 to 19) | **34 ms (34 to 35)** |

**The median got worse.** Before, most callers passed the unlucky ones. Now everybody waits for about the same time.

Two other costs were measured. Threads that never pause get about 5% fewer calls per second. A second process that writes to the same file did not wait longer than before: its slowest start took 48, 81 and 134 ms with the queue, and 159, 361 and 689 ms without it.

A call can now wait for up to five seconds in the queue and for five more in SQLite, when another process holds the file that long.

## The connection pool has no limit

With at most 15 connections, one thread could wait for one until it gave up after 30 seconds. `bench/crowd.py` shows it, with threads that never pause. One run each:

| 64 threads for 35 s | Before | After |
| --- | --- | --- |
| Calls: successful, `INTERNAL_ERROR` | 51,415, 49 | 48,427, 0 |
| Slowest call | 35 s | 0.08 s |

Without a limit and without the queue, the slowest call took 5.0 s in a run of 8 seconds, just at the limit for `BUSY`. So the pool alone would only have moved the problem. The number of connections is still bounded, because each thread uses one at a time and `serve-http` runs tools in at most 40 threads.

Idle connections stay open, because closing them gains nothing measurable: with 64 threads, keeping 5 instead of all 32 to 43 gave 1,368 instead of 1,382 calls per second, no error on either side, and the same 113 to 117 MB of memory (medians of five runs of 4 seconds, in turns).

The mixed load with 64 clients had no error before or after. One run of 40 seconds each: the slowest call went from 2.5 to 0.31 s direct, and from 2.4 to 0.71 s over HTTP.

To repeat it on the old and the new code:

```sh
mkdir /tmp/flowforge-old && git archive 83ef6c1 src | tar -x -C /tmp/flowforge-old
PYTHONPATH=/tmp/flowforge-old/src uv run python -m bench.crowd
uv run python -m bench.crowd
```

## The pending list starts with what is pending

Unit 1.3 left out an index on pending tasks, because SQLite does not use it beside `task_candidates_by_user`. That is still so when the query stays as it was. The query now hides the task id from that index, so SQLite starts with the pending tasks of all people and checks for each whether the person is a candidate.

Medians of five runs of the old code, and of three of the new code, on copies of one dataset, direct:

| One client | Before | After |
| --- | --- | --- |
| `list_pending_approvals`, finance approver with 65,904 tasks ever | 20.4 ms | 3.8 ms |
| `list_pending_approvals`, department manager with 9,505 | 6.4 ms | 2.7 ms |
| `list_pending_approvals`, someone who never had a task | 0.70 ms | 0.78 ms |
| `search_requests` with `waiting_for_me`, finance approver | 41.7 ms | 25.2 ms |
| `search_requests` with `waiting_for_me`, someone who never had a task | 0.65 ms | 0.73 ms |
| `start_process_instance` | 1.01 ms | 1.07 ms |
| `approve_request` with its preview | 2.62 ms | 2.68 ms |
| `reject_request` with its preview | 2.39 ms | 2.49 ms |
| `resubmit_request` with another form | 1.25 ms | 1.35 ms |

The writes include the queue, the index and the trigger below. The index takes 0.2 MB. In this dataset, a person with a short history does not exist: 981 of 1,010 people never had a task, and all others had more than 1,500. For someone with only a few, the list would take about 1 ms longer than before.

## Earlier decisions of a new step

`get_comment_context` read the audit log from its end until it had five earlier decisions of the step. When there were none, it read all of it: 1,000,000 rows, whose events Python decodes. Now it first looks for up to 101 requests on which the step was decided. With 100 or fewer, it reads only their rows of the log.

| The query for earlier decisions, median of three calls | Before | After |
| --- | --- | --- |
| No decision yet, admin | 2,737 ms | 14 ms |
| No decision yet, finance approver | 1,408 ms | 13 ms |
| No decision yet, department manager | 586 ms | 13 ms |
| The step has the name of a step in another process, finance approver | 395 ms | 30 ms |
| Many decisions, finance approver | 25 to 31 ms | 25 to 31 ms |

- **No index was added.** The 13 ms are a scan of the `tasks` table, so they grow with it. An index on the step would take 6.4 MB and make them 0, but the case in the fourth row would still take 23 ms.
- **What is left:** a step with many decisions, of which the person may see fewer than five. For someone with few requests that took up to 248 ms, as before. The same holds for a step that was decided often, but not lately.

## Search text that older code left outdated

A process that still runs code from before 1.4 changes the form of a request and not its text for the search. This was repeated with that code (commit `8596ab2`) on an upgraded file. The request was resubmitted with "Sextant" instead of "Astrolabe". The search still found it by the old word, and a restart did not change that.

A trigger in the file now drops the text when a form changes, whichever code changes it. The new code writes the new text right after that. After older code, the text is missing until the next start of any new process, which adds it. Until then a text search does not find that request.

## What was not changed

- **`BUSY` still says "Another process is using the database".** That is text for agents. No call got it in any run of this unit.
- **`search_requests` by a finance approver** takes 85 ms alone and is now the slowest call of the mixed load. It has to look up each of the 63,000 requests that this person can see.

# After the review of phase 1: every waiting task can be reached

[after-review.json](after-review.json) has the code of commit `3423459` and the code with the fixes. They took turns on copies of one full-size dataset, five runs each. The races and the limits were not measured again.

`list_pending_approvals` can now continue after a task, and narrow the list to an applicant or a process. `search_requests` can continue after a request.

| | Before | After |
| --- | --- | --- |
| Pending list of the finance approver, HTTP | 6.5 ms (6.4 to 6.9) | 6.9 ms (6.5 to 7.1) |
| Pending list of the department manager, HTTP | 5.7 ms (5.6 to 5.7) | 5.9 ms (5.7 to 6.0) |
| Answer for the finance approver | 7,209 bytes | 8,573 bytes |
| 16 clients, HTTP, successful calls per second | 384 (375 to 388) | 382 (370 to 384) |
| 16 clients, HTTP, p99 | 146 ms (140 to 150) | 148 ms (142 to 149) |
| 16 clients, HTTP, refused calls and calls without an audit row | 0 | 0 |

The load with 16 clients shows no measurable difference. The answers are longer because each item names its process and its applicant by id, and because the note says more.

A page costs the same wherever it is. For the finance approver with 1,405 tasks, 20 items took 3.7 ms at the start of the list, 3.6 ms after the middle and 3.6 ms at the end, direct. With a filter by applicant it was 3.2 ms, and by process 3.9 ms. Going on from page to page, 50 at a time, gave all 1,405 tasks in 29 answers. SQLite still goes through the pending tasks of all people for each page, as before.
