# SQLite and PostgreSQL

The server runs on an SQLite file, or on PostgreSQL 16 when `FLOWFORGE_DATABASE_URL` names a database. This page lists what did not port by itself, what became of it, and what is still open. What differs between the two is in `store/backends.py`.

"Tested" means that a test shows it on PostgreSQL: `pytest --postgres`, or `scripts/check` with `FLOWFORGE_TEST_POSTGRES_URL`. "Read" means that it comes from reading the code, and nobody ran it.

## Locking

SQLite lets one transaction write at a time. PostgreSQL has many, so every change locks what it is about to read. The order is always the idempotency key, then the process, then the request.

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| `Store.write()` and `Store.read()` | `BEGIN IMMEDIATE` is a syntax error. | A write is `READ COMMITTED` and takes row locks. A read is `REPEATABLE READ` and read-only, so it sees one state. | Tested |
| Every tool that changes a request | Two transactions both read a task as `pending` and both approve it. | It locks the row of the request before its first read. The second approval gets `INVALID_STATE`. Changes of other requests do not wait. | Tested |
| Many who want the same task | Each took the lock of the request for a rehearsal and again to write, also those who were too late. With 200 on a busy machine, up to 43 waited for five seconds and got `BUSY`. | A rehearsal only reads. Whoever waits looks every 250 ms whether the task is decided, and is refused without the lock when it is. See [phase4.md](phase4.md#before-the-change-of-the-lock-queue). | Tested, and measured in 50 runs |
| A lock on a row that is not there yet | It locks nothing. The next statement could see the row, committed meanwhile, and the tool changed it without a lock. | No row means `NOT_FOUND`, and nobody looks again. A lock returns what it read once it was held, and the functions that write take only that. The `UPDATE` of a version also asks for its status, so a published one is never written. | Tested for each of the eight tools |
| A start that is repeated with its key | It read the request in several statements, and could show half of an approval. | It locks the request too. | Tested |
| `start_process_instance` with an `idempotency_key` | There is no row to lock yet. | An advisory lock on the user and the key. A hundred starts with one key make one request and 99 replays. | Tested, 40 at a time |
| `publish_process` and the drafts | Two could change one draft. | They lock the row of the process. The lock is `FOR NO KEY UPDATE`, so it does not hold up those who start a request. | Tested |
| Refresh tokens | The code looked first and marked then. | One `UPDATE` with a condition, on both databases. | Tested |
| Other writes of sign-in | They depend on rows that another could be adding. | One advisory lock for all of them, because they are rare. | Tested |
| The first worker that has a receiver | A notification whose transaction had already seen that there was none could commit later, without its message. | Such transactions share an advisory lock, and the worker waits for them before it begins. | Tested |
| `claim_delivery()` | Two delivery workers claimed one row, and the message went out twice. | It locks the row with `FOR UPDATE SKIP LOCKED`, so each worker gets another row and none waits. | Tested, 40 at a time |
| `BUSY` | The error codes were those of SQLite, and PostgreSQL waits without a limit. | `lock_timeout` is five seconds, as for SQLite. A timeout, a deadlock, a serialization failure and a server without a free connection all become `BUSY`. | Tested, except the serialization failure |
| `_Turns` | It lets one writer of a process in at a time. | Only SQLite uses it. | Tested |

## Ids

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| `next_instance_id()` | Two transactions got the same id. | A sequence. A start that is rolled back leaves a gap, which SQLite never does. | Tested |
| Copied rows | The sequences still began at 1. | Each start of a server moves them past the highest id. | Tested |
| Order of `audit_log` | Ids are given at the insert, not at the commit. A reader that asks for the rows after the last one it saw can miss a row that commits late. | Each row has the number of the transaction that wrote it, and a follower remembers which transactions it has seen. See [Following changes](#following-changes). The load view still reads by id, and for a minute it looks again for each id that it has skipped. | Tested, and [measured](#followers-while-many-write) |
| Number of audit rows in the load view | It is the highest id, and a transaction that rolls back uses one up. | The page says "at most". A count would read the whole log. | Tested |

## SQL

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| Who may see a request | It is an `OR` with two queries in it. PostgreSQL read every request for that, also for someone who has only a hundred. | The three parts are one `UNION` of ids, and the search starts from those. A text search by an applicant takes less than 1 ms inside the store, and took 9 to 12 ms. | [Measured](phase4_look_ups.txt) |
| A list of ids that is one parameter | PostgreSQL expects a hundred rows from a function, so it read the whole table of reminders to load one request. | The function fills an array. From an array PostgreSQL expects ten rows, and uses the index. | [Measured](phase4_look_ups.txt) |
| `json_group_array`, `json_object`, `json_array`, `json_each`, `instr` | They do not exist, or mean something else. | `backends.py` has an expression for each use, with one form for each database. An empty list stays `[]`, and the driver gets a text. | Tested |
| `save_text()` | It used the `insert` of the SQLite dialect. | `upsert()` takes the one of the database. | Tested |
| `recent_decisions()` | 214 ms and not 26 ms with 1,000,000 audit rows. | **Partly open.** It reads in batches now, which gives 184 ms. The driver was not the main reason. PostgreSQL collects all requests that the viewer may see, joins them with the whole log and sorts 109,476 rows. SQLite reads the log from its end and stops. Since commit `ad172c9`, `get_comment_context`, which asks for it, takes [136 ms and not 180](phase4_look_ups.txt). | Seen in the plan |
| The trigger in `store/texts.py` | The syntax is refused. | Only SQLite has it. No older code ever wrote to PostgreSQL. | Tested |
| `PRAGMA foreign_keys`, `PRAGMA journal_mode` | They do not exist. | Not needed. PostgreSQL always checks foreign keys. | Tested |
| `Store.watch()` | `PRAGMA data_version` does not exist. | It compares `pg_current_snapshot()` four times a second. That never misses a commit. A commit in any other database of the server also counts, and costs one needless read of about 2 ms. | Tested |

## Following changes

The live page and the MCP subscriptions read the audit log as it grows. On SQLite they ask for the rows after the last id. On PostgreSQL that misses a row for good when its transaction ends after one with a higher id.

- **The column.** `audit_log.transaction_id` is the `pg_current_xact_id()` of the transaction that wrote the row. Only PostgreSQL has it, and the database fills it in.
- **The place of a follower.** It is the `pg_current_snapshot()` of the transaction in which the follower last read. New are the rows whose transaction had not ended in that snapshot. Each row is therefore new in exactly one read, whatever its id is.
- **After a lost connection.** The place is with the follower and not in the connection to the database, so nothing is lost when that ends. The page gets the place as the id of each event, and the browser sends it back when it reconnects.
- **A place from the network.** Anyone can send one. The server reads on from it only when at most 2,000 rows have been written since the oldest transaction that it names, and it looks at no more than that to find out. Otherwise the page gets the whole board. An MCP client sends no place.
- **What it costs.** An index on the column, of 9 MB for 1,000,000 rows from one transaction. While a transaction stays open for long, each read also passes over the rows that were written since it began.
- **After a dump is restored on another server.** Its transaction numbers mean nothing there. The next start of flowforge gives the rows that lie in the future a new number.

`LISTEN` and `NOTIFY` are not used. A notification is lost while the listener is not connected, so the places above would be needed anyway. A commit with `NOTIFY` also takes a lock that all databases of the server share. With 30 connections that only insert, the medians of five runs of four seconds were:

| Each transaction | Commits per second (range) |
| --- | --- |
| inserts a row | 5,311 (4,138 to 5,532) |
| the same, with the column and its index | 5,125 (3,543 to 5,374) |
| the same, with `NOTIFY` | 4,005 (3,359 to 4,491) |
| takes one lock first, so that ids have the order of the commits | 1,297 (1,168 to 1,772) |

Others used the server at the same time, so the difference between the first two is within the noise.

## Schema and types

| Place | What broke | What it does now | How we know |
| --- | --- | --- | --- |
| Foreign keys that form a cycle | Three were left out without an error. | They are there, and are checked at the commit. | Tested |
| Partial indexes | Four of five were built over all rows. | Partial on both. | Tested |
| Index on the target of an audit row | A caller can type a target of any length, and a B-tree refuses more than 2,704 bytes. | A hash index, and for tasks an index on the first 500 characters. | Tested |
| `unindexed()` | It hides a column from the planner, because SQLite has no statistics. | On PostgreSQL it does nothing. | Read |
| JSON columns | `json` has no `=` and no `DISTINCT`. `jsonb` has both but forgets the order of the keys. | They stay `json`. The code uses neither. | Tested |
| `audit_log.id` and other row numbers | 32 bits. | `bigint`. | Read |
| Text with a NUL character | It is refused. | It is stored as U+FFFF and U+FFFE, and a U+FFFF as two of them. Both come back as they were. A search for one of the three compares whole characters, so it does not find half of a stand-in. | Tested |
| Times | Nothing. | A column with a time zone. | Tested |
| Order of texts | `en_US.utf8` sorts `a B ita it_b`, and SQLite sorts `B a it_b ita`. | All text columns have the collation `C`, whatever the database has. That also makes the range over the task ids of a request safe. | Tested |

## Start and upgrade

- **Five servers that start at once.** `CREATE TABLE IF NOT EXISTS` is not safe when several transactions run it together, and 40 of 50 starts failed. An advisory lock keeps them apart now. This is tested.
- **`flowforge reset`** waits until nobody reads or writes, and gives up after five seconds. Then it can be run again. This is tested.
- **New indexes on a database in use.** `CREATE INDEX` blocks every write to its table until it is done. This is open, and it is read, not seen.
- **Moving the data.** `flowforge copy-to-postgres` does it, see [The copy of a full dataset](#the-copy-of-a-full-dataset). This is tested.
- **A database from before `transaction_id`.** The first start adds the column and its index. The old rows are not rewritten. This is tested, but only on a small table.
- **Connections.** A server runs up to 40 calls at once, and each has its own connection, which stays open. PostgreSQL allows 100 in total at first. When none is left, a call ends in `BUSY`, a request whose token cannot be looked up gets 503 with a `Retry-After`, and so do REST and `/health`. The driver gives no code for it, so the server recognizes the English text. With another `lc_messages` it is still `INTERNAL_ERROR`. That a tool answers `BUSY` is tested on PostgreSQL. The other answers are tested with a store that pretends to be out of connections. All of them were also seen once on a real server, whose role had two connections that others held. With a sign-in token, the SDK client then only says "Server returned an error response", because the 503 comes before any tool runs. The number is read.
- **The checks of this project.** `tests/stored_schema.json` and `tests/test_query_plans.py` are only about SQLite. Nothing watches the plans of PostgreSQL.

- **A connection that PostgreSQL closes.** A delivery worker tries again when the database is busy, but not when its connection is gone. When that happens between the send and the record, the message goes out a second time after a minute, with the same key. This is open. It was seen once, with `pg_terminate_backend`. A server also loses one call when PostgreSQL ends its connections, as in a restart: the first call or page request after that fails with `INTERNAL_ERROR` or 500, and the next ones work. That was seen five times in a row.
- **Several hosts.** An SQLite file has one host, and so one clock. The claim of a delivery and the seconds of the load view use the clock of each server. Two clocks that differ by almost a minute can make two workers send one message. This is open, and it is read, not seen.

## The load view

What the numbers of `/api/telemetry` mean on PostgreSQL:

| Number | Meaning |
| --- | --- |
| `requests` | Exact. It counts the index or the table of the requests, once a second at most. |
| `audit_rows` | At most so many. It is higher than the truth by the numbers that rolled back transactions and a crash of the database have used up, and by the calls that are not committed yet. |
| `calls`, `calls_of_each_second`, `tools`, `invalid_state` | Exact for what is committed. A call that commits late is added to its second at the next look, as long as that second is shown. When more than 10,000 numbers were skipped in a minute, only the newest of them are looked up again. |
| `busy` | At least so many, as on SQLite. A lock timeout and a deadlock count. A call that got no connection only counts when its audit row got one. |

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

## The copy of a full dataset

`flowforge copy-to-postgres` copied 100,000 requests and 1,000,021 audit rows, an SQLite file of 0.52 GB, on 26 December 2026.

| | Run 1 | Run 2 |
| --- | --- | --- |
| The copy, until its commit | 69.6 s | 54.9 s |
| `flowforge verify` on the copy | 33.2 s | 44.9 s |
| Requests that matched | 100,000 | 100,000 |
| Mismatched, unverifiable | 0, 0 | 0, 0 |

The copy takes 668 MB in PostgreSQL. Others used the server at the same time, so the times are only a rough guide. After the first run, a script compared every row of all 24 tables, and none differed. After the second, 18 tool calls gave the same answers on both databases, among them a start, an approval and a rejection. The file had the same checksum before and after both runs.

```sh
uv run python -m bench.seed --scale 1 --keep
uv run flowforge copy-to-postgres --from DIRECTORY/flowforge.db --to postgresql+psycopg://USER:PASSWORD@HOST/DATABASE
```

## Followers while many write

`bench/follow.py` starts two `flowforge serve-http` on that copy. 24 MCP clients, half of them on each server, start requests, send reminders and list approvals for 20 seconds. One page reads the event stream of the first server, and one MCP client follows up to 200 requests that are reminded of once each. The script compares what both were told with the audit log.

| Three runs on 26 December 2026 | Run 1 | Run 2 | Run 3 |
| --- | --- | --- | --- |
| Calls that were written | 5,683 | 6,943 | 5,084 |
| Calls that the page was told of | 5,683 | 6,943 | 5,084 |
| Told twice | 0 | 0 | 0 |
| Committed after the page had heard of a higher id | 15 | 14 | 12 |
| Requests that were reminded of, and told to the subscriber once | 96 of 96 | 200 of 200 | 97 of 97 |

The calls in the fourth row are those that a reader of ids alone would have missed. The clients wait for each answer, so the 254 to 346 calls a second are no limit of the database. [phase4.md](phase4.md) looks for that.

The page lists each call only while fewer than about 200 come between two looks, which is 800 a second. Above that it gets the whole board instead, with the newest 200 calls. Nobody has measured that on PostgreSQL.

```sh
uv run python -m bench.follow --url postgresql+psycopg://USER:PASSWORD@HOST/DATABASE
```

## The times of the 19 functions

The times in the output are not a comparison. SQLite runs inside the Python process, while each statement for PostgreSQL goes through a virtual machine. [phase4.md](phase4.md) has the load tests, with up to 300 callers at once.
