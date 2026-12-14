"""Settings, credential and provider lifecycle through the application host."""

import json

import pytest

from dsh.contracts import HarnessError
from dsh.server.state import build_state


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)


PROFILE = {"id": "office", "models": ["local-model"], "apiKeyRef": "OFFICE_KEY"}


def test_default_provider_survives_restart_without_deepseek_key(tmp_path):
    state = build_state(tmp_path)
    state.update_provider_profiles([PROFILE])
    state.update_settings({"provider": "office", "model": "local-model"})
    state.close()

    restored = build_state(tmp_path)
    session = restored.create_session()
    assert restored.snapshot(session.id)["model"]["provider"] == "office"
    assert restored.snapshot(session.id)["model"]["model"] == "local-model"
    restored.close()


def test_failed_registration_preserves_previous_routes(tmp_path):
    state = build_state(tmp_path)
    profiles = state.update_provider_profiles([PROFILE])
    with pytest.raises(HarnessError):
        state.update_provider_profiles([PROFILE, {"id": "mock"}])
    assert state.list_provider_profiles() == profiles
    assert state.llm.has_provider("office")
    state.close()


def test_managed_key_rotation_and_delete(tmp_path):
    state = build_state(tmp_path)
    state.set_credential("DEEPSEEK_API_KEY", "managed-one")
    state.update_settings({"temperature": 0.3})
    assert state.adapters["deepseek"].api_key == "managed-one"
    state.close()
    restored = build_state(tmp_path)
    assert restored.adapters["deepseek"].api_key == "managed-one"
    restored.set_credential("DEEPSEEK_API_KEY", "managed-two")
    assert restored.adapters["deepseek"].api_key == "managed-two"
    restored.delete_credential("DEEPSEEK_API_KEY")
    assert not restored.adapters["deepseek"].available
    restored.close()


def test_environment_secret_stays_out_of_saved_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-only")
    state = build_state(tmp_path)
    state.update_settings({"temperature": 0.4})
    assert state.adapters["deepseek"].available
    assert "apiKey" not in json.loads((tmp_path / "settings.json").read_text())
    state.close()


def test_onboarding_selects_a_matching_model(tmp_path):
    state = build_state(tmp_path)
    assert state.settings.provider == "mock"
    view = state.update_settings({"provider": "deepseek", "apiKey": "example"})
    assert view["model"] == "deepseek-flash"
    state.close()


def test_rejected_settings_do_not_change_active_route(tmp_path):
    state = build_state(tmp_path)
    before = state.settings_view()
    with pytest.raises(HarnessError):
        state.update_settings({"provider": "deepseek", "contextLimitTokens": -1})
    assert state.settings_view() == before
    state.close()


async def test_selected_session_route_survives_restart_before_next_turn(tmp_path):
    state = build_state(tmp_path)
    state.update_provider_profiles([PROFILE])
    session = state.create_session(provider="mock")
    other = state.create_session(provider="office", model="local-model")
    await state.switch_session_model(session.id, provider="deepseek", model="deepseek-v4-pro")
    state.close()
    restored = build_state(tmp_path)
    assert restored.snapshot(session.id)["model"] == {"provider": "deepseek", "model": "deepseek-v4-pro"}
    assert restored.snapshot(other.id)["model"] == {"provider": "office", "model": "local-model"}
    restored.close()


def test_failed_profile_write_rolls_back_runtime(tmp_path, monkeypatch):
    state = build_state(tmp_path)
    before = state.update_provider_profiles([PROFILE])

    def fail_write(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr("dsh.server.state.atomic_write_text", fail_write)
    with pytest.raises(OSError):
        state.update_provider_profiles([])
    assert state.list_provider_profiles() == before
    assert state.llm.has_provider("office")
    state.close()


async def test_host_shutdown_releases_log_and_query_database(tmp_path):
    state = build_state(tmp_path)
    session = state.create_session()
    await state.close_async()
    log = tmp_path / "sessions" / session.id / "session.v4.jsonl"
    log.rename(log.with_suffix(".closed"))
    database = state.search_index.db_path
    if database.is_file():
        database.rename(database.with_suffix(".closed"))


def test_provider_context_capacity_validated_before_reload(tmp_path):
    state = build_state(tmp_path)
    profile = {**PROFILE, "models": [{"id": "large", "contextWindow": 262144}]}
    state.update_provider_profiles([profile])
    with pytest.raises(HarnessError):
        state.update_provider_profiles([{**PROFILE, "models": [{"id": "bad", "contextWindow": -1}]}])
    assert state.llm.resolve_model("office", "large").context.contextWindow == 262144
    state.close()
