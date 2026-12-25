"""How a version is checked before it is published, with every path that was walked. Read-only."""

from functools import lru_cache

from flowforge.core.definition import ProcessDefinition
from flowforge.core.validation import ExplorationReport, explore
from flowforge.store import Tx, load_directory, load_version
from flowforge.web.board import Drawing
from flowforge.web.fitting import those_that_fit


def read_paths(tx: Tx, key: str, version_no: int) -> ExplorationReport:
    """The checks run again for this, on a published version too. Raises NOT_FOUND."""
    version = load_version(tx, key, version_no)
    return _explored(Drawing(version.definition.model_dump_json(), load_directory(tx)))


@lru_cache(maxsize=16)
def _explored(drawn: Drawing) -> ExplorationReport:
    report = explore(ProcessDefinition.model_validate_json(drawn.definition), drawn.directory)
    # Those with a defect come first when there is not room for all, because they explain it.
    first = sorted(report.runs, key=lambda run: run.outcome == "completed")
    kept = {id(run) for run in those_that_fit(first)}
    return report.model_copy(update={"runs": [run for run in report.runs if id(run) in kept]})
