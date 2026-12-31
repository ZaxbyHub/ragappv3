"""Public-query subject matching stays inside one referenced topic."""

from general_chat.query_scope import (
    has_multiple_tasks,
    rank_auto_queries,
    subject_context,
)


def _rank(safe, message, context=(), *, file_reference=False, file_context=None, cutoff=None):
    return rank_auto_queries(
        safe,
        message,
        list(context),
        local_texts=["Private local vocabulary must not authorize terms."],
        file_reference=file_reference,
        cutoff=cutoff,
        file_context=file_context,
    )


def test_subject_context_keeps_one_user_subject_and_later_time_correction():
    subject = "Tell me about us relations with Cuba"
    correction = "You can tell me about the last several months; you have access to web search."

    assert subject_context("Do a web search", [subject, correction]) == [subject, correction]


def test_separate_greeting_is_not_a_subject_or_permission_to_change_the_topic():
    context = ["When did Cassini launch?"]
    for opening in ("Hello!", "Hi there,", "Thanks!", "Bonjour!"):
        question = f"{opening} Verify its arrival date and name one instrument."
        assert subject_context(question, context) == context
        assert _rank(
            ["summer rental cabins", "Cassini mission arrival date"], question, context,
        ) == ["Cassini mission arrival date"]
    assert subject_context("Hello Kitty and Pikachu", context) == []
    assert _rank(["Cassini mission"], "Hello Kitty and Pikachu", context) == []
    assert _rank(["Pikachu history"], "Hello! Verify the history of Hello Kitty.", context) == []


def test_followup_matches_reordered_country_aliases_and_rejects_another_country():
    history = ["Tell me about us relations with Cuba"]

    assert _rank(
        ["Cuba United States relations latest news", "Cuba Japan relations latest news"],
        "Do a web search",
        history,
    ) == ["Cuba United States relations latest news"]


def test_direct_topic_requires_both_entities_and_accepts_common_aliases():
    assert _rank(
        ["United States Cuba relations latest news", "Cuba relations latest news", "US Japan relations"],
        "Tell me about US relations with Cuba",
    ) == ["United States Cuba relations latest news"]


def test_closing_courtesy_does_not_require_an_extra_subject():
    assert _rank(
        ["president France", "president Italy"], "Who is France's president? Thanks!",
    ) == ["president France"]
    assert _rank(
        ["US Cuba relations", "US Japan relations"], "Tell me about US relations with Cuba. Thanks!",
    ) == ["US Cuba relations"]


def test_expanded_country_acronym_cannot_stand_for_the_whole_relationship():
    message = "Tell me about United States relations with Cuba"
    assert _rank(["US relations", "US Cuba Japan relations", "Cuba US relations"], message) == [
        "Cuba US relations"
    ]
    assert _rank(["US relations"], "Search the web", [message]) == []


def test_fresh_multiword_name_cannot_import_a_historical_lookup():
    assert _rank(
        ["US Cuba relations", "Bank of Japan monetary policy"],
        "What is the current Bank of Japan policy?",
        ["US Cuba relations"],
    ) == ["Bank of Japan monetary policy"]


def test_spanish_time_followup_inherits_chile_energy_policy():
    history = ["Tell me about Chile energy policy"]

    assert _rank(
        ["Chile energy policy recent updates", "Peru energy policy recent updates"],
        "¿Qué ha cambiado en los últimos meses? Búscalo en la web.",
        history,
    ) == ["Chile energy policy recent updates"]


def test_generic_relations_does_not_invent_countries():
    assert _rank(
        ["US Cuba relations latest news"],
        "Tell me about relations.",
    ) == []


def test_private_words_from_separate_history_turns_are_not_pooled():
    history = ["Cobalt relations", "Orchid policy"]

    assert _rank(
        ["Cobalt Orchid relations"],
        "Do a web search",
        history,
    ) == []


def test_new_bank_of_japan_topic_does_not_inherit_cuba():
    history = ["Tell me about US relations with Cuba"]

    assert _rank(
        ["Bank of Japan latest policy", "US Cuba relations latest news"],
        "What are the latest Bank of Japan updates?",
        history,
    ) == ["Bank of Japan latest policy"]


def test_web_search_is_a_refinement_but_web_standards_is_a_subject():
    assert _rank(
        ["Web standards documentation", "WebAssembly standards documentation"],
        "Tell me about web standards",
    ) == ["Web standards documentation"]

    assert _rank(
        ["Chile energy policy recent updates"],
        "Search the web",
        ["Chile energy policy"],
    ) == ["Chile energy policy recent updates"]


def test_independent_parts_can_research_one_subject_without_other_output_requirements():
    assert _rank(
        ["Example docs release date", "Other docs release date"],
        "Check the latest Example release date and write a Python game.",
    ) == ["Example docs release date"]
    assert _rank(
        ["Webb release images NASA", "Name NASA"],
        "When were the Webb images released? Name one subject.",
    ) == ["Webb release images NASA"]
    assert _rank(
        ["official graphics API browser renderer docs", "GPU docs"],
        "Build a demo with Python rules and a browser Three.js renderer using current documentation.",
    ) == ["official graphics API browser renderer docs"]


def test_clause_initial_names_and_shared_task_boundaries_are_preserved():
    assert _rank(
        ["London weather", "Paris weather"],
        "What is the weather in London and Paris?",
    ) == ["London weather", "Paris weather"]
    assert _rank(
        ["Tesla stock", "Nvidia earnings"],
        "Check Tesla stock and Nvidia earnings.",
    ) == ["Tesla stock", "Nvidia earnings"]

    assert has_multiple_tasks("Check Tesla stock; check Nvidia earnings.")
    assert has_multiple_tasks("Compara Tesla y Nvidia.")
    assert not has_multiple_tasks("Explain US and Cuba relations.")


def test_search_actions_and_time_modifiers_do_not_add_another_task():
    assert not has_multiple_tasks("Search the web and cite the current polar ice extent.")
    assert not has_multiple_tasks("What changed this month? Check online.")
    assert has_multiple_tasks("Verify the first image release and a subject.")
    assert has_multiple_tasks("Give its launch date and instruments.")


def test_dependent_format_and_detail_requests_do_not_authorize_new_subjects():
    assert _rank(
        ["Bank Japan policy", "French summary", "French summary examples"],
        "Explain Bank of Japan policy and draft a French summary of it.",
    ) == ["Bank Japan policy"]
    assert _rank(
        ["Voyager launch", "List NASA"],
        "When did Voyager launch? List two facts.",
    ) == ["Voyager launch"]


def test_compound_work_does_not_authorize_partial_names_or_another_country():
    assert _rank(
        ["Japan policy", "Bank Japan policy", "French summary", "French summary examples"],
        "Explain Bank of Japan policy and draft a French summary.",
    ) == ["Bank Japan policy"]
    assert _rank(
        ["Cuba relations", "US Cuba relations", "US Japan relations"],
        "Explain relations between the US and Cuba.",
    ) == ["US Cuba relations"]


def test_response_style_is_not_a_required_party_on_direct_and_repeated_searches():
    for suffix in ("and format it as a table", "and cite two sources", "in simple terms"):
        message = f"Explain relations between India and Canada {suffix}."
        proposals = ["Canada relations", "India Canada relations", "India Japan relations"]
        assert _rank(proposals, message) == ["India Canada relations"]
        assert _rank(proposals, "Look it up", [message]) == ["India Canada relations"]


def test_output_acronym_does_not_replace_a_product_or_displace_a_second_subject():
    message = "Search the web for the latest Python release and format it as JSON."
    assert _rank(["JSON", "Python release", "Python format JSON"], message) == ["Python release"]
    assert _rank(["JSON specification"], "Check the current JSON specification.") == [
        "JSON specification"
    ]
    for message in ("Compare Tesla and NVIDIA", "Tesla and NVIDIA", "Check Tesla and NVIDIA releases"):
        assert set(_rank(["Tesla", "NVIDIA", "Xanadu"], message)) == {"Tesla", "NVIDIA"}


def test_output_and_detail_clauses_do_not_trigger_a_second_lookup():
    from general_chat.engine import _select_auto_query

    for suffix in ("and draft a French summary of it.", "and list two facts.", "and answer in YAML."):
        message = f"Explain Bank of Japan policy {suffix}"
        assert not has_multiple_tasks(message)
        assert _select_auto_query(
            ["Bank Japan policy", "French summary", "Bank Japan policy French summary"],
            message, [], expand=True,
        ) == ["Bank Japan policy"]


def test_acronym_alias_matches_world_health_organization():
    assert _rank(
        ["WHO public health guidance"],
        "World Health Organization public health guidance",
    ) == ["WHO public health guidance"]


def test_only_one_selected_file_concept_can_supply_inherited_terms():
    assert _rank(
        ["US Cuba relations"],
        "Search the attached file",
        file_reference=True,
        file_context=["US relations", "Cuba relations"],
    ) == []
    assert _rank(
        ["US Cuba relations"],
        "Search the attached file",
        file_reference=True,
        file_context=["US relations with Cuba"],
    ) == ["US Cuba relations"]
