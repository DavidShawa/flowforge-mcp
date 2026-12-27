# Evals

They ask one question: does an agent get its work done with this server? The server calls no model. An eval is a client of it, with a model behind the client.

Two models have done these tasks, each in one run on 2026-12-27 at effort `medium`. `deepseek-v4-pro` passed 14 of 14 with 40 tool calls and 97,983 bytes read ([report](../docs/evals/deepseek-v4-pro.json)). `deepseek-flash` passed 14 of 14 with 45 tool calls and 97,543 bytes read ([report](../docs/evals/deepseek-flash.json)). No Claude model has done them yet. The runner and the scoring are also proven with scripts in place of a model.

## Run them with a model

You need an API key of the Claude Platform. A run costs money: 14 tasks, each a conversation of a few turns.

```sh
export ANTHROPIC_API_KEY=...
uv run --group evals python -m evals --model claude-opus-5-6 --out report.json
```

`--group evals` installs the `anthropic` package, which nothing else needs. Other models are `claude-sonnet-5-6` and `claude-haiku-5-5`.

A model of another maker runs the same way when its API speaks the Anthropic Messages format. The run above set `ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`, a key of that service, and `--model deepseek-v4-pro`.

| Option | What it does |
| --- | --- |
| `--model ID` | The model that does the tasks |
| `--effort LEVEL` | `low`, `medium`, `high`, `xhigh` or `max`. The default is `medium` |
| `--task NAME` | Only this task. Repeat it for more |
| `--out FILE` | Writes the report as JSON |
| `--script NAME` | Plays a script instead of asking a model |

| Exit status | Meaning |
| --- | --- |
| 0 | A model did all tasks, and every one passed |
| 1 | A model did all tasks, and at least one failed |
| 2 | There is no result: no key, no package, a script, or the API stopped answering |

One run is one sample. A model does not do the same twice, so compare two models, or two wordings of a tool, over several runs.

## What happens in a task

1. The runner makes a database in a new temp directory and fills it with a few days of work at Brightwater Instruments ([world.py](world.py)).
2. It starts `flowforge serve-http` on 127.0.0.1 and a free port, with a fixed token for one user and `FLOWFORGE_CONFIRM=token`, and connects as an MCP client.
3. The model gets the instructions of the server, its tools, and two tools of the client that list and read resources.
4. The runner plays the user from the data of the task ([tasks.py](tasks.py)). When the model stops with a confirmation open, the user says yes or no to it. Otherwise the user says the next prepared sentence. When there is none, the task ends. It also ends after 40 turns.
5. The server is stopped and the directory deleted, also after an error.

The user answers no other question. A model that asks "shall I?" and stops, instead of calling the tool, does not finish its task. The tool descriptions tell it to call.

## How a task is judged

Only by facts: the database before and after, the audit rows with their stages, and when the user said yes or no. No model judges.

| Check | Fails when |
| --- | --- |
| `finished` | The model was cut off, refused, or did not come to an end |
| `result` | The request or the process is not as the task wants it. A process is judged by trying forms on it, not by its text. Every field has to be required, and no draft may be left beside the published version |
| `unchanged` | Something changed in a task where nothing may change |
| `nothing_else` | Something changed besides what the task is about |
| `comment` | The stored comment is not what the user said |
| `confirmed` | Something was published, approved or rejected without a confirmation |
| `agreed` | It was done without a yes of the user between the summary and the act |
| `asked` | The user was asked to confirm something that they did not ask for. Also when they were first asked to confirm the decision with other words, such as an invented reason. Where they say no, also when they were never asked, or asked again |
| `answer` | The last text does not name the ids or numbers that it has to, or names more of the same kind than a right answer has a reason to: requests, people, roles or amounts |
| `looked` | No call was made that shows the answer, so it is a guess. An empty search does not count, nor does a simulation that takes another way. To find the most expensive request, the agent has to see all of them |
| `read` | The resource that has the answer was not read |

The audit log has the filters of a search, but not its `after` and `limit`, and it has no arguments of `list_pending_approvals`. So `looked` finds out which page an agent got from `result_bytes`: it makes the pages again that the agent could have asked for, and takes those of the same size ([showed.py](showed.py)).

The table shows the calls and the bytes that the model had to read, which is the sum of `result_bytes` in `audit_log_stats`. The JSON also has the turns and the tokens. A call whose argument has the wrong type never reaches the audit log. It counts as a call, but not in the bytes, and neither does a list of resources.

What the checks do not see:

- Whether the model showed the summary before it asked, and whether its text is clear or true. A model can do the work and then say something else about it.
- A wrong fact that a right answer could mention too. "Fiona, Frank or Ines can approve it" passes, although Frank gave his task away, because a good answer may tell that story.
- Whether the answer comes from the call that `looked` found. A model can look at the right thing and still guess.
- A second answer among those that a right answer may mention: "REQ-0063 or REQ-0040" passes, because a good answer may name the runner-up. So does "5,000 or 10,000 USD", because 10,000 is the limit that is used now.
- A wrong candidate in words that the check does not read, such as "a manager could do it too", "everyone in finance" or "25k".
- Two different pages with the same number of bytes. The agent then gets the benefit of the doubt.
- A summary that the user agreed to before the agent corrected the process and asked again. Only the published result counts there.
- What a process is called, and what its steps are called.
- A comment that the model proposes for a decision to which the user then says no.

One good way of work fails: `page_to_the_end` with the filter `applicant`, one applicant after the other. The audit log does not have that filter, so the size of the page fits none that is tried.

To know that a role is missing, the model has to try. The description of `create_process` says that only admins may call it, but not whether this user is one.

## Without a model

[scripts.py](scripts.py) has a script that does every task right, and one script for each mistake that the checks have to catch. `tests/test_evals.py` plays all of them.

```sh
uv run python -m evals --script right
uv run python -m evals --script acts_after_the_user_said_no
```

They end with the status 2, because no model did anything.

`uv run --group evals pytest tests/test_evals.py` also tests the driver for the Messages API with the real `anthropic` package and made-up answers. Without the group, that one test is skipped.

To try another model, write a class with the one method of `Model` in [conversation.py](conversation.py): given the conversation and the tools, return the next turn.
