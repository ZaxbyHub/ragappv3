"""Focused behavior checks for the General Chat grounding filter."""

from general_chat.grounding import GroundingFilter
from general_chat.research import FetchedPage


def _source(source_id: int, text: str) -> tuple[int, FetchedPage]:
    return source_id, FetchedPage(
        title="Research passage",
        url="https://example.test/research",
        text=text,
    )


def _render(sources: list[tuple[int, FetchedPage]], answer: str) -> str:
    grounding = GroundingFilter(sources)
    return grounding.feed(answer, final=True)


def test_supported_named_subject_and_date_are_preserved() -> None:
    passage = (
        "NASA released the first complete set of Webb full-color images on "
        "July 12, 2022."
    )
    answer = passage + " [1]"

    rendered = _render([_source(1, passage)], answer)

    assert "NASA" in rendered
    assert "Webb" in rendered
    assert "July 12, 2022" in rendered


def test_date_match_does_not_support_an_unrelated_named_subject() -> None:
    sources = [
        _source(1, "The Rose Nebula was photographed on July 12, 2022."),
    ]
    answer = "The Carina Nebula was featured on July 12, 2022. [1]"

    rendered = _render(sources, answer)

    assert "Carina Nebula" not in rendered
    assert "July 12, 2022" not in rendered


def test_unsupported_uncited_named_subject_and_date_are_withheld() -> None:
    sources = [
        _source(1, "A separate telescope image was released on July 12, 2022."),
    ]
    answer = "NASA released Webb images on July 12, 2022."

    rendered = _render(sources, answer)

    assert "NASA" not in rendered
    assert "Webb" not in rendered
    assert "July 12, 2022" not in rendered


def test_ordinary_conversational_prose_is_left_alone() -> None:
    answer = "However, I can help organize your notes."

    rendered = _render([_source(1, "A page about unrelated astronomy facts.")], answer)

    assert rendered == answer


def test_equivalent_dates_and_report_structure_survive():
    answer = "**Key Findings**\n| Launch Date | API |\n**Launch Date:** December 25, 2021 [1]."
    for date in ("Dec. 25, 2021", "25 December 2021", "2021-12-25"):
        assert _render([_source(1, f"Launched {date}.")], answer) == answer
    assert "December 25" not in _render([_source(1, "Launched 2021-12-24.")], answer)


def test_file_fact_can_be_stated_but_not_credited_to_unrelated_public_page():
    grounding = GroundingFilter(
        [_source(1, "Public program dates.")],
        local_evidence=["The project owner is Jane Smith."],
    )
    rendered = grounding.feed("The file names Jane Smith. The site names Jane Smith [1].", final=True)
    assert rendered.startswith("The file names Jane Smith.")
    assert rendered.count("Jane Smith") == 1
    assert "[1]" not in rendered


def test_chunked_claim_is_checked_and_following_prose_is_preserved() -> None:
    grounding = GroundingFilter(
        [_source(1, "A separate telescope image was released on July 12, 2022.")]
    )

    first = grounding.feed("NASA released Webb images on July 12, ")
    second = grounding.feed("2022. [1] However, I can summarize the result.")
    final = grounding.feed("", final=True)
    rendered = first + second + final

    assert "NASA released Webb images" not in rendered
    assert "July 12, 2022" not in rendered
    assert "However, I can summarize the result." in rendered
