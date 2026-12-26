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


def test_time_abbreviation_preserves_claim_and_its_citation_across_chunks():
    import json

    from general_chat.claims import ClaimStream

    sentence = "The July 12, 2022 broadcast began at 10:30 a.m. EDT."
    draft = json.dumps({"claims": [{"text": sentence, "source_ids": [1]}]})
    claims = ClaimStream({1}, allow_local=False)
    grounding = GroundingFilter([_source(1, sentence)])
    result = "".join(grounding.feed(claims.feed(char)) for char in draft)
    result += grounding.feed(claims.feed("", final=True), final=True)
    assert result.strip() == "The July 12, 2022 broadcast began at 10:30 a.m. EDT [1]."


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


def test_chunked_initialized_name_and_supported_title_keep_their_citation() -> None:
    for title in ("Physics Nobel Prize", "Nobel Prize in Physics"):
        grounding = GroundingFilter(
            [_source(1, f"{title}. John J. Hopfield attended the event.")]
        )

        first = grounding.feed(f"{title} John J.")
        second = grounding.feed(" Hopfield attended. [1]")
        third = grounding.feed(" Further information is available.")
        final = grounding.feed("", final=True)
        rendered = first + second + third + final

        assert rendered == (
            f"{title} John J. Hopfield attended. [1] "
            "Further information is available."
        )


def test_abbreviated_date_stays_in_the_sentence_that_is_checked() -> None:
    source = _source(1, "The deadline was Jan. 10, 2023.")
    answer = "The deadline was Jan. 10, 2024. The published schedule remains available."

    rendered = _render([source], answer)

    assert "Jan. 10, 2024" not in rendered
    assert "The published schedule remains available." in rendered


def test_unsupported_initialized_name_after_title_abbreviation_is_withheld() -> None:
    source = _source(1, "The Physics Nobel Prize ceremony was held in 2024.")
    answer = (
        "Dr. John J. Hopfield was named as the recipient. [1] "
        "Further context remains available."
    )

    rendered = _render([source], answer)

    assert "Dr." not in rendered
    assert "John J. Hopfield" not in rendered
    assert "Further context remains available." in rendered
