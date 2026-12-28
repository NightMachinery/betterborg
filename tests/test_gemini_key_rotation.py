"""Who can use the rotating Gemini keys: the configured admins, each by choice."""

import pytest

from uniborg import llm_db, util

ADMINS = (1001, 1002)


@pytest.fixture(autouse=True)
def _setting(monkeypatch):
    monkeypatch.setattr(llm_db, "_GEMINI_ROTATE_KEYS_ENABLED_USERS", {})
    monkeypatch.setattr(util.is_admin_by_id, "__defaults__", (list(ADMINS), []))


def test_every_admin_can_turn_it_on():
    for admin in ADMINS:
        assert not llm_db.user_gemini_rotate_keys_p(admin, True)
        llm_db.toggle_gemini_rotate_keys_enabled(user_id=admin)
        assert llm_db.user_gemini_rotate_keys_p(admin, True)
        assert not llm_db.user_gemini_rotate_keys_p(admin, True, scope="stt")
        assert not llm_db.user_gemini_rotate_keys_p(admin, False)


def test_nobody_else_can():
    llm_db.toggle_gemini_rotate_keys_enabled(user_id=555)
    assert not llm_db.user_gemini_rotate_keys_p(555, True)
    assert not llm_db.user_gemini_rotate_keys_p(
        555, require_enabled_p=False, require_global_p=False
    )
