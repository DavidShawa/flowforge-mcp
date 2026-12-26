# Phase 4: many writers on PostgreSQL

The server was measured on PostgreSQL 16 and on SQLite on the same day, with 100,000 requests and 1,000,000 audit rows.

- **Conflicts are decided correctly.** 200 people approved one task at the same moment, 20 times. Each time one succeeded and 199 got `INVALID_STATE`, with no `BUSY` and no `INTERNAL_ERROR`. No other load ran on purpose.
- **One server is slower on PostgreSQL in this setup.** With 16 clients that mostly read, it gave 192 answers per second, and 312 on SQLite.
- **Several servers that mostly write do better on PostgreSQL.** With 8 servers it gave 531 per second and no `BUSY`. SQLite gave 468, refused 45 calls with `BUSY`, and its p99 was 2.5 s and not 0.2 s. The gain in throughput is small, 6% to 47% within a round.
- **It had a limit.** With 300 people at once on 8 servers, up to 52 of them got `BUSY`. On a busy machine 200 on 5 servers were enough. The cause is [removed since](#since-then), and the race of 300 has not been repeated.

> **The two databases did not run on equal terms.** SQLite runs inside the server process, with all 12 cores of the Mac. PostgreSQL ran in a Linux virtual machine with 6 cores and 8 GB on the same Mac, and every statement went through a forwarded port. So a difference belongs to this setup. It does not say which database is faster.

- **Reports:** [phase4_pg.json](phase4_pg.json) and [phase4_sqlite.json](phase4_sqlite.json) (everything that phase 1 measured), [phase4_races.json](phase4_races.json), [phase4_lock_queue.json](phase4_lock_queue.json) (later), [phase4_writes.json](phase4_writes.json) and [phase4_repeats.json](phase4_repeats.json). 26 December 2026.
- **Code:** all but [phase4_lock_queue.json](phase4_lock_queue.json) were measured at commit `3f19c11`, which each report names as `last_commit_that_changed_the_product`. The product has changed since.
- **What is in no report** is marked with *seen once*: somebody read it off a screen, and no file here has it.
- **Machine:** Apple M6 with 12 cores and 16 GB, macOS (Darwin 27.3.0), Python 3.11.17, SQLite 3.53.1. Clients, servers and the virtual machine share it.
- **PostgreSQL:** 16.16 in Docker, `shared_buffers` 1 GB, `max_connections` 400, `fsync` and `synchronous_commit` on, the rest as delivered. An empty statement takes 0.19 ms there and back.
- **Dataset:** one seeded file, copied with `flowforge copy-to-postgres` and then vacuumed. Each experiment began with a fresh copy.

## The races

Real MCP clients over HTTP. Everyone has a confirmation token before the race starts. Ten runs each.

| Seconds until the last answer (range) | PostgreSQL, 1 server | PostgreSQL, 5 servers | SQLite, 1 server |
| --- | --- | --- | --- |
| 200 approvals of one any-of task | 3.68 to 3.88 | 2.23 to 5.31 | 0.63 to 0.76 |
| 100 starts with one `idempotency_key` | 0.84 to 0.98 | 0.97 to 1.47 | 0.15 to 0.72 |
| 16 publishes of one draft | 0.15 to 0.17 | 0.19 to 0.26 | 0.04 to 0.06 |

- **Every run of these had the outcome that it should have.** 200 approvals: 1 success, 199 `INVALID_STATE`, and the stored request has one approver, who is the one in the audit log. 100 starts: all succeed, one request and one key are stored, and 99 answers say that they are a replay.
- **Five servers** are there because one server works on 40 calls at a time and lets the rest wait. With five, all 200 wait inside the database.

**300 callers on eight servers miss it.** There was one approval in every run, but some callers got `BUSY`, which says that nothing was changed and to try again:

| Run | Success | `INVALID_STATE` | `BUSY` | Seconds |
| --- | --- | --- | --- | --- |
| 1 | 1 | 299 | 0 | 3.65 |
| 2 | 1 | 299 | 0 | 5.31 |
| 3 | 1 | 292 | 7 | 8.45 |
| 4 | 1 | 247 | 52 | 7.95 |
| 5 | 1 | 249 | 50 | 8.12 |

The callers take the lock of the request one after the other, also those who only learn that they are too late. A call gives up after 5 s of waiting. 200 callers on five servers needed up to 5.3 s, so 200 is close to the limit.

### Since then

That limit was the fault of the server. Each approval took the lock of the request twice, for a rehearsal and to write. The winner had to wait until nearly all others had rehearsed, and those then queued again, only to learn that they were too late. Since commit `4aa29b4` a rehearsal takes no lock, and whoever waits looks every 250 ms whether the task is already decided.

[phase4_lock_queue.json](phase4_lock_queue.json) has the 200 approvals before and after. In the busy runs, twelve processes that only compute ran beside the race, one for each core.

| 200 approvals of one task | Seconds of each run | `BUSY` of each run |
| --- | --- | --- |
| PostgreSQL, 5 servers, before, quiet | 2.25, 4.51, 4.58, 4.49 | 0, 0, 0, 0 |
| PostgreSQL, 5 servers, before, busy | 4.03, 8.16, 8.07 | 0, 43, 39 |
| PostgreSQL, 5 servers, after, quiet | 0.72, 0.80, 0.92 | 0, 0, 0 |
| PostgreSQL, 5 servers, after, busy | 1.36, 1.45, 1.59 | 0, 0, 0 |
| SQLite, 1 server, after, quiet | 0.56 to 0.71 in ten runs | 0 in each |
| SQLite, 1 server, after, busy | 1.11 to 1.43 in ten runs | 0 in each |

Each run had one approval, and each stored request has one approver. The busy runs after the change also had 100 starts with one key, which took 2.33 to 2.46 s. They still go one after the other.

**This is less than it should be.** There are three runs on PostgreSQL and not ten, from before the change was committed, and none with one server or with 300 callers. Then the PostgreSQL server was gone. All other numbers in this document are from before the change.

## The load of phase 1

The same script as for [after-1.6.json](after-1.6.json): 16 clients, 80% look-ups, 5 runs of 20 s, one server.

| Over HTTP | SQLite | PostgreSQL |
| --- | --- | --- |
| Successful calls per second, median (range) | 312 (278 to 355) | 192 (183 to 207) |
| The same, repeated in the opposite order | 350 (305 to 352) | 201 (196 to 206) |
| Calls: successful, refused | 32,021, 0 | 19,499, 0 |
| Latency of all calls, median | 41 ms | 66 ms |
| Latency of all calls, p99 (range of the runs) | 163 ms (151 to 180) | 305 ms (284 to 314) |
| Slowest call | 266 ms | 443 ms |

SQLite gave 385 (382 to 395) on 25 December. The code has changed since then, and other programs were running. Nobody has looked for the reason.

| One client over HTTP, median (range of the runs) | SQLite | PostgreSQL |
| --- | --- | --- |
| `list_pending_approvals`, finance approver | 7.1 ms (6.8 to 7.2) | 17.9 ms (17.9 to 18.8) |
| `list_pending_approvals`, department manager | 6.2 ms (6.2 to 6.2) | 14.8 ms (14.5 to 14.9) |
| `search_requests` with text, admin | 10.5 ms (10.4 to 10.6) | 19.9 ms (19.6 to 20.0) |
| `search_requests` with text, applicant | 2.6 ms (2.6 to 2.6) | 19.4 ms (19.1 to 19.8) |
| `get_audit_log` of one request | 3.2 ms (3.1 to 3.4) | 11.6 ms (11.3 to 11.8) |
| `get_instance` | 2.2 ms (2.2 to 2.2) | 11.2 ms (11.0 to 11.6) |

## Mostly writes, and several servers

`bench/writes.py`: 64 clients in 8 processes, 80% of the calls start a request and 20% are look-ups, all on one database. Nobody shares a request. Runs take 10 s, and the two databases take turns. The table is over two sets of five rounds.

| Servers | Database | Successful calls per second, median (range) | `BUSY` | p99, median of the runs (range) | Slowest call |
| --- | --- | --- | --- | --- | --- |
| 1 | SQLite | 454 (325 to 465) | 0 of 43,346 | 0.19 s (0.17 to 0.28) | 0.34 s |
| 1 | PostgreSQL | 232 (166 to 234) | 0 of 22,348 | 0.39 s (0.37 to 0.58) | 0.71 s |
| 4 | SQLite | 480 (270 to 496) | 39 of 45,544 | 2.5 s (1.9 to 4.4) | 6.1 s |
| 4 | PostgreSQL | 518 (364 to 528) | 0 of 50,132 | 0.22 s (0.20 to 0.36) | 0.59 s |
| 8 | SQLite | 468 (361 to 494) | 45 of 46,880 | 2.5 s (2.1 to 3.1) | 5.9 s |
| 8 | PostgreSQL | 531 (486 to 546) | 0 of 53,100 | 0.22 s (0.20 to 0.26) | 0.49 s |

More servers do not help SQLite, and more than double the throughput of PostgreSQL. With 4 and with 8 servers, PostgreSQL was ahead in each of the ten rounds. An SQLite file with one server is still ahead of PostgreSQL with one, and close to PostgreSQL with eight.

**Both sets were disturbed.** Another program used the same PostgreSQL server during the first, and other programs were busy in the fourth round of the second (*seen once*). That is probably where the low ends of the ranges come from. The ranking was the same in both sets.

## What limits each number

`limits` in the two reports, `in_a_separate_run_that_was_watched` in [phase4_writes.json](phase4_writes.json), and the processor time of the virtual machine, which was read every two seconds by hand (*seen once*).

- **One server on PostgreSQL:** Python, in the one server process. It used 1.3 cores, and Python runs one thread at a time. On average 10 of 16 connections, and in the write-heavy load 33 of 42, were in a transaction and waited for the next statement of the server. PostgreSQL worked on 1 to 2 at a time, and its virtual machine was about 40% busy in the load of phase 1 (*seen once*).
- **Why that is slower than SQLite:** a look-up sends 11 to 13 statements, and each one is a round trip and work for the driver. `get_instance` spends 72% of its time waiting for PostgreSQL. On SQLite, 13% of it is inside the database.
- **Four and eight servers on PostgreSQL:** the processors. About 7 connections wanted one of the 6 cores of the virtual machine. It was 80% to 83% busy at its highest, and the Mac itself had moments without any idle time (both *seen once*). From 4 to 8 servers the throughput hardly grew, and each server used half a core and not a whole one. Writing the log of PostgreSQL to disk was a small part: 1 to 2 connections waited for it.
- **Several servers on SQLite:** the one write lock. All servers together used 1.2 cores however many there were. The `BUSY` answers and the long p99 come from there too: inside one server the writers queue in order, and between servers nobody keeps an order.
- **One server on SQLite:** Python and the write lock together. In the direct mode, some call holds the lock 84% of the time.
- **The approvals of one task**, before the change: the lock of that request. The callers pass one at a time, so the time is the number of callers times one transaction, about 19 ms on one server. This is inferred from the times.
- **The clients** did not limit anything: 0.3 to 0.4 of a core for the 16, and 0.16 of a core at most for each process of the 64.

Two look-ups read more on PostgreSQL than they need to. Neither is changed here:

- **An applicant who searches for a text** makes PostgreSQL read all requests and all texts, which takes 18 ms (`limits` in the report). SQLite starts from the requests of that person.
- **The reminders of a request** are found by reading the whole table of 28,123 reminders, in 1 to 1.6 ms (*seen once*, in a plan). That happens in calls that return a request, and grows with the table.

So PostgreSQL is not tuned as far as it could be, which is one more reason not to take the table as a verdict. One setting was tried: `plan_cache_mode = force_custom_plan` changed neither the load nor the race (*seen once*).

The first race after the servers start took half as long as the next ones, 2.2 s and not 4.6 s with five servers. In that race only 17 rehearsals came before the approval that won, and in the others nearly all (*seen once*).

## After the load

`flowforge verify --sample 5000` replays requests from the audit log and compares them with what is stored. Its answers were *seen once*.

| Database, after | Matched | Mismatched | Unverifiable |
| --- | --- | --- | --- |
| The write-heavy load, first set | 5,000 | 0 | 0 |
| The write-heavy load, second set | 5,000 | 0 | 0 |
| The repeated load of phase 1 | 5,000 | 0 | 0 |
| The load of phase 1 with its races | 2,947 | 0 | 2,053 |
| The races | 2,749 | 0 | 2,251 |

The last two have fewer matches because the races add up to 300 people to IT. A request that chose its approvers before that cannot be replayed with the company of today.

## What stays unproven

- **PostgreSQL on hardware of its own.** Nobody has measured it without the virtual machine, the forwarded port and the clients on the same cores.
- **What a quiet machine gives.** Other programs were running all the time. See the ranges.
- **Durability.** On macOS, `fsync` does not wait for the disk. Whether the virtual disk passes it on was not checked. So neither side shows what safe commits cost.
- **More than 8 servers, more than 64 clients in the load, and runs longer than 20 s.**
- **A real mix.** The shares and the roles are assumptions, and the write-heavy load has no approvals.
- **Real agents under load.** The clients are scripts.

## How to repeat it

You need a PostgreSQL 16 with `max_connections` of at least 400 and an empty database for each part. Leave the machine alone meanwhile. The tools write to both databases. Parts of the reports have the exact commands.

```sh
uv run python -m bench.seed --scale 1 --keep --dir DIR
uv run flowforge copy-to-postgres --from DIR/flowforge.db --to URL

uv run python -m bench.race --mode http --dataset DIR --keep --url URL --approvals 200 --starts 100 --runs 10 --servers 5
uv run python -m bench.baseline --dataset DIR --keep --url URL --vm-cores 6 --vm-memory-gb 8 --out pg.json
uv run python -m bench.baseline --dataset DIR --keep --out sqlite.json
uv run python -m bench.writes --dataset DIR --url URL --vm-cores 6 --vm-memory-gb 8 > writes.json
FLOWFORGE_DATABASE_URL=URL uv run flowforge verify --sample 5000
```
