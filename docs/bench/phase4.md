# Phase 4: many writers on PostgreSQL

The server was measured on PostgreSQL 16 and on SQLite on the same day, with 100,000 requests and 1,000,000 audit rows.

- **Conflicts are decided correctly.** 200 people approved one task at the same moment, 40 times, and 300 people 10 times. Each time one succeeded and all others got `INVALID_STATE`, with no `BUSY` and no `INTERNAL_ERROR`, also when the machine was busy.
- **One server is slower on PostgreSQL in this setup.** With 16 clients that mostly read, it gave 202 answers per second, and 337 on SQLite.
- **Several servers that mostly write are about level.** With 8 servers PostgreSQL gave 494 per second and SQLite 470, and neither was ahead in every round. But PostgreSQL refused no call. SQLite refused 57 with `BUSY`, and its p99 was 2.5 s and not 0.24 s.

> **The two databases did not run on equal terms.** SQLite runs inside the server process, with all 12 cores of the Mac. PostgreSQL ran in a Linux virtual machine with 6 cores and 8 GB on the same Mac, and every statement went through a forwarded port. So a difference belongs to this setup. It does not say which database is faster.

- **Reports:** [phase4_pg.json](phase4_pg.json) and [phase4_sqlite.json](phase4_sqlite.json) (everything that phase 1 measured), [phase4_races.json](phase4_races.json) and [phase4_races_busy.json](phase4_races_busy.json), [phase4_writes.json](phase4_writes.json), [phase4_repeats.json](phase4_repeats.json), [phase4_look_ups.txt](phase4_look_ups.txt) and [phase4_lock_queue.json](phase4_lock_queue.json) (earlier). 26 December 2026.
- **Code:** all but [phase4_lock_queue.json](phase4_lock_queue.json) were measured at commit `ad172c9`, which each JSON report names as `last_commit_that_changed_the_product`, except [phase4_repeats.json](phase4_repeats.json), which holds only the numbers. After that only words of the web page changed. The first reports, of commit `3f19c11`, are in git at `5578cfe`.
- **What is in no report** is marked with *seen once*: somebody read it off a screen, and no file here has it.
- **Machine:** Apple M6 with 12 cores and 16 GB, macOS (Darwin 27.3.0), Python 3.11.17, SQLite 3.53.1. Clients, servers and the virtual machine share it.
- **PostgreSQL:** 16.16 in Docker, `shared_buffers` 1 GB, `max_connections` 400, `fsync` and `synchronous_commit` on, the rest as delivered. An empty statement takes 0.19 ms there and back.
- **Dataset:** one seeded file, copied with `flowforge copy-to-postgres` and then vacuumed. The races, the load of phase 1 and each set of the write-heavy load began with a fresh copy. The repeats did not.
- **Not quite quiet:** a developer tool that was open on the Mac used up to half a core (*seen once*).

## The races

Real MCP clients over HTTP. Everyone has a confirmation token before the race starts. There are ten runs of each, and five of those with 300 callers. In the busy runs, twelve processes that only compute ran beside the race, one for each core.

| Seconds until the last answer (range) | PostgreSQL, 1 server | PostgreSQL, 5 servers | PostgreSQL, 8 servers | SQLite, 1 server |
| --- | --- | --- | --- | --- |
| 200 approvals of one any-of task, quiet | 1.29 to 1.75 | 1.02 to 1.42 | | 0.86 to 1.08 |
| the same, busy | 1.67 to 2.35 | 1.55 to 4.11 | | 1.38 to 1.90 |
| 300 approvals of one any-of task, quiet | | | 1.14 to 2.27 | |
| the same, busy | | | 2.34 to 3.30 | |
| 100 starts with one `idempotency_key`, quiet | 0.78 to 1.14 | 0.97 to 2.02 | 1.97 to 3.10 | 0.25 to 0.92 |
| the same, busy | 1.93 to 2.26 | 2.74 to 4.27 | 2.88 to 3.39 | 0.38 to 1.66 |
| 16 publishes of one draft, quiet | 0.08 to 0.11 | 0.08 to 0.19 | 0.12 to 0.21 | 0.05 to 0.09 |
| the same, busy | 0.17 to 0.32 | 0.19 to 0.27 | 0.19 to 0.28 | 0.09 to 0.10 |
| Load average, quiet and busy | 4.6, 25.4 | 5.1, 27.1 | 6.4, 22.2 | 6.0, 26.7 |

- **Every run had the outcome that it should have.** Approvals: 1 success, everybody else `INVALID_STATE`, and the stored request has one approver, who is the one in the audit log. 100 starts: all succeed, one request and one key are stored, and 99 answers say that they are a replay. 16 publishes: one new version. No call got `BUSY` or `INTERNAL_ERROR`.
- **Several servers** are there because one server works on 40 calls at a time and lets the rest wait. With five, all 200 wait inside the database.
- **The starts are now the closest to the limit.** A call gives up after 5 s of waiting for a lock. Callers with the same `idempotency_key` still take its lock one after the other, and the slowest of 100 was answered after 4.27 s on five busy servers. With more of them, or on a slower machine, some would get `BUSY`. Then nothing was changed, and the same call can be sent again.
- **The slowest race of approvals** took 4.11 s, and the other nine beside it at most 2.75 s. Nobody has looked for the reason.

### Before the change of the lock queue

Until commit `4aa29b4`, 300 approvals on eight servers left up to 52 callers with `BUSY`, and so did 200 on five servers when the machine was busy, with up to 43. Each approval took the lock of the request twice, for a rehearsal and to write. The winner had to wait until nearly all others had rehearsed, and those then queued again, only to learn that they were too late. Now a rehearsal takes no lock, and whoever waits looks every 250 ms whether the task is already decided.

| 200 approvals, PostgreSQL, 5 servers | Seconds of each run | `BUSY` of each run |
| --- | --- | --- |
| Before, quiet | 2.25, 4.51, 4.58, 4.49 | 0, 0, 0, 0 |
| Before, busy | 4.03, 8.16, 8.07 | 0, 43, 39 |

These runs are in [phase4_lock_queue.json](phase4_lock_queue.json), with the first few after the change. The report with the 300 is `git show 5578cfe:docs/bench/phase4_races.json`.

## The load of phase 1

The same script as for [after-1.6.json](after-1.6.json): 16 clients, 80% look-ups, 5 runs of 20 s, one server.

| Over HTTP | SQLite | PostgreSQL |
| --- | --- | --- |
| Successful calls per second, median (range) | 337 (311 to 344) | 202 (201 to 206) |
| The same, repeated in the opposite order | 298 (295 to 304) | 193 (187 to 196) |
| Calls: successful, refused | 33,326, 0 | 20,332, 0 |
| Latency of all calls, median | 41 ms | 66 ms |
| Latency of all calls, p99 (range of the runs) | 167 ms (162 to 173) | 237 ms (235 to 240) |
| Slowest call | 270 ms | 336 ms |

The repeats ran on the databases that the first write-heavy set had left, with about 50,000 more requests.

| One client over HTTP, median (range of the runs) | SQLite | PostgreSQL |
| --- | --- | --- |
| `list_pending_approvals`, finance approver | 7.4 ms (7.1 to 7.5) | 20.5 ms (19.8 to 25.3) |
| `list_pending_approvals`, department manager | 6.4 ms (6.3 to 6.7) | 17.2 ms (16.5 to 17.9) |
| `search_requests` with text, admin | 11.1 ms (11.0 to 11.1) | 23.4 ms (22.8 to 23.9) |
| `search_requests` with text, applicant | 2.8 ms (2.8 to 2.8) | 12.6 ms (12.3 to 12.9) |
| `get_audit_log` of one request | 3.3 ms (3.2 to 3.5) | 13.7 ms (13.5 to 15.2) |
| `get_instance` | 2.2 ms (2.2 to 2.3) | 12.8 ms (12.3 to 14.1) |

Most of the times on PostgreSQL are 14% to 18% higher than in the first report of that day. That is the machine and not the code: when the code of `5578cfe` and that of `ad172c9` took turns an hour later, the newer one was faster in all six, see [Two look-ups that read too much](#two-look-ups-that-read-too-much).

## Mostly writes, and several servers

`bench/writes.py`: 64 clients in 8 processes, 80% of the calls start a request and 20% are look-ups, all on one database. Nobody shares a request. Runs take 10 s, and the two databases take turns. The table is over two sets of five rounds.

| Servers | Database | Successful calls per second, median (range) | `BUSY` | p99, median of the runs (range) | Slowest call |
| --- | --- | --- | --- | --- | --- |
| 1 | SQLite | 435 (366 to 448) | 0 of 42,534 | 0.20 s (0.19 to 0.30) | 0.33 s |
| 1 | PostgreSQL | 217 (166 to 222) | 0 of 21,171 | 0.42 s (0.40 to 0.59) | 0.71 s |
| 4 | SQLite | 470 (387 to 480) | 4 of 46,531 | 2.3 s (2.0 to 3.0) | 7.6 s |
| 4 | PostgreSQL | 470 (440 to 499) | 0 of 47,659 | 0.24 s (0.22 to 0.29) | 0.52 s |
| 8 | SQLite | 470 (346 to 482) | 57 of 46,841 | 2.5 s (2.1 to 2.9) | 7.3 s |
| 8 | PostgreSQL | 494 (421 to 510) | 0 of 48,539 | 0.24 s (0.21 to 0.32) | 0.51 s |

More servers do not help SQLite much, and more than double the throughput of PostgreSQL. With one server, SQLite was ahead in each of the ten rounds. With 4 and with 8 servers, PostgreSQL was ahead in most rounds and behind in some, mostly by a few percent. That is within the noise, so the two are about level.

**The first set was disturbed**, and its rates are lower and spread wider than those of the second. In the reports of commit `3f19c11`, PostgreSQL was ahead by 8% with 4 servers and by 13% with 8, and in every round. Nobody has looked for the reason why the lead is smaller now.

## What limits each number

`limits` in the two reports, `in_a_separate_run_that_was_watched` in [phase4_writes.json](phase4_writes.json), and the processor time of the virtual machine, which was read every two seconds by hand (*seen once*, with the code of `3f19c11`).

- **One server on PostgreSQL:** Python, in the one server process. It used 1.2 to 1.3 cores, and Python runs one thread at a time. On average 10 of 17 connections, and in the write-heavy load 33 of 41, were in a transaction and waited for the next statement of the server. PostgreSQL worked on 1 to 2 at a time, and its virtual machine was about 40% busy in the load of phase 1 (*seen once*).
- **Why that is slower than SQLite:** a look-up sends 11 to 13 statements, and each one is a round trip and work for the driver. `get_instance` spends 67% of its time waiting for PostgreSQL. On SQLite, 13% of it is inside the database.
- **Four and eight servers on PostgreSQL:** the processors. About 6 connections wanted one of the 6 cores of the virtual machine. It was 80% to 83% busy at its highest, and the Mac itself had moments without any idle time (both *seen once*). From 4 to 8 servers the throughput hardly grew, and each server used half a core and not a whole one. Writing the log of PostgreSQL to disk was a small part: 1 to 2 connections waited for it.
- **Several servers on SQLite:** the one write lock. All servers together used about 1.2 cores however many there were. The `BUSY` answers and the long p99 come from there too: inside one server the writers queue in order, and between servers nobody keeps an order.
- **One server on SQLite:** Python and the write lock together. In the direct mode, some call holds the lock 82% of the time.
- **The approvals of one task:** no longer the lock of that request. Whoever is too late is refused at the next look, 250 ms later at most. What is left is one server that works on 40 calls at a time, and 200 to 300 refusals that each write an audit row. This is inferred.
- **The starts with one key:** the lock of that key. The callers pass one at a time, so the time is the number of callers times one transaction. This is inferred.
- **The clients** did not limit anything: 0.3 to 0.4 of a core for the 16, and 0.16 of a core at most for each process of the 64.

One setting was tried: `plan_cache_mode = force_custom_plan` changed neither the load nor the race (*seen once*, with the code of `3f19c11`).

### Two look-ups that read too much

PostgreSQL read every request and every text when an applicant searched for a text, and the whole table of reminders when a request was loaded. Since commit `ad172c9` it starts from the requests of that person, and looks for the reminders in their index. Both versions gave the same answers.

| Median, PostgreSQL | Before | After |
| --- | --- | --- |
| An applicant searches for a text, inside the store | 9.1 to 11.7 ms | 0.7 to 0.9 ms |
| The same over HTTP | 20.8 to 20.9 ms | 10.2 to 10.4 ms |
| `get_instance` over HTTP | 11.4 to 11.5 ms | 10.1 to 10.4 ms |
| `get_comment_context`, without HTTP | 179 to 186 ms | 136 to 138 ms |

A search by someone who may see 40,000 requests or more takes 30 to 50 ms inside the store, as before. [phase4_look_ups.txt](phase4_look_ups.txt) has all of it, with the plans.

## After the load

`flowforge verify --sample 5000` replays requests from the audit log and compares them with what is stored. Its answers were *seen once*.

| Database, after | Matched | Mismatched | Unverifiable |
| --- | --- | --- | --- |
| The write-heavy load, first set, and the repeated load of phase 1 | 5,000 | 0 | 0 |
| The write-heavy load, second set | 5,000 | 0 | 0 |
| The load of phase 1 with its races | 2,859 | 0 | 2,141 |
| The races, quiet and busy | 2,822 | 0 | 2,178 |

The last two have fewer matches because the races add up to 300 people to IT. A request that chose its approvers before that cannot be replayed with the company of today.

## What stays unproven

- **PostgreSQL on hardware of its own.** Nobody has measured it without the virtual machine, the forwarded port and the clients on the same cores.
- **What a quiet machine gives.** Other programs were running. See the ranges.
- **Durability.** On macOS, `fsync` does not wait for the disk. Whether the virtual disk passes it on was not checked. So neither side shows what safe commits cost.
- **More than 8 servers, more than 64 clients in the load, and runs longer than 20 s.**
- **A real mix.** The shares and the roles are assumptions, and the write-heavy load has no approvals.
- **Real agents under load.** The clients are scripts.

## How to repeat it

You need a PostgreSQL 16 with `max_connections` of at least 400 and an empty database for each part. Leave the machine alone meanwhile. The tools write to both databases. Parts of the reports have the exact commands.

```sh
uv run python -m bench.seed --scale 1 --keep --dir DIR
uv run flowforge copy-to-postgres --from DIR/flowforge.db --to URL

uv run python -m bench.race --mode http --dataset DIR --keep --url URL --approvals 200 --starts 100 --runs 10 --servers 5   # and with --busy 12
uv run python -m bench.baseline --dataset DIR --keep --url URL --vm-cores 6 --vm-memory-gb 8 --out pg.json
uv run python -m bench.baseline --dataset DIR --keep --out sqlite.json
uv run python -m bench.writes --dataset DIR --url URL --vm-cores 6 --vm-memory-gb 8 > writes.json
FLOWFORGE_DATABASE_URL=URL uv run flowforge verify --sample 5000
```
