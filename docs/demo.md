# Demo script

This walks through the whole server by hand in an MCP client. It takes about twenty minutes and never edits the database. The prompts are written for Claude Code, but nothing in the server is specific to it.

All people, companies and amounts are fictional.

## Setup

```sh
uv sync
uv run flowforge reset
```

`reset` creates `flowforge.db` in the working directory with the demo company and no processes. Run it again whenever you want to start over.

To see everything as it happens, run this in a second terminal and open the address that it prints, next to the client:

```sh
uv run flowforge watch
```

The page follows the latest change on its own. It only shows what is in the database, so you still publish, approve, reject and resubmit in the client. It starts in Chinese, and the button at the bottom left switches to English.

Start the client in the repository root. `.mcp.json` registers five servers that share that one file:

| Server | Signed in as | Role |
| --- | --- | --- |
| `flowforge-admin` | Alice Morgan | admin |
| `flowforge-employee` | Dana Lee, Engineering | employee |
| `flowforge-manager` | Maya Chen, Engineering manager | manager |
| `flowforge-finance` | Frank Osei | finance |
| `flowforge-it` | Ines Costa | it |

In Claude Code, `/mcp` should list all five as connected, with 20 tools each.

Identity belongs to the connection, and no tool argument can change it. Registering all five in one client is a shortcut for the demo, because it lets the model choose who to act as. A real deployment gives each person one connection.

## 1. An employee cannot build a process

> As the employee, create a process called "Lunch Orders".

Expected: `create_process` returns `PERMISSION_DENIED`. The tool is visible to everyone, and the server refuses the call.

## 2. Build a process from a description

> As the admin, create a purchase approval process with the key `purchase_approval`. The form has an item, an amount in USD that has to be above zero, and an optional justification. The applicant's department manager approves first. Above 5,000 USD, someone in finance reviews it too. When it is approved, notify olivia in office administration.

Expected: the agent reads `get_definition_schema`, whose example is a different process, then calls `create_process`. The draft is version 1, and its amount has a `min` of 0.01. If the first attempt has mistakes, the validation report names the element and the agent corrects it with `update_process_draft`.

## 3. Break it on purpose

> As the admin, change the draft so that the finance condition tests a field called `total`, and validate it.

Expected: the draft is saved, and the report has one issue, `UNKNOWN_FIELD`, on the flow into the finance step. Publishing now would return `VALIDATION_FAILED`.

On the live page, open the draft and choose **How it is checked**. Of the four checks, **Conditions and people** has failed and says why. The same view lists every path through the process and plays each one. If a parallel join could wait for ever, it would open on that path and show where it gets stuck.

> Fix it so that it tests `amount` again.

Expected: the draft is valid.

## 4. Publish with confirmation

> As the admin, publish it.

Expected: nothing is published until you confirm. How the question reaches you depends on what your client declares:

- A client with MCP elicitation shows a confirmation request with the version, the form fields and every step.
- Any other client gets `CONFIRMATION_REQUIRED` with a summary and a one-time token. The agent shows you the summary and calls again with the token after you agree.

Decline once and check that nothing changed. Then publish and accept.

## 5. A request for 8,000 USD

> As the employee, request an oscilloscope for 8,000 USD.

Expected: the request starts as `REQ-0001` and waits at the department manager.

> As the manager, show what is waiting for me and approve it with the comment "Needed for the lab".

Expected: the summary says that the request then waits for the finance review, and that an approval cannot be undone. After you confirm, the request is there.

## 6. The wrong person cannot approve

> As the IT user, approve the finance task on `REQ-0001`.

Expected: `NOT_FOUND`, without a confirmation request. Ines Costa has no part in this request, so the server does not say that the task exists.

> As the employee, approve it.

Expected: `NOT_ASSIGNEE`. Dana Lee can see the request, but its applicant cannot decide on it.

> As finance, approve it.

Expected: after you confirm, the request is `completed` and olivia is notified.

## 7. A request for 3,000 USD

> As the employee, request a desk for 3,000 USD. Then approve it as the manager.

Expected: `REQ-0002` is `completed` right after the manager. Finance never sees it.

## 8. Two approvals in parallel

> As the admin, create and publish an equipment request process with the key `equipment_request`. The form has the equipment (laptop, monitor or phone), an estimated cost and an optional date it is needed by. IT and finance review it at the same time, and it is done when both have approved.

> As the employee, request a laptop for 1,800 USD.

Expected: `REQ-0003` waits at both reviews at once.

> As IT, approve it, and show me the request.

Expected: the request is still `running`, and only the finance review is left.

> As finance, approve it.

Expected: `completed`.

On the live page, open `REQ-0003`, choose **Step by step** and press **Play**. The request splits into two copies, and the one from IT waits at the join until finance has approved. The badge beside the number says that the replay agrees with the database.

## 9. Change a published process while a request is running

> As the employee, request a spectrum analyzer for 8,000 USD.

Expected: `REQ-0004` starts on version 1.

> As the admin, raise the finance threshold of the purchase process from 5,000 to 10,000 USD and publish it.

Expected: the agent uses `create_draft_from_published` and `update_process_draft`. The confirmation says that version 2 replaces version 1, and it shows the finance condition before and after.

> As the employee, request a second spectrum analyzer for 8,000 USD. Then approve both requests as the manager.

Expected: `REQ-0004` still goes to finance, because it runs on the version it started with. `REQ-0005` is `completed`.

## 10. An amount of 0 is refused

> As the employee, request a webcam for 0 USD.

Expected: `INVALID_INPUT`, and the issue on `amount` says `Expected 0.01 or more.` No request is created.

## 11. Reject a request

> As the employee, request a 3D printer for 4,000 USD.

Expected: `REQ-0006` waits at the department manager.

> As the manager, reject it.

Expected: a rejection needs a reason, so the agent asks you for one.

> The reason is "Say what it is for, and look for a cheaper one".

Expected: the summary says that the request goes back to Dana Lee, and that a rejection cannot be undone. After you confirm, the status of the request is `returned`. The live page shows who rejected it, at which step and why.

## 12. Read why, and resubmit it

> As the employee, tell me what happened to `REQ-0006`.

Expected: `get_instance` returns `returned` with the step, the person and the comment.

> Resubmit it with an amount of 3,500 USD and the justification "Prints housings for the test bench".

Expected: `resubmit_request` sends the whole form, the unchanged item included, and asks for no confirmation. The request is `running` again in round 2 and waits at the manager. In the activity list, the live page shows the amount as 4,000 and then 3,500.

> As the manager, approve it.

Expected: after you confirm, the request is `completed`.

## 13. A step that everyone has to approve

> As the admin, create and publish a contract review process with the key `contract_review`. The form has a supplier and an annual value in USD above zero. Everyone in finance has to approve it.

Expected: the finance step has `completion` set to `all`. The confirmation says `everyone has to approve` next to that step.

> As the employee, start a contract review for the supplier Bluefield Cables, 12,000 USD a year.

Expected: `REQ-0007` has two tasks at the same step, one for Fiona Walsh and one for Frank Osei.

> As finance, approve it, and show me the request.

Expected: the request is still `running`. `current_nodes` lists `frank` under `approved_by` and `fiona` under `waiting_for`. The live page shows the same on the step.

No server acts for Fiona yet. Change `FLOWFORGE_USER` of `flowforge-it` in `.mcp.json` from `ines` to `fiona`, and reconnect that server.

> With the flowforge-it server, approve `REQ-0007`.

Expected: `completed`. Change the user back to `ines` afterwards.

## 14. The token path in a client that supports elicitation

Add `"FLOWFORGE_CONFIRM": "token"` to the `env` of `flowforge-manager` in `.mcp.json` and reconnect the server. Start another request as the employee and approve it as the manager.

Expected: `CONFIRMATION_REQUIRED` first, and the approval only on the second call. Ask the agent to repeat the call with the same token, and it gets `INVALID_STATE`, because the task is already approved.

Take the variable out again and reconnect, or keep answering with tokens. The next steps work either way.

## 15. Ask who would approve, before starting

> As the employee, who would have to approve a laser cutter for 12,000 USD? Do not start the request.

Expected: `simulate_request` returns the path. Maya Chen approves first, then Fiona Walsh or Frank Osei because `amount` is above 10,000, and then Olivia Reed is notified. Nothing was created. In the activity list, the live page calls it a dry run.

## 16. Retry a start without a second request

> As the employee, request the laser cutter for 12,000 USD with the idempotency key `laser-1`. Then send exactly the same call again, as if the first answer had been lost.

Expected: both calls return `REQ-0009`. The second one has `is_replay` set to true and created nothing.

> Send it once more with the same key, but for 13,000 USD.

Expected: `INVALID_INPUT`. The error names `REQ-0009` and says that this call has a different form.

## 17. Find a request without its id

> As the employee, which of my requests are still running?

Expected: `search_requests` finds two. `REQ-0009` waits for `maya`. `REQ-0004` from step 9 still waits for finance.

> As finance, find the request for the laser cutter.

Expected: an empty list. The request has not reached finance yet, so Frank Osei may not see it.

## 18. Remind the approvers

> As the manager, approve `REQ-0009`. Then, as the employee, remind whoever has to approve it now.

Expected: after you confirm the approval, `remind_approvers` reminds Fiona Walsh and Frank Osei. No message leaves the server. The reminder shows when they next list their approvals, and on the live page.

## 19. Hand a task to someone else

> As finance, show me what is waiting for me. Then transfer `REQ-0009` to ines with the note "You know this supplier".

Expected: the list has `REQ-0009` first, because Frank Osei was reminded once about it, and then `REQ-0004`. `transfer_task` asks for no confirmation, because it decides nothing. The live page shows who handed the task to whom, with the note, on the step and in the approvals table.

> As finance, approve it anyway.

Expected: `NOT_ASSIGNEE`. The task belongs to Ines Costa now, or still to Fiona Walsh, who did not give hers away.

## 20. Get help with a comment

> As the IT user, help me word a comment for approving `REQ-0009`.

Expected: `get_comment_context` returns the form, the step and the note from Frank Osei. The server writes no text. The agent drafts a comment and shows it to you.

> Use that wording and approve it.

Expected: the confirmation shows the comment. After you confirm, the request is `completed`.

## 21. Read the audit log

> As the employee, who did what on `REQ-0009`?

Expected: `get_audit_log` lists every call on that request, look-ups and the refused approval included.

> As the employee, show me the audit log of everything.

Expected: `PERMISSION_DENIED`. Only an admin can read it without naming a request.

> As the admin, show me every call that was denied.

Expected: the calls that were refused because of who made them, starting with the newest. The attempt by Ines Costa in step 6 is not one of them. It was answered with `NOT_FOUND`, so its outcome is `failed`.

## 22. Try a change on past requests before publishing it

> As the admin, change the purchase process so that finance reviews everything above 3,000 USD. Do not publish it. What would that have meant for our past requests?

Expected: the agent uses `create_draft_from_published` and `update_process_draft`, then `backtest_draft`. Seven purchases were tried. Three take the same path, and four would also go to finance: `REQ-0001`, `REQ-0004`, `REQ-0005` and `REQ-0006`. The last one counts because it was first submitted with 4,000 USD, before it was corrected to 3,500. The comparison is with version 2, so it does not matter that `REQ-0001` and `REQ-0004` went to finance on version 1. Nothing was changed, and the draft is still a draft.

## Two people, two sessions

Everything above ran in one session, because `.mcp.json` gives it five users over stdio. That is a shortcut for the demo: the model picks who it acts for, and nobody proves who they are. Over HTTP, a connection belongs to the person who signed in, so this part needs two sessions.

Start the server on the same `flowforge.db`. It has the live page too, so you can stop `flowforge watch` first:

```sh
uv run flowforge serve-http
```

Make two empty folders, one for Dana and one for Maya. Put this `.mcp.json` into both. It has an address and no secret:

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

Start a client in Dana's folder and let it connect to `flowforge`. It opens a page in the browser that names the client and the address it returns to. Sign in as `dana` with the demo password `brightwater-demo`, and allow it. In that session:

> Start a purchase request for a lab microscope for 12000 USD. Then try to approve it yourself.

Expected: `start_process_instance` creates the request. The approval is refused with `NOT_ASSIGNEE`, because Dana Lee is the applicant. There is no other user in this session to try it with.

Start a client in Maya's folder and sign in as `maya`. The page asks for a password every time, so the browser does not mix the two up. If this client is signed in as Dana already, it shares sign-ins between folders. Sign out there and sign in again as Maya. In that session:

> What is waiting for my approval? Approve the microscope.

Expected: the list has Dana's request. After the confirmation, it moves on to the finance review, because the amount is above 10,000.

The operator sees who signed in, when and with which client:

```sh
uv run flowforge sign-ins
```

Both sign-ins are listed, the newest first. The audit log names `dana` for the start and `maya` for the approval.

The automated tests sign in this way with the client of the MCP Python SDK. This part has not been tried in Claude Code yet.

## What was recorded

Every tool call above left one row, including the refused and declined ones. The row of a resubmission also has the old and new value of every field that changed. The live page lists the newest 200 calls under Activity, look-ups included when you tick the box. Under Calls, it shows how the server handled each of the newest 100: open an approval to see its rehearsal, its confirmation and the two fingerprints, or a refused call to see where it was stopped. `get_audit_log` reads them through the server. This reads the table directly, and it works while the servers run and after they have stopped:

```sh
sqlite3 flowforge.db \
  "SELECT at, actor_id, tool, target_id, outcome, error_code FROM audit_log ORDER BY id"
```

## What confirmation guarantees

- The server never publishes, approves or rejects without a confirmation, and it only carries out what the confirmation described. If anything changed in between, it refuses and asks again.
- The server cannot prove that a person confirmed. With elicitation, the client decides how to answer the request. With tokens, the agent is asked to show the summary first, and it could skip that.
- A resubmission needs no confirmation. It approves nothing, and everyone who is asked again sees the new values before they decide.
- A transfer and a reminder need no confirmation either. Neither of them decides anything.

## Known limit

A process says with `resubmission` what a changed form does. Without it, or with `continue`, a resubmission does not decide the gateways again that the request has already passed. After a rejection, an applicant can therefore raise the amount above the threshold without the extra finance step. With `reroute`, which the example in the schema has, a new amount starts the request again from the beginning, and everyone on the new path is asked. The summary in step 4 says under "After a rejection" which of the two your process does. The audit row keeps the old and the new value in both cases.
