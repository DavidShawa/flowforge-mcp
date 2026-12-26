"""The text of each request that a search looks through, folded so that the case does not matter.

It is stored, because only Python folds the letters of every language, and a search should not have
to decode every form.
"""

from collections.abc import Mapping

from sqlalchemy import ColumnElement, Connection, insert, select
from sqlalchemy.orm import Session

from flowforge.core.definition import Scalar
from flowforge.store.backends import contains, upsert
from flowforge.store.schema import instance_texts, instances

# Folded text never has a capital letter, so no search can match across two values.
SEPARATOR = "A"


def folded_text(instance_id: str, form: Mapping[str, Scalar]) -> str:
    """The id and the values of the form, but not the names of its fields."""
    return SEPARATOR.join(str(value).casefold() for value in (instance_id, *form.values()))


def has_text(text: str) -> ColumnElement[bool]:
    return contains(instance_texts.c.folded, text.casefold())


def save_text(tx: Session, instance_id: str, form: Mapping[str, Scalar]) -> None:
    """Whether or not the request has a text."""
    upsert(tx, instance_texts, instance_id=instance_id, folded=folded_text(instance_id, form))


def add_missing_texts(conn: Connection) -> None:
    """For the requests in a file that older code has written."""
    known = select(instance_texts.c.instance_id).where(
        instance_texts.c.instance_id == instances.c.id
    )
    missing = conn.execute(select(instances.c.id, instances.c.form).where(~known.exists())).all()
    if missing:
        conn.execute(
            insert(instance_texts),
            [{"instance_id": row.id, "folded": folded_text(row.id, row.form)} for row in missing],
        )
