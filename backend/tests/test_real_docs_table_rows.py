"""Issue #1515 AC4: nightly real-parser Word table rows stay together.

Runs only where the real unstructured stack is installed (the nightly
full-dependency tier); skips elsewhere, following the pattern of
``test_real_docs_parsing.py``. Asserts the chunker keeps each price on
the same line as its item, not merely that the cell values survive
somewhere in the document.
"""

import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.services.chunking import SemanticChunker

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "real_docs"


def _unstructured_graph() -> dict[str, object]:
    return {
        name: module
        for name, module in sys.modules.items()
        if name == "unstructured" or name.startswith("unstructured.")
    }


def _evict_unstructured() -> dict[str, object]:
    graph = _unstructured_graph()
    for name in graph:
        del sys.modules[name]
    return graph


@contextmanager
def _real_unstructured():
    conftest_graph = _evict_unstructured()
    try:
        import unstructured
        from unstructured.partition.auto import partition

        if not getattr(unstructured, "__file__", None):
            raise ModuleNotFoundError("only a synthetic test stub is present")
        yield unstructured, partition
    finally:
        _evict_unstructured()
        sys.modules.update(conftest_graph)


def _probe_real_unstructured() -> str | None:
    try:
        with _real_unstructured():
            return None
    except ImportError as exc:
        return (
            "the real unstructured parser stack is not installed "
            f"({type(exc).__name__}: {exc}); the real-parser fixture set runs "
            "in the nightly full-dependency tier (.github/workflows/nightly.yml)"
        )


pytestmark = pytest.mark.skipif(
    _probe_real_unstructured() is not None,
    reason="real unstructured parser stack not installed (nightly tier only)",
)


def test_docx_rows_stay_together():
    with _real_unstructured() as (_unstructured, partition):
        elements = partition(filename=str(FIXTURES / "sample_table.docx"))
        assert elements, "sample_table.docx must yield elements"
        chunks = SemanticChunker(chunk_size_chars=2000).chunk_elements(elements)
    assert chunks, "chunker must produce chunks for the Word sample"
    lines = [line for chunk in chunks for line in chunk.text.split("\n")]
    assert any("Widget" in line and "9.50" in line for line in lines), (
        f"Widget's price must stay on its row; got lines: {lines}"
    )
    assert not any(
        "Widget" in line and "17.25" in line for line in lines
    ), f"Widget must not pick up Gadget's price; got lines: {lines}"
