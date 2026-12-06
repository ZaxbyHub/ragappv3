"""Acceptance checks for issue #915: Windows (ntpath) export filenames.

``secure_filename`` (``app.services.upload_validation``) runs
``os.path.basename`` first, and the Windows implementation of that function
(``ntpath.basename``) parses a leading ``X:`` as a drive prefix and strips
it. A draft titled ``Q: the essence`` therefore exported as
``_the_essence-rev1-REVIEW.md`` on a Windows host while a POSIX host produced
``Q_the_essence-rev1-REVIEW.md`` -- the title text before the colon was
silently dropped (found in the #907 review, filed as #915).

``fold_title_separators`` now folds a leading drive-like prefix down to the
bare letter before ``secure_filename`` runs, so neither ``os.path``
implementation can see a drive. These checks pin the two acceptance criteria
by executing the REAL ``_export_filename`` helper under BOTH path
implementations: the module-global ``os`` binding inside
``app.services.upload_validation`` is swapped (via ``monkeypatch``, restored
afterwards) for a shim whose ``path`` is ``ntpath`` or ``posixpath``. That is
exactly the code a Windows host runs -- ``ntpath.basename`` IS the
``os.path.basename`` a Windows interpreter resolves; nothing else in the
helper's path differs between the platforms.

Plain unit file: no HTTP, no fixture, no filesystem writes.
"""

import ntpath
import os
import posixpath
import re
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app.services.upload_validation as upload_validation  # noqa: E402
from app.api.routes.draft_room import _export_filename  # noqa: E402
from app.services.upload_validation import (  # noqa: E402
    fold_title_separators,
    secure_filename,
)

#: The ``secure_filename`` character contract: everything the sanitizer
#: allows in a legal cross-platform filename stem.
_LEGAL_STEM_RE = re.compile(r"[A-Za-z0-9._-]+")


def _export_under(monkeypatch, pathmod, title, revision_no=1, tag="REVIEW"):
    """Run the real export-filename helper with ``secure_filename``'s
    ``os.path.basename`` resolving to ``pathmod`` (ntpath/posixpath).

    The swap is scoped to ``upload_validation``'s module-global ``os`` name,
    so only the sanitizer inside that module sees the shim; ``monkeypatch``
    restores the real ``os`` binding after the test.
    """
    monkeypatch.setattr(upload_validation, "os", types.SimpleNamespace(path=pathmod))
    return _export_filename(title, revision_no, tag)


def _assert_legal_windows_name(name):
    """A name a Windows filesystem accepts: secure_filename's charset only,
    no colon (reserved), no separator of either flavour, ``.md`` suffix."""
    assert name.endswith(".md"), name
    stem = name[: -len(".md")]
    assert _LEGAL_STEM_RE.fullmatch(stem), f"illegal characters in {name!r}"
    assert ":" not in name, name
    assert "/" not in name, name
    assert "\\" not in name, name


# ── AC1: drive-letter titles keep their text on Windows ─────────────────────


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # At base (no fold): ntpath yields "_the_essence-..."; POSIX "Q_...".
        ("Q: the essence", "Q_the_essence-rev1-REVIEW.md"),
        # No space: ntpath drops "C:" entirely; POSIX keeps "Cnotes".
        ("C:notes", "Cnotes-rev1-REVIEW.md"),
        # Lower-case drive letters are drives too (ntpath is case-blind).
        ("z: lower-case drive title", "z_lower-case_drive_title-rev1-REVIEW.md"),
        # Bare drive: ntpath basename("") -> "" -> "draft" fallback at base.
        ("C:", "C-rev1-REVIEW.md"),
        # Drive-like prefix plus a separator: both folds compose.
        ("Q:/drive shaped", "Q_drive_shaped-rev1-REVIEW.md"),
    ],
)
def test_ac1_drive_prefix_title_text_survives_ntpath(monkeypatch, title, expected):
    """AC1. A title starting with a letter and colon exports under ntpath
    with its title text preserved in a legal filename -- RED at base
    (ntpath strips the drive prefix, so ``Q: the essence`` exported as
    ``_the_essence-...``), GREEN after the fold."""
    name = _export_under(monkeypatch, ntpath, title)
    assert name == expected, f"ntpath result changed: {name!r}"

    _assert_legal_windows_name(name)
    # The Windows result is now byte-identical to the POSIX result, so the
    # export filename no longer depends on the host platform.
    assert name == _export_under(monkeypatch, posixpath, title), (
        f"posix/ntpath divergence for {title!r}"
    )


def test_ac1_drive_prefix_survives_secure_filename_directly(monkeypatch):
    """The folded title is drive-free, so the sanitizer itself -- run under
    ntpath -- keeps the letter instead of eating the prefix."""
    monkeypatch.setattr(
        upload_validation, "os", types.SimpleNamespace(path=ntpath)
    )
    assert secure_filename(fold_title_separators("Q: the essence")) == (
        "Q_the_essence"
    )


# ── AC2: colon-free titles are unchanged on both implementations ────────────


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # Normal title: the ordinary filename, byte-identical to the
        # pre-#915 result on POSIX (the only platform that was correct).
        ("Quarterly Report", "Quarterly_Report-rev1-REVIEW.md"),
        # Separator titles keep the #789 fold result.
        ("A/B test results", "A_B_test_results-rev1-REVIEW.md"),
        ("Q3\\Q4 plan", "Q3_Q4_plan-rev1-REVIEW.md"),
        # Windows-reserved characters (no colon): the sanitizer's charset
        # strips them identically on both implementations.
        ('A<B "quoted"|?*', "AB_quoted-rev1-REVIEW.md"),
        # Non-ASCII title still folds away to the documented fallback.
        ("季度报告", "draft-rev1-REVIEW.md"),
    ],
)
def test_ac2_colon_free_titles_preserved_on_both_implementations(
    monkeypatch, title, expected
):
    """AC2. A title with no colon keeps the original export filename on
    both path implementations (holds at base AND after the fix)."""
    win = _export_under(monkeypatch, ntpath, title)
    posix = _export_under(monkeypatch, posixpath, title)
    assert win == expected, f"ntpath result changed: {win!r}"
    assert posix == expected, f"posix result changed: {posix!r}"
    _assert_legal_windows_name(win)


def test_ac2_colon_free_title_without_tag_unchanged_on_both(monkeypatch):
    """AC2 companion: the plain (Ready) export filename -- no tag -- is
    unchanged on both implementations."""
    win = _export_under(monkeypatch, ntpath, "Quarterly Report", 3, "")
    posix = _export_under(monkeypatch, posixpath, "Quarterly Report", 3, "")
    assert win == "Quarterly_Report-rev3.md"
    assert posix == "Quarterly_Report-rev3.md"


# ── supporting pins: the fold itself, and non-drive colons ──────────────────


def test_fold_title_separators_folds_drive_prefix_only():
    """The fold drops a leading drive-like colon but leaves every other
    colon alone (ntpath only parses position-1 colons as drives)."""
    assert fold_title_separators("Q: the essence") == "Q the essence"
    assert fold_title_separators("C:notes") == "Cnotes"
    assert fold_title_separators("C:") == "C"
    assert fold_title_separators("Q:: notes") == "Q notes"
    # Non-letter first characters fold too (CPython 3.12+ ntpath drives).
    assert fold_title_separators("1: intro") == "1 intro"
    assert fold_title_separators("é:x") == "éx"
    assert fold_title_separators("A:Q: notes") == "AQ: notes"
    assert fold_title_separators("C:/") == "C_"
    assert fold_title_separators("Note: plan") == "Note: plan"
    assert fold_title_separators("Quarterly Report") == "Quarterly Report"
    assert fold_title_separators("A/B notes") == "A_B notes"


@pytest.mark.parametrize("title", ["Note: plan", "Notes: Q3 results"])
def test_mid_title_colon_titles_agree_across_implementations(monkeypatch, title):
    """A colon that is NOT a drive prefix never diverged; the fold must not
    disturb it (``Note: plan`` exports as ``Note_plan`` on both)."""
    win = _export_under(monkeypatch, ntpath, title)
    posix = _export_under(monkeypatch, posixpath, title)
    assert win == posix, (win, posix)
    assert win.startswith("Note"), win
    _assert_legal_windows_name(win)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Q:: notes", "Q_notes-rev1-REVIEW.md"),
        ("Q::: notes", "Q_notes-rev1-REVIEW.md"),
        ("A:Q: notes", "AQ_notes-rev1-REVIEW.md"),
        ("A:B:C: notes", "ABC_notes-rev1-REVIEW.md"),
    ],
)
def test_repeated_drive_colons_keep_title_text_on_both(monkeypatch, title, expected):
    """Repeated/chained drive-like colons collapse fully: ntpath and posixpath
    agree byte-for-byte and no title text is dropped."""
    win = _export_under(monkeypatch, ntpath, title)
    posix = _export_under(monkeypatch, posixpath, title)
    assert win == posix == expected
    _assert_legal_windows_name(win)
