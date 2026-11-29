import datetime
import logging

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.ai.factory import describe_provider, get_provider
from app.ai.fallback import FallbackProvider
from app.ai.mock_provider import MockProvider
from app.ai.provider import Conditions
from app.config import DEFAULT_ANTHROPIC_MODEL, Settings
from app.deps import get_concierge_provider
from app.main import app
from app.models import Category


def _settings(api_key: str | None = None, model: str = DEFAULT_ANTHROPIC_MODEL) -> Settings:
    return Settings(
        app_env="development",
        pii_encryption_key=None,
        anthropic_api_key=api_key,
        anthropic_model=model,
    )


_FEDERATION_ENV = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
)


@pytest.fixture(autouse=True)
def _without_federation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # 開発者の環境に連携の設定があっても、テストの結果が変わらないようにする
    for name in _FEDERATION_ENV:
        monkeypatch.delenv(name, raising=False)


def _federated(**overrides: str | None) -> Settings:
    values: dict[str, str | None] = {
        "anthropic_federation_rule_id": "fdrl_dummy_for_test",
        "anthropic_organization_id": "00000000-0000-0000-0000-000000000000",
        "anthropic_service_account_id": "svac_dummy_for_test",
        "anthropic_workspace_id": "wrkspc_dummy_for_test",
        "aws_region": "ap-northeast-1",
    }
    values.update(overrides)
    return Settings(app_env="cloud-demo", pii_encryption_key=None, **values)  # type: ignore[arg-type]


def test_mock_provider_is_selected_without_an_api_key() -> None:
    assert isinstance(get_provider(_settings()), MockProvider)


def test_llm_provider_with_a_mock_fallback_is_selected_with_an_api_key() -> None:
    provider = get_provider(_settings("sk-ant-dummy-for-test"))

    assert isinstance(provider, FallbackProvider)


def test_the_same_provider_is_reused_for_the_same_settings() -> None:
    # 通信の準備と、失敗の記録（待機の時間）を、リクエストをまたいで持つため
    first = get_provider(_settings("sk-ant-dummy-for-test", "claude-haiku-5-5"))
    second = get_provider(_settings("sk-ant-dummy-for-test", "claude-haiku-5-5"))
    other_model = get_provider(_settings("sk-ant-dummy-for-test", "claude-sonnet-5-5"))

    assert first is second
    assert first is not other_model


def test_the_provider_follows_the_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert isinstance(get_concierge_provider(), MockProvider)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "")  # `.env.example` をコピーして、空のままの場合
    assert isinstance(get_concierge_provider(), MockProvider)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dummy-for-test")
    assert isinstance(get_concierge_provider(), FallbackProvider)


def test_describe_provider_never_includes_the_api_key() -> None:
    assert "モック" in describe_provider(_settings())

    text = describe_provider(_settings("sk-ant-secret-value", "claude-sonnet-5-5"))

    assert "claude-sonnet-5-5" in text
    assert "sk-ant-secret-value" not in text


def test_startup_succeeds_without_an_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    from app.db import create_db_engine

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(
        "app.main.create_db_engine", lambda: create_db_engine(f"sqlite:///{tmp_path}/ai.db")
    )

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


# ---- 条件の検証（LLMが出した条件も、ここを通して検証する） ----


@pytest.mark.parametrize(
    "values",
    [
        {"party_size": 0},
        {"party_size": 51},
        {"max_minutes_from_naha": -1},
        {"category": "unknown"},
        {"date": "not-a-date"},
    ],
)
def test_conditions_reject_invalid_values(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Conditions.model_validate(values)


def test_conditions_accept_a_json_like_dict() -> None:
    conditions = Conditions.model_validate(
        {"date": "2026-11-24", "time_from": "12:00:00", "kids_ok": True, "category": "marine"}
    )

    assert conditions.date == datetime.date(2026, 11, 24)
    assert conditions.time_from == datetime.time(12)
    assert conditions.category == Category.MARINE
    assert not conditions.is_empty()


def test_empty_conditions() -> None:
    assert Conditions().is_empty()
    assert not Conditions(kids_ok=True).is_empty()


def test_the_llm_client_does_not_make_a_traveler_wait_long() -> None:
    from app.ai.factory import LLM_MAX_RETRIES, LLM_TIMEOUT_SECONDS, _build_llm_provider

    provider = _build_llm_provider("sk-ant-dummy-for-test", "claude-haiku-5-5")
    client = provider._client

    assert LLM_MAX_RETRIES == 0
    assert client.max_retries == 0
    assert client.timeout == LLM_TIMEOUT_SECONDS == 15.0


# ---- APIキーを使わない接続（Workload Identity Federation） ----


def test_llm_provider_is_selected_with_federation_settings() -> None:
    assert isinstance(get_provider(_federated()), FallbackProvider)


def test_the_workspace_id_is_optional() -> None:
    provider = get_provider(_federated(anthropic_workspace_id=None))

    assert isinstance(provider, FallbackProvider)


def test_the_same_federated_provider_is_reused() -> None:
    assert get_provider(_federated()) is get_provider(_federated())


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("anthropic_federation_rule_id", "ANTHROPIC_FEDERATION_RULE_ID"),
        ("anthropic_organization_id", "ANTHROPIC_ORGANIZATION_ID"),
        ("anthropic_service_account_id", "ANTHROPIC_SERVICE_ACCOUNT_ID"),
        ("aws_region", "AWS_REGION"),
    ],
)
def test_incomplete_federation_settings_select_the_mock_and_name_what_is_missing(
    field: str, name: str
) -> None:
    settings = _federated(**{field: None})

    text = describe_provider(settings)

    assert isinstance(get_provider(settings), MockProvider)
    assert "モック" in text
    assert name in text
    assert "dummy_for_test" not in text


def test_the_aws_region_alone_is_not_treated_as_federation() -> None:
    # クラウドでは、連携を使わなくても `AWS_REGION` がある
    settings = Settings(app_env="cloud-demo", pii_encryption_key=None, aws_region="ap-northeast-1")

    assert isinstance(get_provider(settings), MockProvider)
    assert "足りません" not in describe_provider(settings)


def test_the_api_key_takes_priority_over_federation() -> None:
    settings = Settings(
        app_env="development",
        pii_encryption_key=None,
        anthropic_api_key="sk-ant-dummy-for-test",
        anthropic_federation_rule_id="fdrl_dummy_for_test",
        anthropic_organization_id="00000000-0000-0000-0000-000000000000",
        anthropic_service_account_id="svac_dummy_for_test",
        aws_region="ap-northeast-1",
    )

    assert "連携" not in describe_provider(settings)


def test_describe_provider_for_federation_does_not_include_the_ids() -> None:
    text = describe_provider(_federated())

    assert "LLM" in text
    assert "連携" in text
    assert "claude-haiku-5-5" in text
    assert "dummy_for_test" not in text
    assert "00000000" not in text


def test_the_federated_client_uses_no_api_key_and_short_timeouts() -> None:
    from app.ai.factory import (
        TOKEN_EXCHANGE_TIMEOUT_SECONDS,
        _build_federated_llm_provider,
        _federation_config,
    )

    config = _federation_config(_federated())
    assert config is not None

    client = _build_federated_llm_provider(config, "claude-haiku-5-5")._client

    assert client.api_key is None
    assert client.max_retries == 0
    assert client.timeout == 15.0
    exchange = client.credentials._http_client
    assert exchange.timeout.read == TOKEN_EXCHANGE_TIMEOUT_SECONDS == 10.0
    assert exchange.follow_redirects is False


def test_a_token_failure_falls_back_to_the_mock_without_logging_the_ids(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.ai import factory

    def broken_provider(region: str) -> object:
        def fetch() -> str:
            raise RuntimeError("token is not available")

        return fetch

    monkeypatch.setattr(factory, "make_identity_token_provider", broken_provider)
    # 同じ設定で作ったものが残っていると、差し替えが効かないため、別の値を使う
    provider = get_provider(_federated(anthropic_federation_rule_id="fdrl_broken_for_test"))
    now = datetime.datetime(2026, 11, 23, 9, tzinfo=datetime.UTC)

    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        conditions = provider.extract_conditions("子連れで楽しめる体験", now)

    assert conditions.kids_ok is True  # モックが読み取った条件
    assert "モックで答えます" in caplog.text
    assert "for_test" not in caplog.text
