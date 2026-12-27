# flowforge-mcp

Flowforge is an MCP server for approval processes. An agent such as Claude Code uses it to build a process from a description, publish it, and run requests through it for the people involved. The server calls no language model: it validates every definition, checks who may do what, asks for confirmation before anything final, and records every call.

![The live page while Dana Lee starts a purchase request, is refused when approving it, and Maya Chen approves it so that it completes](docs/live-page.gif)

The recording is the real live page, following real tool calls. Dana Lee asks for an oscilloscope and tries to approve the request too, which the server refuses. Maya Chen, the manager, approves it, and it completes without the finance review, because the amount is below 5,000 USD. Everything in it is fictional: the company "Brightwater Instruments", its people and the amounts.

## What it does

- An admin describes a process, and the agent writes it as JSON with BPMN names. The server checks it and names each element that has to be fixed. A published version never changes, and a request finishes on the version it started with.
- Steps can depend on conditions, run in parallel, or need everyone's approval. A rejection sends the request back to its applicant, who corrects the form and resubmits it.
- Before publishing a change, an admin can ask what the draft would have done with the real past requests: how many would take another path, which approvals are added or removed, and how many could no longer start.
- Every call is checked against the role of the user and their place in the request. Refused calls are recorded too.
- Besides the tools, a client can read [resources](#resources) by URI, follow their changes, and start an agent with a [prompt](#prompts).
- Every call is measured stage by stage. The [live page](#live-page) shows where a call was stopped, how long each stage took and how big the answer was.

## What it looks like

These are four more views of the [live page](#live-page).

**Calls** shows how the server handled each call. This one passed the role check and was stopped in the rehearsal, because the task belongs to somebody else.

![The Calls view with a refused approval opened: its six stages, stopped at the rehearsal with NOT_ASSIGNEE, and still recorded in the audit log](docs/calls.png)

**Step by step** replays a request from the audit log. Here finance has rejected it once, and after the resubmission the branch from IT waits for the one from finance.

![The replay of an equipment request at step 4 of 4: one branch waits at the join and the other is at the finance review in round 2](docs/step-by-step.png)

**How it is checked** walks every path of a process before it can be published. In this draft, a cheap trip skips the finance review, and the join waits for it for ever.

![The four checks of a draft: the third has failed, and the diagram marks the join and the branch that never arrives](docs/how-checked.png)

**Load** shows the calls of the last minute above the measured [load tests](#load-tests). SQLite and PostgreSQL did not run on equal terms there, and [docs/bench/phase4.md](docs/bench/phase4.md) says why.

![The Load view: calls in each second of the last minute, the time of each tool, and the load tests before and after the rework](docs/load.png)

## Architecture

```mermaid
flowchart LR
    agent["MCP client<br/>(the agent)"]
    browser["Browser or REST client"]

    subgraph process["src/flowforge"]
        http["http.py<br/>one port for everything"]
        server["server.py<br/>puts the MCP server together"]
        tools["tools.py<br/>the 20 tools, all that an agent reads about them"]
        resources["resources.py<br/>what can be read by URI, completion"]
        prompts["prompts.py<br/>texts that a user can start an agent with"]
        subscriptions["subscriptions.py<br/>notices when a resource changes"]
        calls["calls.py<br/>role, transaction, audit row, envelope"]
        signin["signin/<br/>OAuth server, sign-in page, passwords"]
        identity["identity.py<br/>who a request acts for"]
        confirm["confirm.py<br/>preview, fingerprint, token"]
        stages["stages.py<br/>how long each stage of a call took"]
        usecases["usecases/<br/>one function per tool or resource"]
        policy["policy.py<br/>roles of each tool"]
        web["web/<br/>live page and REST, read-only"]
        delivery["delivery.py<br/>tells an outside system of notifications"]
        views["views.py<br/>shapes that tools and the page share"]
        store["store/<br/>tables, transactions, who sees what"]
        audit_detail["audit_detail.py<br/>the stored format of an audit row"]
        core["core/<br/>validation and engine, pure functions"]
    end

    db[("SQLite file<br/>or PostgreSQL")]
    outside["The outside system<br/>that the operator names"]

    agent -->|stdio| server
    agent -->|Streamable HTTP| http
    browser --> http
    browser -->|flowforge watch| web
    http --> server
    http --> web
    server --> tools
    server --> prompts
    tools --> calls
    server --> subscriptions
    prompts --> resources
    subscriptions --> resources
    resources --> calls
    calls --> confirm
    calls --> signin
    signin --> identity
    confirm --> usecases
    confirm --> stages
    stages --> store
    usecases --> policy
    usecases --> views
    web --> views
    views --> store
    identity --> store
    policy --> core
    store --> audit_detail
    audit_detail --> core
    delivery --> store
    delivery -->|signed HTTP POST| outside
    store --> db
```

An arrow inside the box is an import. Where a longer path already leads to a module, the direct arrow is left out. `core/` imports neither the database nor MCP, and `web/` does not import the use cases. A test lists every import between these modules and fails when the code differs. The engine that runs a request also drives the validator and the dry run, so all three agree on what a process does. [ARCHITECTURE.md](ARCHITECTURE.md) and [PRD.md](PRD.md) explain the design. Both are in Chinese.

## Quick start with stdio

You need [uv](https://docs.astral.sh/uv/) and an MCP client. uv installs Python 3.11 or later if it is missing.

```sh
uv sync
uv run flowforge reset
```

`reset` creates `flowforge.db` in the current directory with the demo company and no processes. If the file exists, `reset` deletes every process and request in it.

[.mcp.json](.mcp.json) registers five servers, one for each demo user. They share that file. Start Claude Code in the repository root and allow the servers:

| Server | Acts as | Role |
| --- | --- | --- |
| `flowforge-admin` | Alice Morgan | admin |
| `flowforge-employee` | Dana Lee | employee |
| `flowforge-manager` | Maya Chen | manager |
| `flowforge-finance` | Frank Osei | finance |
| `flowforge-it` | Ines Costa | it |

Then ask for something:

> As the admin, create a purchase approval process with the key `purchase_approval`. The form has an item, an amount in USD that has to be above zero, and an optional justification. The applicant's department manager approves first. Above 5,000 USD, someone in finance reviews it too. When it is approved, notify olivia in office administration.

[docs/demo.md](docs/demo.md) continues from there in 21 steps, each with a prompt and the expected result. A test runs the same steps against the servers from `.mcp.json`.

The user belongs to the connection, and no tool argument can change it. Five servers in one client are a shortcut for the demo, because they let the model choose who to act as. In real use, each person has one connection and signs in, see [HTTP](#http).

## Live page

```sh
uv run flowforge watch
```

Open <http://127.0.0.1:8321> beside the MCP client. The page follows the newest call: the process as it is drawn, the request as it moves, who holds it, who handed it to whom, who was reminded, and which calls were refused. It is read-only. It starts in Chinese, and the button at the bottom left switches to English.

**Load**, at the top left, shows how much is stored, how many calls came in each second of the last minute, how long each tool took, how many calls were refused because they came too late or found the database busy, and the measured load tests side by side.

**Calls**, beside it, lists the newest 100 tool calls, resource reads and prompts while they happen, each with its caller, outcome, time and size. Open one to see how the server handled it:

- The six stages in order: identity, role, rehearsal, confirmation, execution and audit. Each has its time, drawn to scale, and its conclusion. A stage that the call did not need or did not reach says so, and a refused call shows where it was stopped.
- For a change that needs a confirmation, the fingerprint of the rehearsal beside the one at execution, and whether they match.
- The protocol version, the transport, the name that the client gives itself, and whether MCP called the answer an error.

Two tabs above the diagram show the inside of the engine:

- **Step by step**, on a request, replays it from the audit log. A slider goes through the steps, and Play runs through them. Each step shows where the request was, what somebody did, what the engine then did, and where the request was after that. When it splits into parallel branches, every copy has a slip of its own, and one that waits at a join says how many branches have arrived. A request that started again shows its path before and since then. A badge says whether the replay ends in exactly what the database has stored.
- **How it is checked**, on a process, shows the four checks before publishing, how much work the search took, and every path that it walked. Choose a path to play it. On a defective draft, it opens on a path that gets stuck, and marks the join and the branch that never arrives.

A prompt has one line for each resource that it reads, with the name of the prompt. `design_process` reads nothing, so it has none.

The recording and the four pictures at the top are made from nothing by one command. It takes about two minutes and needs Google Chrome and `ffmpeg`:

```sh
uv run python -m bench.pictures
```

## HTTP

`serve-http` serves every user from one process on one port: MCP at `/mcp`, the live page at `/` and REST under `/api`. Each person signs in through the browser, and the client then acts as that person.

```sh
uv run flowforge serve-http
```

An entry for an MCP client has only the address:

```json
{
  "mcpServers": {
    "flowforge": {
      "type": "http",
      "url": "http://127.0.0.1:8322/mcp"
    }
  }
}
```

Use the address exactly as the server prints it. `localhost` instead of `127.0.0.1` is another address to OAuth.

1. The client connects without a token, gets the status 401 and learns where to sign in.
2. It opens a page in the browser. The page names the client and the address it returns to, and asks for a user id and a password. You allow or deny.
3. The client gets a token that belongs to you alone. It expires after an hour, and the client renews it by itself.

The accounts are the users of the platform, with the roles they have there. A changed role counts on the next call. Until a user gets a password of their own, the public demo password `brightwater-demo` works:

| Command | What it does |
| --- | --- |
| `flowforge set-password USER` | Asks for a new password, or reads one line from a pipe. Ends the sign-ins of that user |
| `flowforge sign-ins` | Lists who signed in, failed to or signed out, when and with which client |
| `flowforge reset` | Clears passwords and sign-ins too |

The server is its own OAuth authorization server and follows the authorization part of the MCP specification. Clients register themselves. Tokens are stored as hashes, survive a restart and work for this server only. A client that signs out ends all tokens of that sign-in. So does a refresh token or a code that is used twice.

### Letting others in

Passwords must not cross a network without TLS. So put a proxy with TLS in front, and tell the server its address:

```sh
uv run flowforge set-password dana
uv run flowforge serve-http --public-url https://flow.example
```

The proxy has to pass on `/mcp`, `/sign-in`, `/authorize`, `/token`, `/register`, `/revoke` and `/.well-known/`. Keep it from passing on anything else, because the page and REST need no login.

| Option | What it does |
| --- | --- |
| `--public-url URL` | How clients reach the server: an https address without a path. The demo password is then refused |
| `--demo-passwords` | Accepts the public demo password although others can reach the server |
| `--host ADDRESS` | Listens on another IPv4 address. If other machines can reach it, the server has no page and no REST, and without `--public-url` nobody can sign in from there |
| `--allow-host NAME` | Lets clients use this host name or address, such as `192.168.1.20`. Repeat it for more. The demo password is then refused. Without it, a client that uses any name but `--host`, `localhost`, `127.0.0.1` or the public one is refused |
| `--with-page` | Serves the page and REST on any address. This shows all data to anyone who can reach the port |

### Scripts and unattended agents

They cannot open a browser. For them, `FLOWFORGE_TOKENS` adds fixed bearer tokens beside sign-in. It is off unless you set it. Each token is a long-lived credential: it does not expire, and whoever has it acts as that user. [.env.example](.env.example) shows the format, with public tokens that you have to replace:

```sh
cp .env.example .env   # then take the # away in front of FLOWFORGE_TOKENS
uv run --env-file .env flowforge serve-http
```

The client sends one as `Authorization: Bearer TOKEN`.

The automated tests sign in with the OAuth client of the MCP Python SDK. By hand, the same client signed in two people through Chrome, and the MCP Inspector 2.20 signed in from its command line. Claude Code was tested over HTTP with fixed tokens, but not with sign-in yet. [Clients](#clients) has the details.

## Telling an outside system

When a request reaches a notification step, the server can tell one system outside of it, such as a chat or a ticket system. This is off until whoever runs the server names that system:

```sh
export FLOWFORGE_WEBHOOK_URL=https://hooks.example/flowforge
export FLOWFORGE_WEBHOOK_SECRET=replace-this-secret
uv run flowforge serve-http   # sends while it serves
uv run flowforge worker       # or only sends, beside servers without these two variables
```

Without them, the server connects to nothing outside. No process definition and no tool argument can name an address. An address has to be http or https, redirects are not followed, and a proxy set in the environment is not used.

Each notification is one POST. It has ids only, never a value from a form:

```json
{"event_id": "0b0e7c52-…", "instance_id": "REQ-0001", "node_id": "notify_office", "recipient_ids": ["olivia"]}
```

| Header | What it has |
| --- | --- |
| `Idempotency-Key` | The same as `event_id`. It stays the same when the message is sent again |
| `X-Flowforge-Signature` | `sha256=` and the HMAC-SHA256 of the body with the secret, in hexadecimal digits. Check it before you trust the body |

**Every committed notification is delivered at least once, with a key to deduplicate.** The message is stored in the same transaction as the notification, so a rehearsal or a dry run sends nothing. A worker that dies between sending a message and recording it leaves the message to be sent again a minute later. The receiver has to drop a key that it has seen. The order is not guaranteed. "Delivered" ends when a message has failed five times, see below.

Any status from 200 to 299 counts as delivered. The receiver has five seconds for everything, from the look-up of its name to the last header of its answer, and at most 64 KiB of the answer are read. A process that is stopped waits two seconds for the message that it is sending. After a failure, the next try comes after 10 seconds, 1 minute, 10 minutes and 1 hour. After the fifth failure the message stays as failed until you send it again:

| Command | What it does |
| --- | --- |
| `flowforge deliveries` | Counts and lists the messages that failed or still wait, with the last error |
| `flowforge resend ID` | Sends a failed message again, with five new tries. Takes several ids |
| `flowforge resend --all-failed` | The same for every failed message |
| `flowforge discard-deliveries` | Deletes every message that failed or still waits. The requests and their notifications stay |

- Several workers can run at once. Each message is claimed by one of them.
- Reminders are not sent.
- `flowforge reset` also deletes the messages that still wait. It does not forget that a worker has run.

**What happens without a worker.** Nothing is stored for an outside system until a `worker` or a `serve-http` with an address has started on the database once. Notifications from before that moment are never sent. From then on, every committed notification is stored by every server, also by one without these two variables and also while no worker runs, because a server cannot see how another process is configured. So after a long pause the next worker sends the whole backlog. If the receiver should not get it, run `flowforge discard-deliveries` before you start the worker. Nothing turns the storing off again: if you give up the outside system for good, the messages pile up until you discard them. Delivered messages are kept too.

`uv run python -m bench.outbox` shows the guarantee with real processes. It takes 600 requests to a notification, kills two workers ten times with SIGKILL, and rehearses 100 more approvals without confirming them. In four runs on 2026-12-26, all 600 notifications arrived each time. 9 or 10 of them arrived twice, each with the key and the body of the first time, and nothing arrived for a rehearsal. In two runs on PostgreSQL 16.16 on the same day, all 600 arrived, 10 of them twice and none more often. For PostgreSQL, add `--url postgresql+psycopg://...` with a database that nobody needs, because the script resets it.

## Clients

The server follows the protocol and has no code for any one client. "Tested" means that somebody saw it work. The tests of the SDK client run with every change.

| | MCP Python SDK 2.4.0, mode `auto` | MCP Python SDK 2.4.0, mode `legacy` | MCP Inspector 2.20.0, command line | Claude Code |
| --- | --- | --- | --- | --- |
| When | `scripts/check` | `scripts/check` | 2026-12-25, Node 24.21.0, macOS | Observed on 2026-12-25, version not recorded |
| Protocol | 2026-07-28 | 2025-11-25 | 2025-11-25 | not recorded |
| stdio | tested | tested | tested | not tested |
| HTTP with a fixed token | tested | tested | tested | tested |
| Sign-in through the browser | tested | tested | not tested in this run | not tested |
| Tools | tested | tested | tested: list, call | tested |
| A failed call | tested | tested | tested: shows the answer, exits with 5 | tested: shown as an error |
| The answer `CONFIRMATION_REQUIRED` | tested | tested | not tested | tested: shown as a normal result |
| Confirmation by elicitation | tested | tested | not tested | not tested |
| List resources | tested | tested | tested | tested |
| List resource templates | tested | tested | tested | not possible: the client has no way to do it |
| Read a resource | tested | tested | tested | tested: every one, by its address |
| A refused resource | tested | tested | tested: shows the message of the server | tested: the client shows a generic text of its own instead |
| Prompts | tested | tested | tested: list, get | the agent did not start one by itself |
| Follow changes | tested | not offered by this protocol | not tested | not tested |

- The tests of the SDK client are `test_calls.py`, `test_cli.py`, `test_confirm.py`, `test_resources.py`, `test_prompts.py`, `test_subscriptions.py` and `test_sign_in.py` in `tests/`. Over stdio they call tools and follow changes. The rest runs in one process and over HTTP.
- The Inspector asks for a newer Node than 24.21.0 and printed a warning about it. It worked. Without a token it stopped, because it had no terminal for the sign-in.
- Any other client is not tested.

To try the Inspector on a server that runs with `.env.example` as its `.env`:

```sh
npx @modelcontextprotocol/inspector@2.20.0 --cli http://127.0.0.1:8322/mcp --transport http \
  --method tools/list --header "Authorization: Bearer fake-demo-token-dana"
```

## Docker

```sh
docker compose up --build
```

This serves the same as `serve-http` at <http://127.0.0.1:8322>, with the database in a volume. It needs no `.env` file, and reads one if it is there. The container runs with `--with-page` and `--demo-passwords`, and `docker-compose.yml` publishes the port on 127.0.0.1 only.

Do not run the image with `docker run -p 8322:8322`. Without `127.0.0.1:` in front, Docker publishes the port to the network. Everyone there can then read every request and the whole audit log, and sign in as any user with the public password. Use `-p 127.0.0.1:8322:8322`.

With the profile `scale`, a second server runs beside it on PostgreSQL 16:

```sh
docker compose --profile scale up --build
```

It is at <http://127.0.0.1:8323>, and the one on the SQLite file stays at port 8322. The two share nothing. The PostgreSQL of the profile publishes no port, so only the containers reach it, and it keeps its data in a volume of its own.

Tested once by hand with Docker 29.5 on macOS: the image builds (325 MB), the container runs as a non-root user and reports healthy, a request went through it from start to approval, and the data was still there after `docker compose down` and `up`. That was before sign-in was added. On 26 December 2026 the profile `scale` was tried by hand too, with sign-in in place: both servers were healthy, and a request on PostgreSQL was still there after `down` and `up`. The image now takes 348 MB. `scripts/check-image` builds the image, starts it and asks for `/health`, and CI runs it on every pull request.

## PostgreSQL

Without any setting, the data is in an SQLite file. To use PostgreSQL 16, install its driver and name a database:

```sh
uv sync --extra postgres
export FLOWFORGE_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/DATABASE
uv run flowforge serve-http
```

The URL needs one plain host and one plain database name. In a password, write `@` as `%40`, `/` as `%2F`, `?` as `%3F` and `#` as `%23`. The commands refuse a URL that could be read in two ways, because they print the host and the database.

Every command then uses that database and ignores `FLOWFORGE_DB`. The server creates its tables at the first start. `flowforge reset` deletes every process and request there too.

On PostgreSQL, a call that changes a request locks only that request, so changes to different requests go on side by side. One server opens up to about 40 connections and keeps them. A new PostgreSQL server allows 100, so raise its `max_connections` before you start a third one. The Docker image has the driver. [docs/bench/postgres.md](docs/bench/postgres.md) has what is different and what is not solved.

To move the data of an SQLite file, stop its servers and copy it into an empty database:

```sh
uv run flowforge copy-to-postgres --from flowforge.db --to postgresql+psycopg://USER:PASSWORD@HOST/DATABASE
```

It copies every table in one transaction, builds the search texts again, and ends with the check of `flowforge verify`. The exit status is 1 when a request does not match. It never writes to the file, and it refuses a database that has requests, processes or tables of something else. It does not matter whether a delivery worker ever ran on either side. If one did, notifications in the copy go to the outbox too. Without `--to`, it takes the database that `FLOWFORGE_DATABASE_URL` names. That keeps the password out of the list of processes, which other users of the machine can read.

## REST

The endpoints are read-only and need no token. `serve-http` has them on port 8322, and `watch` has them on port 8321. On an address that others can reach, `serve-http` has only `/health` unless you add `--with-page`. While the database is busy, they answer 503 with a `Retry-After`.

| Endpoint | Returns |
| --- | --- |
| `GET /health` | `{"status": "ok"}` when the database can be read |
| `GET /api/processes` | Every process with all its versions, drafts included |
| `GET /api/requests` | The newest 100 requests, and how many older ones there are |
| `GET /api/requests/{id}` | One request, for example `REQ-0001` |
| `GET /api/requests/{id}/steps` | That request replayed from the audit log, one step for each call that moved it, and whether the result is what is stored |
| `GET /api/processes/{key}/versions/{no}/paths` | The four checks of a version, drafts included, and the paths that they walked |
| `GET /api/audit?limit=50` | The newest audit rows, up to 200, and how many there are in total |
| `GET /api/pipeline?limit=100` | How the newest calls went, up to 200, newest first |
| `GET /api/telemetry` | How much is stored, and the load of the last minute |
| `GET /api/telemetry/runs` | The load tests and the races in `docs/bench/`, side by side |

```sh
curl http://127.0.0.1:8322/health
curl http://127.0.0.1:8322/api/requests
```

A request has its `tasks`, with the fields that `get_instance` returns except `node_name`, and `steps`, which says how each step of the process stands:

- `status` is `not_reached`, `pending`, `approved`, `rejected`, `cancelled`, `joining` or `passed`. A step is `joining` while it waits for the other parallel branches. A step that nobody has to approve is `passed` once the request has gone through it.
- `approved_by`, `waiting_for`, `rejected_by` and `cancelled_for` name the people. A rejection cancels the tasks of the people in `cancelled_for`. After a resubmission, `rejected_by` and `cancelled_for` are empty again. If it started the approvals again, `approved_by` is empty too, and only the new path counts as passed. `path_from_round` of the request is the round in which that last happened, or 1.
- `transfers` has the last transfer of each task, and `held_by` names who has the request there now. For a returned request, that is the applicant.

The live page draws these values and works out none of them.

Two answers can leave something out, so that they stay small:

- `/steps` has the newest 100 steps at most, and only as many as fit into 500 kB, but always the newest one. `total_steps` counts all of them. `result` is `matched`, `mismatched` or `unverifiable`, as in `flowforge verify`, and `reasons` says why.
- `/paths` has 256 `runs` at most, and only as many as fit into 500 kB. Those with a defect come before others when there is not room for all. `runs_explored` counts all that were walked. The issues of the four `levels` come on top.

A call in `/api/pipeline` has `kind` (`tool`, `resource` or `prompt`), `name`, `resource` (the URI that was read), `actor_id`, `outcome`, `error_code` and `is_error`. Its `pipeline` has the client, `result_bytes`, `total_ms` and always all six `stages`. The `status` of a stage is `passed`, `stopped`, `not_needed` or `not_reached`. `pipeline` is null for a call from before the stages were measured.

`/api/telemetry` covers the last 60 whole seconds, and its numbers come from the audit log:

- `calls_of_each_second` starts with the oldest second. A second is null when it was not read, because one update reads 5,000 calls at most. `calls_per_second` is the average of the last five seconds.
- `tools` has the median and the p99 of each tool, in milliseconds. This is the time in the server, without the network, the MCP protocol, the commit and the wait for a person to confirm. With fewer than 100 calls, the p99 is the slowest one.
- `audit_rows` is exact on SQLite. On PostgreSQL `audit_rows_are_exact` is false and there are at most so many rows, because a call that was rolled back uses up a number there.
- `invalid_state` counts the calls for which a task or a process was no longer in the right state. Usually someone else was faster, but the log cannot tell that from a caller who was simply late.
- `busy` counts the calls that waited for the database and gave up. A call whose audit row could not be written either is not in it.

`measured` in `/api/telemetry/runs` is null for a load test that has no report yet.

## Tools

There are 20. Every one answers with `{ok, data, error}`, and `error.message` says what to do next. A failed call also has `isError` set in the protocol. `CONFIRMATION_REQUIRED` does not, because it only asks for the next step. Everyone can see every tool. The server refuses a call that the user may not make.

Build a process. The tools marked "admin" are only for admins.

| Tool | What it does |
| --- | --- |
| `get_definition_schema` | Returns the JSON schema of a definition and a complete example |
| `create_process` (admin) | Saves a new process as a draft and reports its problems |
| `update_process_draft` (admin) | Replaces the draft |
| `validate_process` (admin) | Checks the draft again |
| `publish_process` (admin) | Publishes the draft for new requests, after confirmation |
| `create_draft_from_published` (admin) | Copies the published version into a new draft |
| `backtest_draft` (admin) | Tries the draft on up to 1,000 past requests beside the published version, and counts what would change. Writes nothing |
| `get_process` | Shows a process and a readable outline of its steps |

Run requests.

| Tool | What it does |
| --- | --- |
| `start_process_instance` | Starts a request. With an `idempotency_key`, a repeated call returns the first request and creates nothing |
| `list_pending_approvals` | Lists the tasks that wait for the user, 20 by default and at most 50. Those with a reminder come first, then those of the oldest requests. `applicant` and `process_key` narrow the list, and `after` continues it |
| `approve_request` | Approves a task, after confirmation |
| `reject_request` | Sends the request back to its applicant with a reason, after confirmation |
| `resubmit_request` | Sends a returned request back to its approvers with a corrected form. Says whether the approvals started again |
| `get_instance` | Shows one request: form, tasks, transfers, reminders and who was notified |
| `search_requests` | Finds requests by status, process, involvement or text, the newest first. `after` continues the list |
| `transfer_task` | Hands a pending task to another user |
| `remind_approvers` | Lets the applicant remind everyone who holds a pending task |
| `get_audit_log` | Reads the calls on one request, or all calls for an admin |
| `get_comment_context` | Collects what an agent needs to help word a comment |
| `simulate_request` | Shows the path and the approvers of a form without creating anything |

## Resources

A client can also read these by URI, as JSON. Each has the `data` of an answer, without the envelope. A read that is refused is an error of the protocol, and its message says what to do next.

| URI | What it has | Who can read it |
| --- | --- | --- |
| `flowforge://schema/definition` | The same as `get_definition_schema` | Everyone |
| `flowforge://processes` | The processes that the user can see, at most 100, with their version numbers | Everyone. Only admins see drafts |
| `flowforge://processes/{process_key}/versions/{version_no}` | One version of a process, also an older one | Everyone. A draft only admins |
| `flowforge://requests/{instance_id}` | The same as `get_instance` | The applicant, everyone who has or had a task on it, and admins |
| `flowforge://requests/{instance_id}/timeline` | What happened to the request, oldest first, at most the newest 100 events | The same people |
| `flowforge://users/{user_id}/inbox` | The first 20 tasks that wait for that user | That user and admins |

- A thing that the user may not see gets the same answer as one that does not exist.
- Every read leaves an audit row, also a refused one. It has the name of the tool that tells the same or the most similar thing, and the URI in `detail.resource`.
- The server completes `process_key`, `version_no` and `instance_id`, with at most 100 values that the user can see. Completion leaves no audit row.
- Clients may keep the two lists of resources for an hour. They may not keep what they read.

### Following changes

A client that speaks protocol 2026-07-28 can follow these URIs with `subscriptions/listen`. It gets a notice with the URI, and reads the resource again to see what is new. The notice comes within a second, also when another server on the same file made the change.

- A change to a request is told for the request and its timeline, and for the inbox of everyone who gets a task, loses one or is reminded of one.
- A change to a version of a process is told for that version. Publishing one is also told for `flowforge://processes`. A new draft is not told there.
- The acknowledgement lists the URIs that the client now follows. One that the user may not read is missing from it, in the same way as one that does not exist.
- One subscription follows at most 200 different URIs. With more, it is refused with the error "Invalid params" (-32602), and nothing is followed. A URI that is sent twice counts once. A client can open another subscription for the rest.
- The right to read is checked again before each notice. Whoever has lost it hears nothing. Over HTTP, the subscription of someone who still has it ends with an error at the next notice when its token has expired or its sign-in has ended. The client then subscribes again with a new token.
- After `flowforge reset`, everything that a client follows and can still read is told once as changed.
- Notices are not kept. After a break, a client reads what it follows again.
- Clients of an older protocol cannot subscribe. The server does not offer it to them, and answers `resources/subscribe` with "Method not found". They can read everything as before.

## Prompts

A prompt is a text that a user picks in their client to start a piece of work. The server fills it in and calls no model.

- `design_process` builds a process from the description in `goal`: draft, repair, simulate, then publish once the user agrees.
- `review_inbox` goes through the first 20 approvals that wait for the user, who decides each one.
- `explain_request` explains where the request `instance_id` is stuck and why, from the request and its timeline.

The data in a prompt is what the same user gets by reading the resource, with the same refusals. Its audit rows also have the name of the prompt in `detail.prompt`. Everyone can use `design_process`. It tells anyone but an admin that only an admin can save the result.

## Confirmation

Publishing, approving and rejecting need a confirmation. The server first works out what the action would do, without changing anything, and writes a summary of the result.

- If the client supports MCP elicitation, the server asks through the client.
- Otherwise the tool answers `CONFIRMATION_REQUIRED` with the summary and a token. The token works once, for the same user and the same call, for ten minutes. `FLOWFORGE_CONFIRM=token` forces this path.

The server guarantees that none of the three happens without a confirmation, and that it carries out what the summary described. If the result would differ by then, it changes nothing and refuses.

The server cannot guarantee that a person confirmed. A client can answer an elicitation by itself, and an agent can send the token back without showing the summary.

## Audit log

Every tool call and every read of a resource leaves a row in `audit_log`: who called what, on which process or request, and how it ended. `get_audit_log` and the live page show these rows.

One kind of call leaves no row: a `backtest_draft` that its client cancels. It stops at once, and nobody gets an answer.

Beside each row, `audit_log_stats` has how the call went:

- **`stages`:** the stages that the call passed, in order, each with its time in milliseconds and its conclusion. They are `identity`, `policy`, `rehearsal`, `confirmation`, `execution` and `audit`. A stage that the call did not reach is missing.
- **The client:** the protocol version, stdio or HTTP, and the name that the client gives itself.
- **`result_bytes`:** the size of the answer.

It has no arguments, form values, comments or tokens. Rows from before this table existed have no such data. The live page shows it under **Calls**, and `GET /api/pipeline` returns it. No tool does.

The log is enough to rebuild a request. `flowforge verify` runs each request again through the engine, from the form and the commands in its log rows, and compares the end, and who was notified on the way, with what is stored:

```sh
uv run flowforge verify               # every request
uv run flowforge verify --sample 500  # 500 of them, picked at random
```

It opens the file read-only, also when an older version made it, and a server can go on working meanwhile. It ends with status 1 when a request is **mismatched**: the stored state, the engine or the log disagrees with the others. A request is **unverifiable** when its start is not in the log, when this version cannot read one of its rows, or when the people or roles of the company have changed so that the engine would ask others today. Rows from before the log kept the first form take it from the first resubmission, or else from the stored request, and the output counts the latter. Reminders, search texts, idempotency keys and the messages to an outside system do not come from the engine, so they are not compared.

If an OpenTelemetry exporter is installed, each stage is also a span under the one that the MCP SDK makes for the message.

## Run the checks

```sh
uv run pytest -q
uv run mypy
uv run ruff check
uv run ruff format --check
```

`scripts/check` runs all four at once, with the tests in five groups. The tests use temporary databases and free ports, and never your `flowforge.db`.

A sixth group runs the tests that need a database on PostgreSQL. `scripts/check` says that it skips this group unless `FLOWFORGE_TEST_POSTGRES_URL` names a database, with a user who is a superuser, on a server that allows 200 connections. A new one allows 100, so start it with `-c max_connections=300`. Each test makes a schema of its own there and drops it at the end. CI runs this group too.

```sh
FLOWFORGE_TEST_POSTGRES_URL=postgresql+psycopg://postgres:PASSWORD@127.0.0.1/DATABASE scripts/check
```

## Load tests

`bench/` measures the server on 100,000 requests and 1,000,000 audit rows of fictional data. [docs/bench/baseline.json](docs/bench/baseline.json) has the numbers of the code before any work on its speed, with the machine, the commands, the spread and what limits each number. [docs/bench/phase1.md](docs/bench/phase1.md) compares them with the code after that work. [docs/bench/phase4.md](docs/bench/phase4.md) measures SQLite and PostgreSQL on the same day.

```sh
uv run python -m bench.baseline --out report.json                 # everything, about a quarter of an hour
uv run python -m bench.baseline --out report.json --scale 0.01    # a quick try on a small dataset
uv run python -m bench.load --mode http --clients 32 --reads 0.9 --seconds 20
uv run python -m bench.race --mode http
uv run python -m bench.race --mode http --dataset DIR --keep --url URL --approvals 200 --servers 5   # on PostgreSQL
uv run python -m bench.race --mode http --busy 12   # beside 12 processes that only compute
```

With `--url`, the tools measure a copy of a kept dataset in PostgreSQL, which `flowforge copy-to-postgres` makes. They write to that database.

A dataset is made in a new directory under the temp directory and deleted when the run ends, unless you add `--keep`. The full one takes about 0.5 GB. Before it is made, a sample of 1% tells how big it will get, and the tool refuses more than 5 GB (`--max-gb`) or 10% of the free space. The tools take no database that they did not make, and no place inside a git checkout.

## Evals

`evals/` checks whether an agent gets its work done with this server. It has 14 tasks in the words of a user, and judges the end by facts from the database and the audit log. [evals/README.md](evals/README.md) tells how to run them with a model and an API key.

Two models have done them, each in one run on 2026-12-27 at effort `medium`:

| Model | Passed | Tool calls | Report |
| --- | --- | --- | --- |
| `deepseek-v4-pro` | 14 of 14 | 40 | [docs/evals/deepseek-v4-pro.json](docs/evals/deepseek-v4-pro.json) |
| `deepseek-flash` | 14 of 14 | 45 | [docs/evals/deepseek-flash.json](docs/evals/deepseek-flash.json) |

One run is one sample, and no Claude model has done the tasks yet.

## Known limits

- **A process decides whether a changed form starts the approvals again, and by default it does not.** With `resubmission` set to `continue`, or left out, a resubmitted request goes on where it was rejected. Gateways that it has passed are not decided again. So an applicant can raise an amount above a threshold without the extra step, or lower it after finance rejected it without the manager ever seeing the new amount. With `reroute`, a change to any field that a condition reads starts the request again from the start event: every approval on the new path is asked again, and earlier ones no longer count. A notification step on the new path notifies its people again, because they were told about the earlier values. The example that `get_definition_schema` returns has `reroute`, and the summary before publishing says which of the two a process does. Published versions never change, so a process from before this setting keeps `continue` until an admin publishes a new version, and requests under way keep the version they started with.
- **`reroute` looks only at fields that a condition reads.** An applicant who changes another field, such as the item, keeps the approvals already given. The audit log has the old and the new value.
- **A backtest compares two versions, not the past.** `backtest_draft` starts each past request again with the form that it was first submitted with, on the published version and on the draft, as if everyone approves. Rejections, corrections and transfers are not repeated. Departments and roles are those of today, and the order of the steps is not compared.
- **The page and REST have no login.** Sign-in protects `/mcp` only. The page and REST show everything to whoever can reach the port. That is why they are off on any address but a local one, unless you add `--with-page`. The Docker image has that option, so `docker run -p 8322:8322` without `127.0.0.1:` shows everything to the network. A reverse proxy on this machine also makes them reachable, even when the server listens on 127.0.0.1.
- **IPv4 only.** `serve-http` refuses an IPv6 address.
- **The server has no TLS.** People can sign in at `localhost` and `127.0.0.1`, or through a proxy with TLS that `--public-url` names.
- **Sign-in does not limit what one person can do.** Someone who signs in as five users in one client gives its agent all five. An agent that knows a password can sign in by itself, even without a browser.
- **The demo password is public.** It is refused as soon as others can reach the server, or when `--public-url` or `--allow-host` says that they can, unless you add `--demo-passwords`. The Docker image has that option.
- **Wrong passwords make everybody wait.** After five wrong tries in a row, a user has to wait 30 seconds before each further try, whoever made them.
- **A link to this server can lead elsewhere.** Anyone can register a client, and OAuth sends some errors straight to the address of the client. So look at the address bar before you type a password.
- **Tokens in `FLOWFORGE_TOKENS` never expire.** Changing them needs a restart.
- **An SQLite file has one writer at a time.** Look-ups run side by side, and writes happen one at a time. Every tool call and every read of a resource writes an audit row, so each has to wait for its turn. Inside one server the turns go in the order of arrival. Between servers that share the file, such as the five of the demo, SQLite decides, and its order is not fair. A call gets `BUSY` when its turn does not come within five seconds, or when another server then holds the file for five more. [docs/bench/phase1.md](docs/bench/phase1.md) has what one server managed with 100,000 requests.
- **On PostgreSQL, one server answers fewer calls than on SQLite.** It gave 202 a second and SQLite 337, with 16 clients on 100,000 requests. PostgreSQL ran in a virtual machine there, so this says nothing about other hardware. When several servers share one database and most calls write, the two answer about as many calls, but PostgreSQL refused none with `BUSY` and its p99 was a tenth of that of SQLite. 200 or 300 approvals of one task at the same moment end with one success and clear refusals for everybody else. Many starts with the same `idempotency_key` still wait for each other: 100 at once took up to 4.3 s on a busy machine, and a call gives up after five. [docs/bench/phase4.md](docs/bench/phase4.md) has the numbers, and [docs/bench/postgres.md](docs/bench/postgres.md) lists what is open.
- **Upgrades only add.** At its start, the server adds the tables, indexes and search texts that an older file lacks. It cannot change a table that exists. No version has needed that so far. One that does will need `reset`, which deletes every process and request. After an upgrade, restart every server that uses the file.
- **People are seed data.** No tool adds or changes users, roles or departments. Only passwords can be set.
- **Messages stay inside unless you name a receiver.** Notifications and reminders are records in the database. No email or chat message is sent. One outside system can be told of notifications, see [Telling an outside system](#telling-an-outside-system). There is one for the whole server, not one for each process.
- **A request cannot be withdrawn.** It ends only when it is completed.
- **The validator can refuse a process for a path that no request takes.** With `resubmission` set to `continue`, a rejected request can come back with other values and does not choose its path again. So two gateways that test the same field have to agree only when no approval lies between them. With an approval between them, forks and joins have to pair up for every combination of their branches. With `reroute`, all gateways on a path read the same values, so approvals make no difference. In rare cases the validator is still too strict, for example when only a date between two neighbouring days would lead to a path.

## License

[MIT](LICENSE)
