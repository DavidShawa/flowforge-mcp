# SQLite and PostgreSQL

The server runs on an SQLite file, or on PostgreSQL 16 when `FLOWFORGE_DATABASE_URL` names a database. This page lists what did not port by itself, what became of it, and what is still open. What differs between the two is in `store/backends.py`.

"Tested" means that a test shows it on PostgreSQL: `pytest --postgres`, or `scripts/check` with `FLOWFORGE_TEST_POSTGRES_URL`. "Read" means that it comes from reading the code, and nobody ran it.

## Locking

SQLite lets one transaction write at a time. PostgreSQL has many, so every change locks what it is about to read. The order is always the idempotency key, then the process, then the request.

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| `Store.write()` and `Store.preview()` | `BEGIN IMMEDIATE` is a syntax error. | A write is `READ COMMITTED` and takes row locks. A read is `REPEATABLE READ` and read-only, so it sees one state. | Tested |
| Every tool that changes a request | Two transactions both read a task as `pending` and both approve it. | It locks the row of the request before its first read. The second approval gets `INVALID_STATE`. Changes of other requests do not wait. | Tested |
| `start_process_instance` with an `idempotency_key` | There is no row to lock yet. | An advisory lock on the user and the key. A hundred starts with one key make one request and 99 replays. | Tested, 40 at a time |
| `publish_process` and the drafts | Two could change one draft. | They lock the row of the process. The lock is `FOR NO KEY UPDATE`, so it does not hold up those who start a request. | Tested |
| Refresh tokens | The code looked first and marked then. | One `UPDATE` with a condition, on both databases. | Tested |
| Other writes of sign-in | They depend on rows that another could be adding. | One advisory lock for all of them, because they are rare. | Tested |
| `claim_delivery()` | Two delivery workers claimed one row, and the message went out twice. | It locks the row with `FOR UPDATE SKIP LOCKED`, so each worker gets another row and none waits. | Tested, 40 at a time |
| `BUSY` | The error codes were those of SQLite, and PostgreSQL waits without a limit. | `lock_timeout` is five seconds, as for SQLite. A timeout, a deadlock and a serialization failure all become `BUSY`. | Tested, except the serialization failure |
| `_Turns` | It lets one writer of a process in at a time. | Only SQLite uses it. | Tested |

## Ids

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| `next_instance_id()` | Two transactions got the same id. | A sequence. A start that is rolled back leaves a gap, which SQLite never does. | Tested |
| Copied rows | The sequences still began at 1. | Each start of a server moves them past the highest id. | Tested |
| Order of `audit_log` | Ids are given at the insert, not at the commit. A reader that asks for the rows after the last one it saw can miss a row that commits late. | **Partly open.** For a minute, the load view looks again for each id that it has skipped. The feed of the live page and the subscriptions still miss such a row. | The load view is tested, the rest was seen before the port |
| Number of audit rows in the load view | It is the highest id, and a transaction that rolls back uses one up. | The page says "at most". A count would read the whole log. | Tested |

## SQL

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| `json_group_array`, `json_object`, `json_array`, `json_each`, `instr` | They do not exist, or mean something else. | `backends.py` has an expression for each use, with one form for each database. An empty list stays `[]`, and the driver gets a text. | Tested |
| `save_text()` | It used the `insert` of the SQLite dialect. | `upsert()` takes the one of the database. | Tested |
| `recent_decisions()` | 214 ms and not 26 ms with 1,000,000 audit rows. | **Partly open.** It reads in batches now, which gives 184 ms. The driver was not the main reason. PostgreSQL collects all requests that the viewer may see, joins them with the whole log and sorts 109,476 rows. SQLite reads the log from its end and stops. | Seen in the plan |
| The trigger in `store/texts.py` | The syntax is refused. | Only SQLite has it. No older code ever wrote to PostgreSQL. | Tested |
| `PRAGMA foreign_keys`, `PRAGMA journal_mode` | They do not exist. | Not needed. PostgreSQL always checks foreign keys. | Tested |
| `Store.watch()` | `PRAGMA data_version` does not exist. | **For now**, it compares `pg_current_snapshot()` four times a second. That never misses a commit, but a commit in any other database of the server also counts, and costs one needless read. `LISTEN` and `NOTIFY` would end that. | Tested |

## Schema and types

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| Foreign keys that form a cycle | Three were left out without an error. | They are there, and are checked at the commit. | Tested |
| Partial indexes | Four of five were built over all rows. | Partial on both. | Tested |
| Index on the target of an audit row | A caller can type a target of any length, and a B-tree refuses more than 2,704 bytes. | A hash index, and for tasks an index on the first 500 characters. | Tested |
| `unindexed()` | It hides a column from the planner, because SQLite has no statistics. | On PostgreSQL it does nothing. | Read |
| JSON columns | `json` has no `=` and no `DISTINCT`. `jsonb` has both but forgets the order of the keys. | They stay `json`. The code uses neither. | Tested |
| `audit_log.id` and other row numbers | 32 bits. | `bigint`. | Read |
| Text with a NUL character | It is refused. | It is stored as U+FFFF and comes back as NUL. A text that already has a U+FFFF comes back with a NUL there. | Tested |
| Times | Nothing. | A column with a time zone. | Tested |
| Order of texts | `en_US.utf8` sorts `a B ita it_b`, and SQLite sorts `B a it_b ita`. | All text columns have the collation `C`, whatever the database has. That also makes the range over the task ids of a request safe. | Tested |

## Start and upgrade

- **Five servers that start at once.** `CREATE TABLE IF NOT EXISTS` is not safe when several transactions run it together, and 40 of 50 starts failed. An advisory lock keeps them apart now. This is tested.
- **`flowforge reset`** waits until nobody reads or writes, and gives up after five seconds. Then it can be run again. This is tested.
- **New indexes on a database in use.** `CREATE INDEX` blocks every write to its table until it is done. This is open, and it is read, not seen.
- **Moving the data.** There is no tool for it. `bench/postgres.py` copies table by table, but it resets the database first.
- **Connections.** A server runs up to 40 calls at once, and each has its own connection, which stays open. PostgreSQL allows 100 in total at first. When none is left, a call ends in `INTERNAL_ERROR` and not in `BUSY`, because the driver gives no code for it. This is open. The error was seen, the number is read.
- **The checks of this project.** `tests/stored_schema.json` and `tests/test_query_plans.py` are only about SQLite. Nothing watches the plans of PostgreSQL.

- **A connection that PostgreSQL closes.** A delivery worker tries again when the database is busy, but not when its connection is gone. When that happens between the send and the record, the message goes out a second time after a minute, with the same key. This is open. It was seen once, with `pg_terminate_backend`.
- **Several hosts.** An SQLite file has one host, and so one clock. The claim of a delivery and the seconds of the load view use the clock of each server. Two clocks that differ by almost a minute can make two workers send one message. This is open, and it is read, not seen.

## The load view

What the numbers of `/api/telemetry` mean on PostgreSQL:

| Number | Meaning |
| --- | --- |
| `requests` | Exact. It counts the index or the table of the requests, once a second at most. |
| `audit_rows` | At most so many. It is higher than the truth by the numbers that rolled back transactions and a crash of the database have used up, and by the calls that are not committed yet. |
| `calls`, `calls_of_each_second`, `tools`, `invalid_state` | Exact for what is committed. A call that commits late is added to its second at the next look, as long as that second is shown. |
| `busy` | At least so many, as on SQLite. A lock timeout and a deadlock count. A call that got no connection ends in `INTERNAL_ERROR` and does not. |

After more than 5,000 new calls in one look, the oldest second that is shown can lack a few calls, because ids and times are not in quite the same order.

## The same questions to both

`bench/postgres.py` copies a seeded dataset into PostgreSQL and calls 19 functions of `store/` on both databases with the same arguments. [postgres-probe.txt](postgres-probe.txt) is its output for 100,000 requests and 1,000,000 audit rows. All 19 answers were the same. It was one run on 26 December 2026, against PostgreSQL 16.16 in a virtual machine with 2 cores.

To repeat it, you need a database that nobody needs, because the script resets it.

```sh
docker run -d --rm --name flowforge-probe -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=probe -p 127.0.0.1:55432:5432 postgres:16
uv run python -m bench.postgres --scale 1 --url postgresql+psycopg://postgres:probe@127.0.0.1:55432/probe
docker rm -f flowforge-probe
```

That takes about two and a half minutes. Without `--scale 1` it takes a twentieth of the dataset and a few seconds.

The times in the output are not a comparison. SQLite runs inside the Python process, while each statement for PostgreSQL goes through a virtual machine. Nobody has measured PostgreSQL under many clients, so nothing here says how many it stands or that it is faster.
