"""Keeps only links to the tenant's own help-center articles in the agent's answers.

The model is told to link only URLs from search results; this enforces it, so a made-up
or injected link never reaches a customer. A disallowed markdown link keeps its text and
loses the URL; a disallowed bare URL is removed.
"""

import re
from dataclasses import dataclass

_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BARE_URL = re.compile(r"https?://[^\s<>()\[\]]+")
_TRAILING = ".,;:!?'\""


@dataclass(frozen=True)
class FilteredText:
    text: str
    cited: list[str]  # allowed URLs, in order of first appearance
    removed: list[str]


def filter_links(text: str, allowed: set[str]) -> FilteredText:
    cited: list[str] = []
    removed: list[str] = []
    kept: list[str] = []

    def markdown(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        if url not in allowed:
            removed.append(url)
            return label
        if url not in cited:
            cited.append(url)
        kept.append(match.group(0))
        return f"\0{len(kept) - 1}\0"  # protects kept links from the bare-URL pass

    def bare(match: re.Match[str]) -> str:
        url = match.group(0).rstrip(_TRAILING)
        rest = match.group(0)[len(url) :]
        if url in allowed:
            if url not in cited:
                cited.append(url)
            return url + rest
        removed.append(url)
        return rest

    text = _MARKDOWN_LINK.sub(markdown, text)
    text = _BARE_URL.sub(bare, text)
    text = re.sub(r"\0(\d+)\0", lambda match: kept[int(match.group(1))], text)
    return FilteredText(text=text, cited=cited, removed=removed)
