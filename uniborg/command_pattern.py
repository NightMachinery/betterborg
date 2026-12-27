"""Pieces of the patterns of bot commands.

Telethon tries a handler's pattern on every message, before the handler's own
checks, so a pattern must fail fast on any text of 4,096 characters.
"""

#: `(?:\s+(.*))?` with only one way to match: the spaces run up to the argument,
#: and the argument to the end of its line. Without these two limits, `\s*$`
#: after it makes the search try every split of a long run of spaces.
_LINE_ARGUMENT = r"(?:\s+(?!\s)({name}.*)(?![^\n]))?"


def line_argument(name: str = "") -> str:
    """An optional argument, up to the end of its line, as the group NAME or a number."""
    return _LINE_ARGUMENT.format(name=f"?P<{name}>" if name else "")


LINE_ARGUMENT = line_argument()
