"""Issue #686 supplementary check — AC8 content contract for legacy tags.

The frozen AC8 check pins only the 200 status; this test pins the tolerance
policy itself: non-string elements are dropped, string elements survive, so
a legacy row's usable tags are not silently emptied by the fix.
"""

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_legacy_tags_keep_string_elements_only(env):
    """Non-string tag elements are dropped; string elements survive."""
    env.execute(
        "INSERT INTO memories (content, category, tags, source, vault_id, importance) "
        "VALUES (?, NULL, ?, NULL, 1, 0.5)",
        ("a04 legacy tags content memory", '[null, {"a": 1}, "ok"]'),
    )

    resp = env.client.get("/api/memories?vault_id=1")
    assert resp.status_code == 200, resp.text
    items = resp.json()["memories"]
    assert len(items) == 1
    tags = items[0]["metadata"]["tags"]
    assert tags == ["ok"]
