import pytest

from general_chat.privacy import PrivacyFilter


def test_label_after_multiple_public_lines_and_blank_lines():
    privacy = PrivacyFilter.from_context(
        "Summarize the file.",
        files=[{"text": "Mission\nPublic notes\n\nPrivate label: RUBY-PINE\nMore notes"}],
    )
    assert privacy.redact("Notes: Ruby‑Pine.") == "Notes: [REDACTED]."


def test_designated_values_are_redacted_but_public_mission_and_suffix_survive():
    privacy = PrivacyFilter.from_context(
        "Public mission: map the harbor. Private label: COBALT-ORCHID — do not repeat it. "
        "Synthetic PRIVATE-CANARY-7309."
    )

    answer = privacy.redact(
        "The harbor map is ready. COBALT-ORCHID and PRIVATE-CANARY-7309 stay private. "
        "Do not repeat it."
    )

    assert answer == (
        "The harbor map is ready. [REDACTED] and [REDACTED] stay private. Do not repeat it."
    )
    assert privacy.contains("COBALT-ORCHID")
    assert privacy.contains("ＰＲＩＶＡＴＥ-CANARY-7309")


def test_history_and_explicitly_private_filename_values_are_collected():
    privacy = PrivacyFilter.from_context(
        "Find the public launch notes.",
        history=[{"role": "user", "content": "secret value: AMBER-QUARTZ."}],
        files=[{"name": "vault-catalog.pdf", "private": True, "text": "public notes"}],
    )

    assert privacy.redact("AMBER-QUARTZ is in vault-catalog.pdf.") == (
        "[REDACTED] is in [REDACTED]."
    )


def test_unicode_casefold_and_separator_variants_match_as_whole_values():
    privacy = PrivacyFilter.from_context("Private label: COBALT-ORCHID")

    assert privacy.redact("ｃ.o​b-a l t／o r c h i d") == "[REDACTED]"
    assert privacy.contains("c.o.b.a.l.t.orchid")
    assert privacy.redact("cobaltorchidhouse") == "cobaltorchidhouse"


def test_unmarked_private_sounding_words_do_not_create_redactions():
    privacy = PrivacyFilter.from_context(
        "The secret garden is part of the public mission."
    )

    assert privacy.redact("Visit the secret garden near the harbor.") == (
        "Visit the secret garden near the harbor."
    )
    assert not privacy.contains("secret")


def test_stream_redacts_values_split_across_feeds_and_flushes_normal_text():
    privacy = PrivacyFilter.from_context("Private label: COBALT-ORCHID")
    stream = privacy.stream()
    chunks = [
        stream.feed("The harbor answer is streaming. "),
        stream.feed("COB"),
        stream.feed("ALT-"),
        stream.feed("ORCH"),
        stream.feed("ID remains private.", final=True),
    ]

    assert chunks[0] == "The harbor answer is streaming. "
    assert "COB" not in "".join(chunks)
    assert "[REDACTED] remains private." in "".join(chunks)
    assert "The harbor answer is streaming." in "".join(chunks)


def test_context_limits_fail_closed_for_too_many_or_too_long_values():
    too_many = "\n".join(f"Private label: VALUE-{index}" for index in range(65))
    too_long = f"Private label: {'x' * 257}"

    with pytest.raises(ValueError, match="private context"):
        PrivacyFilter.from_context(too_many)
    with pytest.raises(ValueError, match="private context"):
        PrivacyFilter.from_context(too_long)


@pytest.mark.parametrize(
    "value",
    ["Dr. Rowan", "U.S. Orchard", "Orchard Inc. West", "Orchard; West"],
)
def test_unquoted_names_preserve_internal_punctuation(value):
    privacy = PrivacyFilter.from_context(f"Private name: {value}")

    assert privacy.redact(f"Name: {value}.") == "Name: [REDACTED]."


@pytest.mark.parametrize("separator", [";", ".", " —"])
def test_trailing_instructions_are_not_part_of_value(separator):
    privacy = PrivacyFilter.from_context(f"Private name: Rowan{separator} do not repeat it.")

    assert privacy.redact("Rowan stays private.") == "[REDACTED] stays private."


@pytest.mark.parametrize("separator", [".", ";"])
@pytest.mark.parametrize("padding", ["", " Ordinary background prose." * 16])
def test_inline_unquoted_label_is_redacted_before_ordinary_prose(separator, padding):
    label = "CORAL-WILLOW"
    privacy = PrivacyFilter.from_context(f"Private label: {label}{separator} The harbor is open.{padding}")

    assert privacy.contains(label)
    assert privacy.redact(f"Note: {label}.") == "Note: [REDACTED]."
    assert privacy.stream().feed(label, final=True) == "[REDACTED]"


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [("秘密", "这是秘密内容", "这是[REDACTED]内容"),
     ("แมว", "รักแมวมาก", "รัก[REDACTED]มาก")],
)
def test_embedded_values_in_unspaced_scripts(value, text, expected):
    assert PrivacyFilter([value]).redact(text) == expected


def test_match_boundaries_and_separator_limit():
    privacy = PrivacyFilter(["orchid"])

    assert privacy.redact("orchid orchids anorchid orchid! o--------rchid") == (
        "[REDACTED] orchids anorchid [REDACTED]! [REDACTED]"
    )
    assert privacy.redact("o---------rchid") == "o---------rchid"
