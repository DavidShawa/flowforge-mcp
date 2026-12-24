# What does not port to PostgreSQL

The server runs on SQLite only. This list says what a port to PostgreSQL 16 has to change. `bench/postgres.py` creates the schema from `store/schema.py` there, copies a seeded dataset into it, and calls the functions of `store/` on both databases with the same arguments.

"Seen" means that the script shows it. [postgres-probe.txt](postgres-probe.txt) is its output for the full dataset of 100,000 requests and 1,000,000 audit rows. "Read" means that it comes from reading the code, and nobody ran it.

To repeat it, you need Docker. The script empties the database that you name.

```sh
docker run -d --rm --name flowforge-probe -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=probe -p 127.0.0.1:55432:5432 postgres:16
uv run --with "psycopg[binary]" python -m bench.postgres --scale 1 --url postgresql+psycopg://postgres:probe@127.0.0.1:55432/probe
docker rm -f flowforge-probe
```

That takes about two and a half minutes. Without `--scale 1` it takes a twentieth of the dataset and a few seconds.

It ran on 25 December 2026 against PostgreSQL 16.16 with the locale `en_US.utf8`, in a virtual machine with 2 cores and 2 GB.

## Locking

This is the large part of a port. The code relies on one writer at a time, and PostgreSQL has many.

| Place | What breaks | How we know |
| --- | --- | --- |
| `Store.write()` and `Store.preview()` | `BEGIN IMMEDIATE` is a syntax error. | Seen |
| Every tool that changes a request | With a plain `BEGIN`, two transactions both read a task as `pending` and both approve it. The second one overwrites the name of the first. | Seen |
| The same, with `SELECT ... FOR UPDATE` on the row of the request | The second transaction has to wait, so this lock would keep them apart. Every tool that changes a request needs it before its first read. | Seen for the lock, read for the tools |
| `start_process_instance` with an `idempotency_key` | There is no row to lock yet. Two calls both find no key, and one then violates the primary key of `idempotency_keys`. The code does not catch that, so it would answer `INTERNAL_ERROR`. | Read |
| `publish_process` and the drafts | They need a lock on the row of the process. | Read |
| `BUSY` | `_is_busy()` looks at error codes of SQLite. PostgreSQL waits for a lock without a limit until `lock_timeout` is set, and it can report a deadlock, which SQLite never does. | Read |
| `_Turns` in `store/database.py` | It lets one writer of a process in at a time. On PostgreSQL it would only slow the writers down. | Read |

## Ids

| Place | What breaks | How we know |
| --- | --- | --- |
| `next_instance_id()` | It takes the highest id and adds one. Two transactions got the same id, `REQ-100001`. It needs a sequence, or a retry. | Seen |
| Copied rows | The sequences of `audit_log`, `process_versions`, `notifications`, `reminders` and `sign_in_events` still start at 1, so the next audit row violates the primary key. | Seen for `audit_log` |
| Order of `audit_log` | Ids are given at the insert, not at the commit. A reader saw row 1000002 while 1000001 was not committed yet. A reader that only asks for rows after the last one it saw would miss 1000001. Rows are also no longer in the order in which the changes took effect. | Seen |

## SQL

| Place | What breaks | How we know |
| --- | --- | --- |
| `_as_one_text()` in `store/instances.py`, `load_directory()` | `json_group_array`, `json_object`, `json_array` and `json` do not exist. | Seen |
| The same, with `json_agg` | It returns NULL and not `[]` when there are no rows. The driver also returns a list and not a text, and `json.loads()` and the cache of the directory need a text. | Seen |
| `_given` in `store/instances.py` | `json_each` exists, but it is another function. Every query that loads requests by their ids is refused. `json_array_elements_text` does what is needed. | Seen |
| `has_text()` in `store/texts.py` | `instr` does not exist. `strpos` does the same. | Seen |
| `save_text()` in `store/texts.py` | It uses the `insert` of the SQLite dialect. The one of the PostgreSQL dialect takes the same arguments. | Seen |
| `recent_decisions()` in `store/visibility.py` | It has no `LIMIT`, but stops reading when it has enough. It took 214 ms instead of 26 ms. The likely reason is that the driver fetches all rows first. | Seen for the time, read for the reason |
| The trigger in `store/texts.py` | The syntax is refused. A port does not need it, because no older code ever wrote to that database. | Seen for the syntax, read for the rest |
| `PRAGMA foreign_keys`, `PRAGMA journal_mode` | They are not needed. PostgreSQL always checks foreign keys. | Read |
| `Store.watch()` | It reads `PRAGMA data_version` to notice a change, which does not exist. The live page needs `LISTEN` and `NOTIFY`, or it has to ask for the newest audit row. | Seen for the pragma, read for the rest |

With these names replaced, all 19 functions that the script calls gave the same answers on both databases.

## Schema and types

| Place | What breaks | How we know |
| --- | --- | --- |
| `_create()` in `store/database.py` | The three foreign keys that form a cycle (`fk_department_manager`, `fk_process_current_version`, `fk_task_cancelled_by`) are left out without an error. They need an `ALTER TABLE` of their own. | Seen |
| Partial indexes | Four of the five have only `sqlite_where`, so PostgreSQL builds them over all rows: `instances_open`, `tasks_pending`, `audit_log_by_task` and `audit_log_not_ok`. They work, but they are larger. | Seen |
| `unindexed()` | It hides a column from the planner, because SQLite has no statistics. PostgreSQL has them, so this can force a worse plan there. | Read |
| JSON columns | The type `json` has no `=` and no `DISTINCT`. The code uses neither today. `jsonb` has both, but it does not keep the order of the keys, and the form fields are shown in that order. | Seen for `DISTINCT`, read for the rest |
| `audit_log.id` | It is an `integer`, which ends at 2,147,483,647. In SQLite it has 64 bits. | Seen for the type |
| Text with a NUL character | It is refused. SQLite stores it. A comment or a form with one would end in `INTERNAL_ERROR` unless the input check refuses it. | Seen for the column, read for the rest |
| Times | `UtcDateTime` becomes a column with a time zone. The functions that read times gave the same answers. | Seen |

## Order and collation

With `en_US.utf8`, PostgreSQL sorts `a B ita it_b`. SQLite sorts `B a it_b ita`, byte by byte. A database with the collation `C`, or `COLLATE "C"` in the query, gives the order of SQLite.

- **Process keys** are the one text that a user sees sorted in SQL. `process_names()` gave the same order for the three keys of the dataset, but it would not for `it_b` and `ita`.
- **Request ids** are sorted by length and then by text. They only have digits after `REQ-`, so the order is the same.
- **The log of one request** finds the refused calls on its tasks with a range, from `req-0001-t` to `req-0001-u`. The answer was the same, but a range over text depends on the collation. `COLLATE "C"` would make it safe.

## Start and upgrade

- **Five servers that start at once.** `CREATE TABLE IF NOT EXISTS` is not safe when several transactions run it together. 40 of 50 starts failed with a violated constraint of the catalogue, in 10 rounds with 5 connections each. In SQLite the write lock keeps them apart. A port needs an advisory lock around `_create()`.
- **New indexes on a file in use.** `CREATE INDEX` blocks every write to its table until it is done. `CREATE INDEX CONCURRENTLY` does not, but it cannot run inside a transaction, and `_create()` is one. This is read, not seen.
- **`flowforge reset`** drops all tables and needs an exclusive lock on each, so it waits for every open transaction. This is read, not seen.
- **The checks of this project.** `tests/stored_schema.json` and `tests/test_query_plans.py` compare the SQL and the plans of SQLite. A port needs its own.
- **Moving the data.** There is no tool for it. The script copies table by table, which works because the foreign keys that form a cycle are added after the rows.

## What this does not show

The times that the script prints are not a comparison. SQLite runs inside the Python process, while each statement for PostgreSQL goes through a virtual machine. Nobody measured PostgreSQL under many clients, so nothing here says that a port would be faster.
