"""Splitting help-center articles into chunks by heading (DESIGN.md §7.1).

Each heading section becomes a chunk, labelled with its heading path ("Return policy >
Return shipping"). Sections under MIN_TOKENS are merged with the next one so that no
chunk is a stray sentence; sections over MAX_TOKENS are split between paragraphs, so a
table or list is never cut in half. Navigation sections ("Related articles") are dropped.
"""

import re
from dataclasses import dataclass

MIN_TOKENS = 50
MAX_TOKENS = 800
SKIPPED_SECTIONS = frozenset({"related articles"})
PATH_SEPARATOR = " > "

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class Chunk:
    heading_path: str
    text: str
    token_count: int


@dataclass
class _Section:
    path: list[str]
    body: str

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.body)


def estimate_tokens(text: str) -> int:
    """About four characters per token for English text; close enough for sizing chunks."""
    return max(1, len(text) // 4)


def chunk_markdown(markdown: str) -> list[Chunk]:
    groups = _group_small(_sections(markdown))
    chunks = []
    for group in groups:
        path = _common_prefix([section.path for section in group])
        text = _render(group, len(path))
        for piece in _split_large(text):
            chunks.append(
                Chunk(
                    heading_path=PATH_SEPARATOR.join(path),
                    text=piece,
                    token_count=estimate_tokens(piece),
                )
            )
    return chunks


def _sections(markdown: str) -> list[_Section]:
    sections: list[_Section] = []
    path: list[tuple[int, str]] = []  # (heading level, title)
    lines: list[str] = []

    def flush() -> None:
        body = "\n".join(lines).strip()
        titles = [title for _, title in path]
        skipped = bool(titles) and titles[-1].lower() in SKIPPED_SECTIONS
        if body and not skipped:
            sections.append(_Section(path=titles, body=body))
        lines.clear()

    for line in markdown.splitlines():
        match = _HEADING.match(line)
        if match is None:
            lines.append(line)
            continue
        flush()
        level = len(match.group(1))
        while path and path[-1][0] >= level:
            path.pop()
        path.append((level, match.group(2)))
    flush()
    return sections


def _group_small(sections: list[_Section]) -> list[list[_Section]]:
    """Merge each small section with the sections after it until the group is big enough."""
    groups: list[list[_Section]] = []
    current: list[_Section] = []
    for section in sections:
        current.append(section)
        if sum(s.tokens for s in current) >= MIN_TOKENS:
            groups.append(current)
            current = []
    if current:
        # A small last group joins the one before it, if they fit together.
        if groups and sum(s.tokens for s in groups[-1] + current) <= MAX_TOKENS:
            groups[-1].extend(current)
        else:
            groups.append(current)
    return groups


def _common_prefix(paths: list[list[str]]) -> list[str]:
    prefix = paths[0]
    for path in paths[1:]:
        length = 0
        while length < min(len(prefix), len(path)) and prefix[length] == path[length]:
            length += 1
        prefix = prefix[:length]
    return prefix


def _render(group: list[_Section], common: int) -> str:
    """Join a group's sections, keeping the headings that the shared path doesn't cover."""
    parts = []
    for section in group:
        if len(section.path) > common:
            parts.append(f"{'#' * len(section.path)} {section.path[-1]}\n\n{section.body}")
        else:
            parts.append(section.body)
    return "\n\n".join(parts)


def _split_large(text: str) -> list[str]:
    if estimate_tokens(text) <= MAX_TOKENS:
        return [text]
    pieces: list[str] = []
    current: list[str] = []
    for paragraph in text.split("\n\n"):
        if current and estimate_tokens("\n\n".join([*current, paragraph])) > MAX_TOKENS:
            pieces.append("\n\n".join(current))
            current = []
        current.append(paragraph)
    if current:
        pieces.append("\n\n".join(current))
    return pieces
