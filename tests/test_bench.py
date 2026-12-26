"""The load tests: their data is what the product would store, and they never touch other data."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from databases import dump

from bench import crowd, dataset, load, pictures, race, seed, stats
from bench.callers import answer
from bench.dataset import GIGABYTE, Dataset, Refused
from flowforge.store import load_directory

ROOT = Path(__file__).parent.parent
STATS = "audit_log_stats: "
OUTBOX = "outbox: "


def without_durations(made: Dataset) -> list[str]:
    """Everything that is stored, except what is never the same twice: how long each call took, and
    the random ids of the deliveries."""
    return [line for line in dump(made.database) if not line.startswith((STATS, OUTBOX))]


def test_the_seeded_rows_are_those_that_the_tools_store_for_the_same_calls(tmp_path: Path) -> None:
    calls: list[seed.Call] = []
    seeded, replayed = Dataset(tmp_path / "seeded"), Dataset(tmp_path / "replayed")
    seeded.directory.mkdir()
    replayed.directory.mkdir()
    statuses = seed.fill(seeded, 7, 150, 1500, calls)

    seed.found(replayed, 7)
    store = replayed.store()
    with store.read() as tx:
        directory = load_directory(tx)
    for call in calls:
        result = answer(store, directory.principal(call.actor), call.at, call.tool, call.arguments)
        assert result.ok != isinstance(call.answer, Exception), (call, result.error)

    assert set(statuses) == {"completed", "running", "returned"}
    done = {call.tool for call in calls}
    assert {"transfer_task", "reject_request", "resubmit_request", "remind_approvers"} <= done
    assert len(calls) + 2 * len(seed.PROCESSES) == 1500
    assert sorted(without_durations(seeded)) == sorted(without_durations(replayed))
    # The seed tool measures no call of the past and leaves nothing to send, as in a file from
    # before there were durations and deliveries.
    assert sum(line.startswith(STATS) for line in dump(replayed.database)) == 1500


def test_the_same_seed_makes_the_same_dataset(tmp_path: Path) -> None:
    dumps = []
    for name in ("first", "second"):
        made = Dataset(tmp_path / name)
        made.directory.mkdir()
        seed.fill(made, 7, 30, 300)
        dumps.append(without_durations(made))
    assert dumps[0] == dumps[1]


# --- Guards ---


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stands in for the repository, with the database of the owner in it."""
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "flowforge.db").write_text("owned")
    monkeypatch.setattr(dataset, "ROOT", root)
    monkeypatch.setattr(dataset, "_main_checkout", lambda: None)
    return root


def linked_directory(checkout: Path, elsewhere: Path) -> Path:
    link = elsewhere / "link"
    link.symlink_to(checkout)
    return link


def linked_file(checkout: Path, elsewhere: Path) -> Path:
    (elsewhere / "flowforge.db").symlink_to(checkout / "flowforge.db")
    return elsewhere


def second_name(checkout: Path, elsewhere: Path) -> Path:
    (elsewhere / "flowforge.db").hardlink_to(checkout / "flowforge.db")
    return elsewhere


@pytest.mark.parametrize(
    "target",
    [lambda checkout, _: checkout, linked_directory, linked_file, second_name],
    ids=["the root", "a linked directory", "a linked file", "a second name"],
)
@pytest.mark.parametrize("use", [dataset.new_dataset, dataset.existing_dataset])
def test_the_database_of_the_owner_is_refused(
    checkout: Path, tmp_path: Path, target: Any, use: Any
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(Refused, match="demo database of the owner"):
        use(target(checkout, elsewhere))
    assert (checkout / "flowforge.db").read_text() == "owned"


def test_the_main_checkout_of_this_worktree_is_refused_too() -> None:
    main = dataset._main_checkout()
    if main is None:
        pytest.skip("this copy of the repository has no git directory")
    for root in (ROOT, main):
        with pytest.raises(Refused, match="demo database of the owner"):
            dataset.check_target(root)


def test_a_dataset_does_not_go_into_a_git_checkout(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(Refused, match="inside the git checkout"):
        dataset.new_dataset(tmp_path / "some" / "where")
    assert not (tmp_path / "some").exists()


def test_only_a_directory_that_the_seed_tool_made_is_loaded_or_deleted(tmp_path: Path) -> None:
    (tmp_path / "flowforge.db").write_text("someone's data")
    with pytest.raises(Refused, match="did not make it"):
        dataset.existing_dataset(tmp_path)
    with pytest.raises(Refused, match="did not make it"):
        dataset.delete(Dataset(tmp_path))
    with pytest.raises(Refused, match="not empty"):
        dataset.new_dataset(tmp_path)
    assert (tmp_path / "flowforge.db").exists()


def test_a_projection_above_the_cap_or_a_tenth_of_the_free_space_is_refused() -> None:
    dataset.check_projection(4 * GIGABYTE, free=100 * GIGABYTE, cap=5 * GIGABYTE)
    with pytest.raises(Refused, match="cap is 5.00 GB.*--max-gb"):
        dataset.check_projection(6 * GIGABYTE, free=100 * GIGABYTE, cap=5 * GIGABYTE)
    with pytest.raises(Refused, match="more than 10% of the 30.00 GB"):
        dataset.check_projection(4 * GIGABYTE, free=30 * GIGABYTE, cap=5 * GIGABYTE)


def run_seed(*options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "bench.seed", *options], cwd=ROOT, capture_output=True, text=True
    )


def test_the_seed_command_refuses_above_the_cap_and_leaves_nothing(tmp_path: Path) -> None:
    target = tmp_path / "data"
    refused = run_seed("--scale", "0.01", "--max-gb", "0.001", "--dir", str(target))
    assert refused.returncode == 1
    assert "Projected from a sample" in refused.stderr
    assert "the cap is 0.00 GB" in refused.stderr
    assert not target.exists()


def test_the_seed_command_deletes_its_dataset_unless_it_is_kept(tmp_path: Path) -> None:
    target = tmp_path / "data"
    assert run_seed("--scale", "0.001", "--dir", str(target)).returncode == 0
    assert not target.exists()
    assert run_seed("--scale", "0.001", "--dir", str(target), "--keep").returncode == 0
    assert (
        not (target / "flowforge.db-wal").exists()
        or not (target / "flowforge.db-wal").stat().st_size
    )
    assert dataset.existing_dataset(target).manifest.requests == 100


@pytest.mark.parametrize("mode", ["direct", "http"])
def test_one_contender_wins_each_race(tmp_path: Path, mode: Any) -> None:
    made = seed.make(tmp_path / "data", seed=7, scale=0.001, cap=GIGABYTE)
    report = race.race_report(made, mode, runs=1)["races"]
    for name, outcome in report.items():
        assert outcome["winners_of_each_run"] == [1], (name, outcome["by_code"])
        assert outcome["winners_in_database_of_each_run"] == [1], name
    codes = [outcome["by_code"] for outcome in report.values()]
    assert codes == [{"INVALID_STATE": 99, "ok": 1}, {"ok": 50}, {"INVALID_STATE": 15, "ok": 1}]


def test_callers_of_several_servers_race_for_one_database(tmp_path: Path) -> None:
    made = seed.make(tmp_path / "data", seed=7, scale=0.001, cap=GIGABYTE)
    report = race.race_report(made, "http", runs=1, approvals=30, starts=20, servers=2)["races"]
    assert [outcome["misses_of_each_run"] for outcome in report.values()] == [[[]]] * 3
    codes = [outcome["by_code"] for outcome in report.values()]
    assert codes == [{"INVALID_STATE": 29, "ok": 1}, {"ok": 20}, {"INVALID_STATE": 15, "ok": 1}]


def test_a_report_does_not_have_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["race", "--url", "postgresql+psycopg://me:secret@host/data"])
    assert stats.arguments_without_password() == "--url postgresql://host/data"


@pytest.mark.parametrize("mode", ["direct", "http"])
def test_the_mixed_load_reads_starts_and_approves_without_errors(tmp_path: Path, mode: Any) -> None:
    made = seed.make(tmp_path / "data", seed=7, scale=0.005, cap=GIGABYTE)
    report = load.mixed_report(made, mode, 7, clients=8, reads=0.5, seconds=1, runs=1)
    assert report["all"]["by_code"].keys() == {"ok"}
    assert {"approve_request", "start_process_instance"} <= report["operations"].keys()
    assert {"get_instance", "list_pending_approvals"} <= report["operations"].keys()


def test_a_crowd_that_never_pauses_gets_only_answers(tmp_path: Path) -> None:
    made = seed.make(tmp_path / "data", seed=7, scale=0.001, cap=GIGABYTE)
    report = crowd.crowd_report(made, threads=32, seconds=0.5)
    assert report["by_code"].keys() == {"ok"}
    assert report["logged"]["calls_without_an_audit_row"] == 0


# --- Pictures ---


@pytest.mark.parametrize("missing", ["ffmpeg", "Chrome"])
def test_the_pictures_name_the_program_that_is_missing(
    missing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = {"ffmpeg": "/bin/ffmpeg"} if missing == "Chrome" else {}
    monkeypatch.setattr(pictures.shutil, "which", found.get)
    monkeypatch.setattr(sys, "argv", ["bench.pictures", "--out", str(tmp_path / "out")])
    with pytest.raises(SystemExit, match=f"{missing} is missing. Install"):
        pictures.main()
    assert not (tmp_path / "out").exists()
