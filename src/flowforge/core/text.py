import re

# Characters that show nothing although str.isprintable() accepts them.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)


def is_readable(character: str) -> bool:
    """Whether a reader sees this character, or the gap that a plain space leaves."""
    return character.isprintable() and not _INVISIBLE.match(character)


def is_blank(text: str) -> bool:
    """Whether a reader sees nothing at all, although the text may have characters."""
    return not any(is_readable(character) and not character.isspace() for character in text)
