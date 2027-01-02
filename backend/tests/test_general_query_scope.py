"""Public-query subject matching stays inside one referenced topic."""

from general_chat import query_scope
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


def test_definite_followup_uses_the_nearest_subject_without_mixing_older_ones():
    context = ["When did Cassini launch?", "When did Webb launch?"]
    message = "Verify the first image release and a subject."
    assert subject_context(message, context) == context[-1:]
    assert _rank(
        ["Cassini first image release NASA", "Webb first image release NASA"], message, context,
    ) == ["Webb first image release NASA"]
    assert subject_context("Verify the launch of Voyager.", context) == []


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


def test_website_context_does_not_replace_the_requested_provider():
    assert _rank(
        ["Akamai web sockets support", "Cloudflare web sockets support"],
        "Does Cloudflare support web sockets?",
    ) == ["Cloudflare web sockets support"]
    assert _rank(["shared hosting plan"], "How do I choose a web hosting plan?") == ["shared hosting plan"]


def test_redacted_local_name_is_never_required_in_public_terms():
    assert _rank(["GDPR duties"], "What GDPR duties apply to [REDACTED]?") == ["GDPR duties"]


def test_local_history_cannot_be_added_as_an_accentless_unknown_qualifier():
    ranked = rank_auto_queries(
        ["solar flares Muller", "solar flares"], "Explain solar flares.", [],
        local_texts=["Personal contact Müller"], file_reference=False, cutoff=None,
    )
    assert ranked == ["solar flares"]


def test_temporal_corrections_keep_the_prior_subject_and_do_not_become_another_party():
    topic = "Tell me about US relations with Cuba"
    for text in ("what about the last 3 months", "Actually, as of March 1, 2026", "I meant through 2026-03-01"):
        assert subject_context("Do a web search", [topic, text]) == [topic, text]
        assert _rank(["US Cuba relations"], "Do a web search", [topic, text]) == ["US Cuba relations"]


def test_dated_subject_supersedes_earlier_history_before_an_action_followup():
    previous = "What is the status of Mars missions?"
    for question in (
        "As of today, what is the status of Venus missions?",
        "In 2025, what was the status of Venus missions?",
        "As of March 1, 2026, what is the status of Venus missions?",
    ):
        assert subject_context(question, [previous]) == []
        history = [previous, question, "Actually, as of 1 March 2026."]
        assert subject_context("Do a web search", history) == history[1:]
        assert subject_context("Do a web search", [question]) == [question]
        assert _rank(
            ["Mars missions", "Venus missions"], "Do a web search", [previous, question],
        ) == ["Venus missions"]
    assert subject_context("As of today, how is copper trading?", [previous]) == []


def test_apostrophized_name_cannot_be_replaced_by_a_partial_surname():
    assert _rank(
        ["Brien interview", "O'Brien interview"], "Find the interview with O’Brien.",
    ) == ["O'Brien interview"]


def test_file_prepositions_do_not_disclose_a_personal_name():
    assert _rank(
        ["Rimsky"], "Search the attached file", file_reference=True,
        file_context=["Notes from Rimsky"],
    ) == []


def test_scope_patterns_receive_only_bounded_normalized_text(monkeypatch):
    observed = []
    canonical = query_scope._canonical

    def record(text):
        observed.append(text)
        assert text == "The chess club meets weekly"
        return canonical(text)

    monkeypatch.setattr(query_scope, "_canonical", record)
    prefix, suffix = "The chess club meets", "weekly"
    message = prefix + " " * (50_000 - len(prefix) - len(suffix)) + suffix
    assert len(message) == 50_000
    for text in (message, message + " beyond the limit"):
        assert {"chess", "weekly"} <= query_scope._terms(text)
    assert len(observed) == 2


def test_courtesy_is_not_a_second_search_task():
    assert not has_multiple_tasks("When did Cassini launch? Thanks.")
    assert has_multiple_tasks("When did Cassini launch? Also name a mission to Mars.")


def test_selected_relationship_headings_do_not_disclose_personal_names():
    for line, query in (
        ("Relations between Alice and Bob", "Alice Bob relations"),
        ("Relations between Georgia and Jordan", "Georgia Jordan relations"),
        ("Jordan relations with Georgia", "Jordan Georgia relations"),
        ("Georgia-Jordan relations", "Georgia Jordan relations"),
        ("Alice relations with Bob", "Alice Bob relations"),
        ("US relations with Rimsky", "US Rimsky relations"),
        ("US relations with Cuba - Jones", "US Cuba Jones relations"),
        ("Our case uses Mary-Anne.", "Mary-Anne"),
        ("This account uses Alice.Jones", "Alice Jones"),
    ):
        assert not rank_auto_queries(
            [query], "Search the attached file", [], local_texts=[line],
            file_reference=True, file_context=[line], cutoff=None,
        )
    for line, query in (
        ("Diplomatic relations between India and Canada", "India Canada relations"),
        ("Canada-Japan trade relations", "Canada Japan trade relations"),
        ("Canada trade relations with Japan", "Canada Japan trade relations"),
        ("South Korea and Japan bilateral ties", "South Korea Japan bilateral ties"),
        ("Diplomatic relations between Georgia and Jordan", "Georgia Jordan diplomatic relations"),
    ):
        assert rank_auto_queries(
            [query], "Search the attached file", [], local_texts=[line],
            file_reference=True, file_context=[line], cutoff=None,
        ) == [query]
    assert _rank(
        ["Three.js migration guide"], "Find the migration guide for the library in the attached file.",
        file_reference=True, file_context=["Project Bluebird uses Three.js."],
    ) == ["Three.js migration guide"]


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


def test_document_dependency_subject_requires_dependency_syntax():
    assert query_scope._file_subjects(
        "The review requires Alice", dependency_lookup=True,
    ) == []
    assert query_scope._file_subjects(
        'dependencies = ["fastapi"]', dependency_lookup=True,
    ) == ["fastapi"]
    assert _rank(
        ["FastAPI release notes"],
        "Find the package mentioned in the attached file.",
        file_reference=True,
        file_context=['dependencies = ["fastapi"]'],
    ) == ["FastAPI release notes"]
    assert _rank(
        ["FastAPI release notes"],
        "What does the attached file require?",
        file_reference=True,
        file_context=['requires = ["fastapi"]'],
    ) == ["FastAPI release notes"]
    assert _rank(
        ["FastAPI release notes"],
        "What is listed in the attached requirements?",
        file_reference=True,
        file_context=['requirements = ["fastapi"]'],
    ) == ["FastAPI release notes"]


def test_json_dependency_manifest_exposes_only_bounded_dependency_names():
    manifest = (
        '{"dependencies":{"fastapi":"^0.100","@types/node":"^20",'
        '"https://example.test/package":"^1","1.2.3":"ignored",'
        '"api_key":"secret-value"},"author":"Alice",'
        '"description":"package Alice requires personal details",'
        '"version":"9.8.7","homepage":"https://example.test"}'
    )
    assert query_scope._file_subjects(manifest, dependency_lookup=True) == [
        "fastapi", "@types/node",
    ]
    assert query_scope._file_subjects(manifest, dependency_lookup=False) == []
    assert query_scope._file_subjects(manifest[:-2], dependency_lookup=True) == []
    assert query_scope._file_subjects(
        '{"description":"' + "a" * 5_000 + '","devDependencies":'
        '{"typescript":"^5","@api_key/name":"1","contact":{"name":"Alice"}}}',
        dependency_lookup=True,
    ) == ["typescript"]
    assert _rank(
        ["FastAPI release notes"],
        "Find the package mentioned in the attached manifest.",
        file_reference=True,
        file_context=[manifest],
    ) == ["FastAPI release notes"]
    for package in ("@types/node", "@other/node", "@types/other", "node", "types"):
        query = f"{package} release notes"
        assert _rank(
            [query],
            "Find the package mentioned in the attached manifest.",
            file_reference=True,
            file_context=[manifest],
        ) == ([query] if package == "@types/node" else [])
    assert query_scope._file_subjects(
        '{"author":"Alice","description":"requires FastAPI",'
        '"version":"1.2.3","homepage":"https://example.test"}',
        dependency_lookup=True,
    ) == []


def test_brace_leading_source_recovers_explicit_dependency_for_public_ranking():
    source = "{\n    dependencies: [\"fastapi\"],\n}\n"
    assert query_scope._file_subjects(source, dependency_lookup=True) == ["fastapi"]
    assert query_scope._file_subjects(source, dependency_lookup=False) == []
    for invalid in ("fastapi$internal", "a" * 81, "@other/" + "x" * 74):
        assert query_scope._file_subjects(
            "{\n dependencies: " + invalid + "\n}", dependency_lookup=True,
        ) == []
    assert _rank(
        ["FastAPI release notes"],
        "Find the package mentioned in the attached source file.",
        file_reference=True,
        file_context=[source],
    ) == ["FastAPI release notes"]


def test_brace_leading_source_recovers_import_for_public_ranking():
    source = "{\n import fastapi\n}"
    assert query_scope._file_subjects(source, dependency_lookup=True) == ["fastapi"]
    assert query_scope._file_subjects(
        "{ from fastapi import InternalName  # package PrivateName\n"
        '  description: "library Alice",\n  import "react";\n}',
        dependency_lookup=True,
    ) == ["fastapi", "react"]
    assert query_scope._file_subjects(
        "{\n description: `private\n import Alice\n`,\n"
        " /*\n import Example\n */\n"
        ' note: """\n dependency: Internal\n """\n'
        " import fastapi\n}",
        dependency_lookup=True,
    ) == ["fastapi"]
    assert query_scope._file_subjects(
        '{\n import fastapi\n auto description = R"tag(private "\n import Alice\n)tag";\n}',
        dependency_lookup=True,
    ) == ["fastapi"]
    assert _rank(
        ["FastAPI release notes"],
        "Find the package mentioned in the attached source file.",
        file_reference=True,
        file_context=[source],
    ) == ["FastAPI release notes"]


def test_file_dependency_imports_include_later_modules_without_aliases():
    imports = (
        "import fastapi, uvicorn as server, pydantic  # import CommentOnly\n"
        "import requests, sqlalchemy as db\n"
        "from fastapi import LocalName\n"
    )
    for source in (imports, "{\n" + imports + "}"):
        assert query_scope._file_subjects(source, dependency_lookup=True) == [
            "fastapi", "uvicorn", "pydantic", "requests", "sqlalchemy",
        ]
        assert _rank(
            ["Pydantic release notes", "LocalName release notes"],
            "Find the package mentioned in the attached source file.",
            file_reference=True,
            file_context=[source],
        ) == ["Pydantic release notes"]
        assert query_scope._file_subjects(
            source.replace("from fastapi import LocalName", "import pytest; import httpx; print('ready')"),
            dependency_lookup=True,
        )[-2:] == ["pytest", "httpx"]


def test_file_dependency_imports_never_authorize_local_bindings():
    imports = (
        'import Alice from "fastapi";\n'
        'import DefaultBinding, { thing as Local } from "@types/node";\n'
        'import Alice\n from "fastapi";\n'
        'import type { LocalType } from "react";\n'
        'import * as PrivateName from "react";\n'
        'import Alice /* private */ from "./local";\n'
        "# import CommentOnly, PrivateName\n"
    )
    for source in (imports, "{\n" + imports + "}"):
        subjects = query_scope._file_subjects(source, dependency_lookup=True)
        assert subjects == ["fastapi", "@types/node", "react"]
        assert _rank(
            ["FastAPI release notes", "Alice release notes"],
            "Find the package mentioned in the attached source file.",
            file_reference=True,
            file_context=[source],
        ) == ["FastAPI release notes"]
    assert query_scope._file_subjects(
        'library react\nimport Alice from "fastapi"', dependency_lookup=True,
    ) == ["react", "fastapi"]
    for whitespace in (" " * 4_000, "\n" * 80):
        assert query_scope._file_subjects(
            'import Alice' + whitespace + ' from "fastapi"', dependency_lookup=True,
        ) == []


def test_generic_attachment_request_cannot_authorize_dependency_identifiers():
    for source in (
        "import Bluebird",
        "from Bluebird import Local",
        'import Local from "Bluebird";',
        "library Bluebird",
        "package Bluebird",
        'dependencies = ["Bluebird"]',
        "{\n import Bluebird\n}",
        '{"dependencies":{"Bluebird":"^3"}}',
    ):
        assert query_scope._file_subjects(source, dependency_lookup=False) == []
        assert query_scope._file_subjects(source, dependency_lookup=True) == ["Bluebird"]
        assert not rank_auto_queries(
            ["Bluebird release notes"], "Search the attached file", [], local_texts=[source],
            file_reference=True, file_context=[source], cutoff=None,
        )
    for rejected in ("private-key", "token", "123", "x" * 81):
        for form in ("library {}", "import {}", "from {} import Local", "dependencies: {}"):
            assert query_scope._file_subjects(form.format(rejected), dependency_lookup=True) == []
    assert query_scope._file_subjects(
        "import Bluebird\nUS relations with Cuba", dependency_lookup=False,
    ) == ["US relations with Cuba"]


def test_malformed_and_oversized_json_do_not_leak_file_vocabulary():
    malformed = (
        '{\n'
        '  "description": "package Alice uses Cloudflare",\n'
        '  "version": "9.8.7",\n'
        '  "homepage": "https://example.test",\n'
        '  "dependencies": {"fastapi": "^0.100"}\n'
    )
    assert query_scope._file_subjects(malformed, dependency_lookup=True) == []
    assert _rank(
        ["Alice package details", "Cloudflare package details", "FastAPI release notes"],
        "Find the package mentioned in the attached manifest.",
        file_reference=True,
        file_context=[malformed],
    ) == []

    oversized = (
        '{"description":"package Alice","dependencies":{"fastapi":"^1"}}'
        + " " * 64_001
    )
    assert len(oversized) > 64_000
    assert query_scope._file_subjects(oversized, dependency_lookup=True) == []
    assert _rank(
        ["FastAPI release notes"],
        "Find the package mentioned in the attached manifest.",
        file_reference=True,
        file_context=[oversized],
    ) == []


def test_public_pair_heading_accepts_definite_articles():
    assert query_scope.public_pair_heading("relations between the us and cuba")


def test_public_pair_heading_keeps_hyphenated_region_whole():
    assert query_scope.public_pair_heading("guinea-bissau and france bilateral relations")


def test_public_pair_heading_preserves_abbreviation_period():
    assert query_scope.public_pair_heading(
        "diplomatic relations between france and central african rep.",
    )
    assert not query_scope.public_pair_heading("relations between france and central african rep.")
