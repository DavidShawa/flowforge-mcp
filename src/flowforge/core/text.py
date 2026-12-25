import re
import unicodedata

# Characters that show nothing although str.isprintable() accepts them.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)


MAX_NAME = 100
_MOST_READ = 1000  # of a name, which can be as long as a message
_MOST_MARKS = 5  # above and below one letter. Burmese can need that many
_JOINERS = "\u200c\u200d"  # stand inside a word of an Indic script, so no gap may take their place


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
    shown = "".join(
        character if is_readable(character) else " "
        for character in start
        if character not in _JOINERS
    )
    shown = " ".join(_without_piles(shown).split())[:MAX_NAME].strip()
    return None if is_blank(shown) else shown


def _without_piles(text: str) -> str:
    """Leaves out a combining mark that has no letter to stand on, because it would change the text
    in front of the name, and those that would pile up on one letter."""
    kept: list[str] = []
    has_letter = False
    piled = 0
    for character in text:
        category = unicodedata.category(character)
        if not category.startswith("M"):
            has_letter, piled = not character.isspace(), 0
        elif not has_letter:
            continue
        elif category != "Mc":  # which takes a place of its own in the line
            piled += 1
            if piled > _MOST_MARKS:
                continue
        kept.append(character)
    return "".join(kept)
