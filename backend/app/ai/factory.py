"""設定から、AIプロバイダーを選ぶ。

次の順で選ぶ。LLM（Claude）を使う場合は、失敗したときに、モックに切り替える。

1. `ANTHROPIC_API_KEY` があれば、そのキーでLLMに接続する
2. 連携の設定がそろっていれば、AWSのIAMロールのトークンで、LLMに接続する（キーは使わない）
3. どちらもなければ、ルールベースのモックだけを使う（キーのない環境でも、AI相談が動く）
"""

from dataclasses import dataclass, field
from functools import lru_cache

import anthropic

from app.ai.aws_identity import make_identity_token_provider
from app.ai.fallback import FallbackProvider
from app.ai.llm_provider import LlmProvider
from app.ai.mock_provider import MockProvider
from app.ai.provider import ConciergeProvider
from app.config import Settings

# LLMの応答を待つ時間（秒）と、失敗したときの再試行の回数。デモで、長く待たせないために短くする。
# 再試行を入れると、最悪の待ちが倍になる。失敗はモックに切り替えるので、再試行はしない。
LLM_TIMEOUT_SECONDS = 15.0
LLM_MAX_RETRIES = 0
# 連携で、AWSのトークンをLLMのAPIのトークンに交換するときに、待つ時間（秒）
TOKEN_EXCHANGE_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class FederationConfig:
    """連携で接続するための設定。IDは、ログに出さないように、`repr` から外す。"""

    federation_rule_id: str = field(repr=False)
    organization_id: str = field(repr=False)
    service_account_id: str = field(repr=False)
    # ルールが対象にするワークスペースが1つなら、指定しなくてもよい。
    workspace_id: str | None = field(repr=False)
    region: str


def _missing_federation_settings(settings: Settings) -> list[str]:
    """連携を設定しようとしていて、足りない環境変数の名前を返す。

    連携のIDが1つもない場合は、設定しようとしていないとみなして、空を返す。
    """
    ids = (
        settings.anthropic_federation_rule_id,
        settings.anthropic_organization_id,
        settings.anthropic_service_account_id,
        settings.anthropic_workspace_id,
    )
    if not any(ids):
        return []
    required = {
        "ANTHROPIC_FEDERATION_RULE_ID": settings.anthropic_federation_rule_id,
        "ANTHROPIC_ORGANIZATION_ID": settings.anthropic_organization_id,
        "ANTHROPIC_SERVICE_ACCOUNT_ID": settings.anthropic_service_account_id,
        "AWS_REGION": settings.aws_region,
    }
    return [name for name, value in required.items() if value is None]


def _federation_config(settings: Settings) -> FederationConfig | None:
    """連携の設定がそろっていれば返す。そろっていなければ None。"""
    rule_id = settings.anthropic_federation_rule_id
    organization_id = settings.anthropic_organization_id
    service_account_id = settings.anthropic_service_account_id
    region = settings.aws_region
    if rule_id is None or organization_id is None or service_account_id is None or region is None:
        return None
    return FederationConfig(
        federation_rule_id=rule_id,
        organization_id=organization_id,
        service_account_id=service_account_id,
        workspace_id=settings.anthropic_workspace_id,
        region=region,
    )


@lru_cache(maxsize=4)
def _build_llm_provider(api_key: str, model: str) -> LlmProvider:
    """LLMプロバイダーを作る。通信の準備（クライアント）を、使い回すため、同じ値なら1つだけ作る。"""
    client = anthropic.Anthropic(
        api_key=api_key, timeout=LLM_TIMEOUT_SECONDS, max_retries=LLM_MAX_RETRIES
    )
    return LlmProvider(client, model)


@lru_cache(maxsize=4)
def _build_federated_llm_provider(config: FederationConfig, model: str) -> LlmProvider:
    """連携で接続するLLMプロバイダーを作る。取得したトークンは、クライアントが保持して更新する。"""
    credentials = anthropic.WorkloadIdentityCredentials(
        identity_token_provider=make_identity_token_provider(config.region),
        federation_rule_id=config.federation_rule_id,
        organization_id=config.organization_id,
        service_account_id=config.service_account_id,
        workspace_id=config.workspace_id,
        http_client=anthropic.DefaultHttpxClient(
            timeout=TOKEN_EXCHANGE_TIMEOUT_SECONDS, follow_redirects=False
        ),
    )
    client = anthropic.Anthropic(
        credentials=credentials, timeout=LLM_TIMEOUT_SECONDS, max_retries=LLM_MAX_RETRIES
    )
    return LlmProvider(client, model)


@lru_cache(maxsize=4)
def _build_fallback_provider(api_key: str, model: str) -> FallbackProvider:
    """失敗の記録（待機の時間）を、リクエストをまたいで持つため、同じ値なら1つだけ作る。"""
    return FallbackProvider(_build_llm_provider(api_key, model), MockProvider())


@lru_cache(maxsize=4)
def _build_federated_fallback_provider(config: FederationConfig, model: str) -> FallbackProvider:
    """連携の場合の、失敗したらモックに切り替えるプロバイダー。同じ値なら1つだけ作る。"""
    return FallbackProvider(_build_federated_llm_provider(config, model), MockProvider())


def get_provider(settings: Settings) -> ConciergeProvider:
    """設定に合った、AIプロバイダーを返す。"""
    if settings.anthropic_api_key is not None:
        return _build_fallback_provider(settings.anthropic_api_key, settings.anthropic_model)
    federation = _federation_config(settings)
    if federation is not None:
        return _build_federated_fallback_provider(federation, settings.anthropic_model)
    return MockProvider()


def describe_provider(settings: Settings) -> str:
    """起動のときに、ログへ出す説明。キーとIDは含めない。"""
    if settings.anthropic_api_key is not None:
        return (
            f"AIコンシェルジュ: LLM（モデル: {settings.anthropic_model}、認証: APIキー）。"
            "失敗したときは、モックで答えます"
        )
    if _federation_config(settings) is not None:
        return (
            f"AIコンシェルジュ: LLM（モデル: {settings.anthropic_model}、"
            "認証: AWSのIAMロールとの連携）。失敗したときは、モックで答えます"
        )
    missing = _missing_federation_settings(settings)
    if missing:
        return (
            "AIコンシェルジュ: ルールベースのモック"
            f"（連携の設定が足りません: {'、'.join(missing)}）"
        )
    return "AIコンシェルジュ: ルールベースのモック（ANTHROPIC_API_KEY と連携の設定が未設定）"
