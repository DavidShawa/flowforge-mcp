# Phase 1: from the baseline to the final state on SQLite

The server was measured with 100,000 requests and 1,000,000 audit rows, before any work on its speed and after six units of work. At the start, one long list stopped everyone for ten seconds, and most calls over HTTP ended with `BUSY`. Now 16 clients get 382 to 395 answers per second over HTTP, every call succeeds, and the slowest one takes 0.21 s.

- **Before:** [baseline.json](baseline.json), 24 December 2026, product code of commit `9d98d7a`.
- **After:** [after-1.6.json](after-1.6.json), 25 December 2026, product code of commit `8701909`.
- **Machine for both:** Apple M6 with 12 cores and 16 GB, macOS (Darwin 27.3.0), Python 3.11.17, SQLite 3.53.1. Other programs were running. The load average was 3.5 before the first run and 1.9 before the second.
- **Dataset for both:** made with the same seed. It has 100,000 requests, 1,000,000 audit rows and 1,010 people. 93,947 requests are completed, 4,030 are running and 2,023 are returned. It takes 414 MB with the old schema and 505 MB with the new one, because of the indexes and the texts for search.
- **Two modes:** "direct" calls the functions of the tools from threads that share one `Store`. "HTTP" uses real MCP clients against one `flowforge serve-http` process. Clients and server share the machine.

## The numbers

Five runs each. A cell has the median over all calls and, in brackets, the range of the medians of the runs.

| One client | Calls | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- | --- |
| `list_pending_approvals`, finance approver with 1,405 tasks | 5 | 10,224 ms (10,036 to 10,608) | 4.2 ms (4.2 to 4.3) | 10,622 ms (10,179 to 11,875) | 6.9 ms (6.5 to 7.1) |
| `list_pending_approvals`, department manager with 167 tasks | 25 | 1,238 ms (1,221 to 1,275) | 3.3 ms (3.2 to 3.3) | 1,299 ms (1,269 to 1,414) | 5.9 ms (5.7 to 6.0) |
| `search_requests` with text, admin | 100 | 323 ms (318 to 326) | 8.3 ms (8.2 to 8.4) | 342 ms (330 to 374) | 10.0 ms (9.9 to 10) |
| `search_requests` with text, applicant | 100 | 49 ms (46 to 49) | 1.0 ms (1.0 to 1.1) | 54 ms (52 to 58) | 2.3 ms (2.2 to 2.3) |
| `get_audit_log` of one request | 100 | 150 ms (150 to 152) | 1.1 ms (1.0 to 1.1) | 158 ms (152 to 169) | 3.0 ms (2.8 to 3.2) |
| `get_instance` | 100 | 18 ms (18 to 18) | 0.8 ms (0.8 to 0.8) | 22 ms (21 to 24) | 2.0 ms (2.0 to 2.0) |

The two pending lists are not the same work as before. They now return 20 tasks and the total, and not every task.

The two rows of `list_pending_approvals` were measured again after the review of phase 1, in [after-review.json](after-review.json), because each item of the list has two more fields since then. The load with 16 clients over HTTP was measured again too and did not change, so the table below is as it was.

| 16 clients, 80% reads, 5 runs of 20 s | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| Successful calls per second, median (range) | 1.18 (0.35 to 11.1) | 571 (544 to 582) | 0.75 (0.38 to 1.37) | 385 (382 to 395) |
| Calls: successful, `BUSY` | 399, 143 | 56,926, 0 | 95, 152 | 38,760, 0 |
| Calls without an audit row | 134 | 0 | 93 | 0 |
| Latency of all calls, median | 171 ms | 22 ms | 10,267 ms | 33 ms |
| Latency of all calls, p99 (range of the runs) | 15.6 s (10.5 to 18.4) | 0.15 s (0.14 to 0.16) | 19.8 s (10.8 to 21.1) | 0.15 s (0.15 to 0.15) |
| Slowest call | 18.4 s | 0.20 s | 21.1 s | 0.21 s |

**There is no single factor for the throughput.** Before, it depended on how often someone asked for a long list, so the best direct run was 32 times the worst.

| Races, 5 runs, seconds (range) | Before, direct | After, direct | Before, HTTP | After, HTTP |
| --- | --- | --- | --- | --- |
| 100 approvals of one any-of task | 3.31 to 3.42 | 0.10 to 0.20 | 7.59 to 8.18, 12 `BUSY` | 0.27 to 0.31, 0 `BUSY` |
| 50 starts with one `idempotency_key` | 2.05 to 2.16 | 0.04 to 0.04 | 1.52 to 1.93 | 0.07 to 0.36 |
| 16 publishes of one draft | 0.12 to 0.20 | 0.02 to 0.02 | 0.45 to 0.60 | 0.04 to 0.07 |

Every race had exactly one winner before and after, in the answers and in the database.

## What limits each number now

From the profiles in `limits` of [after-1.6.json](after-1.6.json), and from a sample of the server process. A profiler slows the work down, so these shares come from separate runs.

- **The pending lists:** 57% and 68% is inside SQLite. Most of that is the first query, which goes through the 5,640 pending tasks of all people. It grows with what is pending, and no longer with the history of a person.
- **`search_requests` as an admin:** 83% is inside SQLite, which reads the text of all requests. It grows with their number.
- **`search_requests` as an applicant, `get_audit_log` and `get_instance`:** 9% to 20% is inside SQLite. The rest is Python, spread over many functions.
- **16 clients, direct:** some call holds the write lock 79% to 80% of the time, because every call writes an audit row. Callers spend 51% to 56% of their time waiting for it. The longest wait was 48 to 65 ms.
- **16 clients, HTTP:** Python. In a sample of 5 seconds (`sample` of macOS on the process of `serve-http`), the threads of the server ran Python code for 86% of the time of one core, and Python lets only one thread do that at a time. The thread that serves the network waited for its turn 40% of the time. So a second process would probably help more than another index. Nobody tried it.
- **The p99 in the mixed load:** the slowest tool is `search_requests`, at 0.17 s in both modes. For a finance approver, SQLite looks up each of the 63,000 requests that this person can see, which takes 85 ms alone.
- **The races:** not profiled. The callers need the write lock one after the other, so the time should be the number of callers times one transaction. 100 approvals in 0.10 to 0.20 s fit that.

## What stays unproven

- **Other machines.** Everything ran on one laptop. On macOS, `fsync` does not wait until the disk has the data. On a Linux server it does, so a write can take longer there. Nobody measured that.
- **A real mix.** The share of reads and the roles of the 16 clients are assumptions. In the last run, approvers ran out of tasks, so 1,600 direct and 543 HTTP calls were look-ups that should have been approvals.
- **A database that grew by itself.** The rows of a seeded request lie next to each other in the file. The file also fits into memory.
- **Long runs.** Each run took 20 seconds. Nobody watched the memory or the write-ahead log over hours.
- **Many servers on one file.** The queue for writers works inside one process. Two processes were tried, with one of them under full load, and the other one waited 134 ms at most. Five busy ones were not tried.
- **Real agents under load.** The clients are scripts. They call tools, but no language model reads the answers.
- **PostgreSQL.** The server did not run on it then. It does now, see [postgres.md](postgres.md), and [phase4.md](phase4.md) has its load tests.

## How to repeat it

You need [uv](https://docs.astral.sh/uv/), git and more than 5 GB of free disk space, because the tool refuses to use more than a tenth of it. Leave the machine alone meanwhile. Each dataset goes into the temp directory and is deleted at the end.

```sh
# After, in this checkout. About 7 minutes.
uv sync
uv run python -m bench.baseline --out after.json

# Before. About a quarter of an hour.
git clone . /tmp/flowforge-before
cd /tmp/flowforge-before
git checkout 2ce1a8d
uv sync
uv run python -m bench.baseline --out before.json
```

Commit `2ce1a8d` has the first load tests and the product code of `9d98d7a`. The report lists the command of each part under `commands_of_the_parts`. [README.md](README.md) has the numbers after each unit, and what each change cost.
