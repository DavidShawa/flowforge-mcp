"""Has a model do the tasks: python -m evals --model claude-opus-5-6 --out report.json

Exits with 0 when every task passed, 1 when one failed, and 2 when no model did all of the tasks.
"""

import argparse
import json
import os
import signal
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import anyio

from evals import claude
from evals.conversation import Model, ModelUnavailable
from evals.report import as_json, as_table
from evals.runner import Result, run_task
from evals.scripts import MISTAKES, RIGHT, Scripted
from evals.tasks import TASKS, Task

NO_MODEL = 2
NO_KEY = """No model was run, so there is no result.
Set ANTHROPIC_API_KEY to run the tasks with a model. evals/README.md has the command.
To try the runner and the scoring without a model, add --script right."""


async def _run(
    tasks: Sequence[Task], model_for: Callable[[Task], Model]
) -> tuple[list[Result], str | None]:
    """The results, and why the run was given up before the last task, if it was."""
    results: list[Result] = []
    for task in tasks:
        print(f"{task.name} ...", file=sys.stderr, flush=True)
        try:
            results.append(await run_task(task, model_for(task)))
        except ModelUnavailable as error:
            return results, f"Given up at {task.name}. {error}"
    return results, None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    parser.add_argument("--model", help="the id of a Claude model, such as claude-opus-5-6")
    parser.add_argument("--effort", choices=claude.EFFORTS, default="medium")
    parser.add_argument(
        "--task",
        action="append",
        choices=[task.name for task in TASKS],
        help="only this task. Repeat it for more",
    )
    parser.add_argument(
        "--script",
        choices=["right", *MISTAKES],
        help="play a script instead of asking a model. A mistake has its own task",
    )
    parser.add_argument("--out", type=Path, help="write the report as JSON to this file")
    options = parser.parse_args(argv)

    tasks = [task for task in TASKS if options.task is None or task.name in options.task]
    model_for: Callable[[Task], Model]
    if options.script:
        if mistake := MISTAKES.get(options.script):
            tasks = [task for task in TASKS if task.name == mistake.task]
            wrong = mistake.script
            model_for = lambda task: Scripted(wrong)  # noqa: E731
        else:
            model_for = lambda task: Scripted(RIGHT[task.name])  # noqa: E731
    else:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            print(NO_KEY, file=sys.stderr)
            return NO_MODEL
        if not options.model:
            parser.error("--model is missing, for example --model claude-opus-5-6")
        try:
            asked = claude.connect(key, options.model, options.effort)
        except ModelUnavailable as error:
            print(f"No model was run. {error}", file=sys.stderr)
            return NO_MODEL
        model_for = lambda task: asked  # noqa: E731

    # A kill unwinds like Ctrl-C, so that the server is still stopped and its database deleted.
    signal.signal(signal.SIGTERM, lambda number, _frame: sys.exit(128 + number))
    results, given_up = anyio.run(_run, tasks, model_for)

    print(as_table(results))
    if options.out:
        report = as_json(
            results,
            model=None if options.script else options.model,
            effort=None if options.script else options.effort,
            script=options.script,
            given_up=given_up,
        )
        options.out.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    if given_up:
        print(f"\n{given_up}", file=sys.stderr)
        return NO_MODEL
    if options.script:
        print(f"\nNo model was run. This was the script {options.script!r}.")
        return NO_MODEL
    return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
