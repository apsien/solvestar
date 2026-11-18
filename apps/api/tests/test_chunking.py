"""Chunking by heading: section boundaries, merging small sections, splitting large ones."""

import pytest
from kb_fakes import load_articles

from solvestar_api.retrieval.chunking import MAX_TOKENS, MIN_TOKENS, chunk_markdown


@pytest.mark.parametrize("store", ["outdoor", "home"])
def test_real_articles(store: str) -> None:
    for article in load_articles(store):
        chunks = chunk_markdown(article.body)

        assert chunks, article.id
        for chunk in chunks:
            assert chunk.heading_path.startswith(article.title)
            assert chunk.token_count <= MAX_TOKENS
            assert "Related articles" not in chunk.text
        if len(chunks) > 1:
            assert all(chunk.token_count >= MIN_TOKENS for chunk in chunks), article.id


def test_tables_stay_whole() -> None:
    policy = next(a for a in load_articles("outdoor") if a.id == "return-policy")

    [shipping] = [c for c in chunk_markdown(policy.body) if "| Reason |" in c.text]

    assert "$6.95, deducted from your refund |" in shipping.text


def test_sections_and_heading_paths() -> None:
    long_text = "Words about returns. " * 15
    markdown = f"# Guide\n\n## Returns\n\n{long_text}\n\n### Labels\n\n{long_text}\n"

    chunks = chunk_markdown(markdown)

    assert [c.heading_path for c in chunks] == ["Guide > Returns", "Guide > Returns > Labels"]
    assert chunks[0].text == long_text.strip()


def test_small_sections_merge_with_the_next() -> None:
    long_text = "Words about returns. " * 15
    markdown = f"# Guide\n\nShort intro.\n\n## Returns\n\n{long_text}\n"

    [chunk] = chunk_markdown(markdown)

    assert chunk.heading_path == "Guide"
    assert chunk.text == f"Short intro.\n\n## Returns\n\n{long_text.strip()}"


def test_small_last_section_joins_the_previous() -> None:
    long_text = "Words about returns. " * 15
    markdown = f"# Guide\n\n## Returns\n\n{long_text}\n\n## Note\n\nShort.\n"

    [chunk] = chunk_markdown(markdown)

    assert chunk.text.endswith("## Note\n\nShort.")


def test_large_sections_split_between_paragraphs() -> None:
    paragraph = "A sentence about warranty coverage. " * 40  # ~360 tokens
    markdown = "# Warranty\n\n" + "\n\n".join([paragraph.strip()] * 5)

    chunks = chunk_markdown(markdown)

    assert len(chunks) == 3
    assert all(c.token_count <= MAX_TOKENS for c in chunks)
    assert all(c.heading_path == "Warranty" for c in chunks)
