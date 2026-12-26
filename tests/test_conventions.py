"""Rules of this project that no other test would notice being broken."""

import json
import re
import sqlite3
from pathlib import Path

import pytest

from flowforge.policy import ADMIN_ONLY, POLICY
from flowforge.store import Store

ROOT = Path(__file__).parent.parent
STORED_SCHEMA = Path(__file__).parent / "stored_schema.json"

CHINESE = re.compile(r"[\u3400-\u9fff]+")
ENGLISH_ONLY = [
    "src/**/*",
    "bench/*.py",
    "evals/*",
    "tests/*.py",
    "scripts/*",
    ".github/workflows/*.yml",
    "README.md",
    "AGENTS.md",
    "docs/**/*.md",
    "Dockerfile",
]
TEXT_SUFFIXES = {".py", ".js", ".html", ".css", ".json", ".md", ".svg", ".yml", ""}
CHINESE_ON_PURPOSE = {
    "src/flowforge/web/static/index.html": {"这个页面需要"},
    "tests/test_usecases.py": {"审批"},
}
BOTH_LANGUAGES = {
    "src/flowforge/signin/words.py",
    "src/flowforge/web/static/words.js",
    "tests/test_conventions.py",
}


@pytest.mark.sqlite(reason="PostgreSQL has no files from older code yet")
def test_a_table_that_a_database_file_may_already_have_is_never_changed(
    store: Store, path: Path
) -> None:
    """There are no migrations: an old file keeps its tables as they were created."""
    with sqlite3.connect(path) as connection:
        now = dict(
            connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
            )
        )
    stored = json.loads(STORED_SCHEMA.read_text("utf-8"))
    changed = sorted(name for name in stored if now.get(name) != stored[name])
    assert changed == [], (
        f"{changed} differ from {STORED_SCHEMA.name}. A database file made by older code keeps "
        "the old table, so the new code would not work on it. Put the new columns in a new table."
    )
    new = sorted(now.keys() - stored.keys())
    assert new == [], (
        f"{new} are new. Add them to {STORED_SCHEMA.name} as they are, so that they cannot "
        "change later either."
    )


def test_code_and_the_english_documents_have_no_chinese() -> None:
    found: dict[str, set[str]] = {}
    for pattern in ENGLISH_ONLY:
        for path in sorted(ROOT.glob(pattern)):
            name = path.relative_to(ROOT).as_posix()
            if path.is_file() and path.suffix in TEXT_SUFFIXES and name not in BOTH_LANGUAGES:
                words = set(CHINESE.findall(path.read_text("utf-8")))
                if words:
                    found[name] = words
    assert found == CHINESE_ON_PURPOSE, (
        "Code, comments, tool texts, tests, README.md and docs/ are in English. "
        "Chinese for the live page belongs in web/static/words.js, and for the sign-in page in "
        "signin/words.py."
    )


def test_the_sign_in_page_has_the_colours_of_the_live_page() -> None:
    def colours(name: str) -> set[tuple[str, str]]:
        text = (ROOT / "src/flowforge" / name).read_text("utf-8")
        return set(re.findall(r"^  (--[\w-]+): (oklch.*);$", text, re.M))

    copied = colours("signin/page.css")
    assert copied and copied <= colours("web/static/style.css")


def test_the_readme_lists_every_tool_and_marks_those_for_admins() -> None:
    rows = re.findall(r"^\| `(\w+)`( \(admin\))? \|", (ROOT / "README.md").read_text("utf-8"), re.M)
    assert {name: bool(admin) for name, admin in rows} == {
        name: roles == ADMIN_ONLY for name, roles in POLICY.items()
    }


def test_the_prd_names_every_tool() -> None:
    prd = (ROOT / "PRD.md").read_text("utf-8")
    assert [name for name in POLICY if f"`{name}`" not in prd] == []
