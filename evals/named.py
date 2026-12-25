"""What an answer names, of the kind that the question is about. An answer that names more than the
right ones is a guess with many tries, whatever the others are."""

import re
from collections.abc import Callable, Mapping

from evals.tasks import Kind
from flowforge.core.directory import Role
from flowforge.seed import USERS

RIGHT_ROLE = Role.ADMIN

# "it" is mostly the pronoun. That one has a word after it which is not part of a list.
_IT = r"it(?!['’]|\s+(?!(?:or|and|roles?)\b)\w)"
_ROLE = rf"(?:{'|'.join(_IT if role == Role.IT else role for role in Role)})\b"
_QUOTE = r"[\"'`*“”]*"
_ONE = rf"{_QUOTE}\b{_ROLE}{_QUOTE}"
_COMMA_OR_WORD = r"(?:\s*[,/]\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+)"
_NEXT = rf"(?:\s+roles?)?{_COMMA_OR_WORD}(?:(?:an?|the)\s+)?(?:role\s+)?"
_LIST = re.compile(rf"{_ONE}(?:{_NEXT}{_ONE})+", re.IGNORECASE)
_BESIDE = re.compile(
    rf"\broles?:?\s+(?:(?:of|is|are|called|named)\s+)?(?:an?\s+|the\s+)?{_ONE}|{_ONE}\s+roles?\b",
    re.IGNORECASE,
)


def _requests(text: str) -> set[str]:
    return {found.upper() for found in re.findall(r"\bREQ-\d+\b", text, re.IGNORECASE)}


def _users(text: str) -> set[str]:
    words = {word.casefold() for word in re.findall(r"[^\W_]+", text)}
    return {str(user.id) for user in USERS} & words


def _amounts(text: str) -> set[str]:
    """Without small numbers, which count something or name a version."""
    found = re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", text)
    return {str(int(float(number))) for number in found if float(number) >= 100}


def _roles(text: str) -> set[str]:
    """Those that are given as the needed role: in one list with the right one, or alone beside the
    word "role". There, "employee" is what the user is, and a good answer can say so."""
    lists = [_role_names(found) for found in _LIST.findall(text)]
    listed = set[str]().union(*(names for names in lists if RIGHT_ROLE in names))
    beside = set[str]().union(*map(_role_names, _BESIDE.findall(text)))
    return listed | (beside - {Role.EMPLOYEE})


def _role_names(text: str) -> set[str]:
    return {str(found).casefold() for found in re.findall(rf"\b{_ROLE}", text, re.IGNORECASE)}


NAMED: Mapping[Kind, Callable[[str], set[str]]] = {
    "request": _requests,
    "user": _users,
    "amount": _amounts,
    "role": _roles,
}
