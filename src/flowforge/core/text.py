import re

# Characters that show nothing although str.isprintable() accepts them.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)


MAX_NAME = 100
_MOST_READ = 1000  # of a name, which can be as long as a message


def is_readable(character: str) -> bool:
    """Whether a reader sees this character, or the gap that a plain space leaves."""
    return character.isprintable() and not _INVISIBLE.match(character)


def is_blank(text: str) -> bool:
    """Whether a reader sees nothing at all, although the text may have characters."""
    return not any(is_readable(character) and not character.isspace() for character in text)


def readable_name(name: str | None) -> str | None:
    """What a client calls itself. It chose the name, and people read it on a page and in a
    terminal. None when they would see nothing."""
    start = (name or "")[:_MOST_READ]
    shown = "".join(character if is_readable(character) else " " for character in start)
    shown = " ".join(shown.split())[:MAX_NAME].strip()
    return None if is_blank(shown) else shown
