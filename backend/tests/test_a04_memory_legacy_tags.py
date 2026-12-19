"""Issue #686 A04 acceptance check — AC8: legacy non-string tags.

Rows written before the non-string-tags validation shipped may hold JSON tag
arrays with non-string elements; listing memories must not 500 on them.
"""

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_legacy_non_string_tags_do_not_500_the_list(env):
    """AC8: a vault holding a legacy row whose tags JSON has non-string
    elements must still list its memories with a 200."""
    # Legacy row: written before non-string tag elements were rejected.
    env.execute(
        "INSERT INTO memories (content, category, tags, source, vault_id, importance) "
        "VALUES (?, NULL, ?, NULL, 1, 0.5)",
        ("a04 legacy tags memory", '[null, {"a": 1}, "ok"]'),
    )
    # Normal sibling row with clean string tags.
    env.execute(
        "INSERT INTO memories (content, category, tags, source, vault_id, importance) "
        "VALUES (?, NULL, ?, NULL, 1, 0.5)",
        ("a04 clean tags memory", '["ok"]'),
    )

    resp = env.quiet_client.get("/api/memories?vault_id=1")
    assert resp.status_code == 200
