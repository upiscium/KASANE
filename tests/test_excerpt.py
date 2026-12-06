"""Query-aware excerpt selection (#94)."""

from __future__ import annotations

from kasane.retrieval.excerpt import best_window

FILLER = "Unrelated background text about the deployment layout and hosts. " * 12


def test_a_short_body_is_returned_whole() -> None:
    assert best_window("Short body.", "Title", "anything", 100) == "Short body."


def test_an_empty_body_falls_back_to_the_title_then_a_placeholder() -> None:
    assert best_window("  ", "A title", "q", 50) == "A title"
    assert best_window("", " ", "q", 50) == "Untitled canonical knowledge"


def test_the_window_covers_the_most_distinct_query_terms_not_the_first_hit() -> None:
    body = (
        "The request has a header. "
        + FILLER
        + "The embeddings request needs the required field input_type. "
        + FILLER
    )

    excerpt = best_window(body, "t", "required fields of an embeddings request", 160)

    assert "required field input_type" in excerpt  # the sentence that answers it
    assert len(excerpt) <= 160


def test_ties_go_to_the_window_with_more_occurrences_then_the_earliest() -> None:
    body = "alpha " + "x" * 400 + " alpha beta " + "y" * 400 + " alpha beta"

    first = best_window(body, "t", "alpha beta", 60)
    assert "alpha beta" in first and first.startswith("…")  # a window with both terms


def test_without_any_match_the_start_of_the_record_is_shown() -> None:
    body = "Opening sentence. " + FILLER

    excerpt = best_window(body, "t", "zzzz qqqq", 60)

    assert excerpt.startswith("Opening sentence.")
    assert excerpt.endswith("…") and len(excerpt) <= 60


def test_the_result_is_deterministic_and_bounded() -> None:
    body = ("needle " + "padding " * 80) * 6

    one = best_window(body, "t", "needle", 128)

    assert one == best_window(body, "t", "needle", 128)
    assert len(one) <= 128


def test_positions_stay_aligned_with_the_source_for_case_changing_characters() -> None:
    # "ß" casefolds to "ss" (one character becomes two): the window must still
    # contain the match, not a stretch shifted by the earlier expansions.
    body = "Straße " * 40 + "the vital needle sentence is here. " + "tail " * 40

    excerpt = best_window(body, "t", "needle sentence", 90)

    assert "needle sentence" in excerpt
