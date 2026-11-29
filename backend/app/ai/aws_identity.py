"""AWSのIAMロールの身分を示す、短命のトークンを取得する。

APIキーを使わずに、LLMのAPIに接続するために使う（Workload Identity Federation。
`docs/adr/0009-llm-workload-identity.md`）。トークンは、ログに出さない。
"""

from collections.abc import Callable

# トークンの宛先。LLM側の連携の設定と、IAMの権限の条件に、同じ値を指定する。
TOKEN_AUDIENCE = "https://api.anthropic.com"
TOKEN_SIGNING_ALGORITHM = "RS256"
# AWSのトークンの有効時間（秒）
TOKEN_LIFETIME_SECONDS = 900
# 旅行者を長く待たせないように、短くする。失敗はモックに切り替えるので、再試行はしない。
STS_CONNECT_TIMEOUT_SECONDS = 3
STS_READ_TIMEOUT_SECONDS = 5


def make_identity_token_provider(region: str) -> Callable[[], str]:
    """呼ぶたびに、新しいトークンを返す関数を作る。

    同じトークンは、2回は交換に使えないため、取得したものを使い回さない。
    交換した結果（LLMのAPIのトークン）の保持と更新は、SDKが行う。
    """
    import boto3  # クラウドでだけ使うため、ここで読み込む
    from botocore.config import Config

    # このトークンは、リージョンごとのSTSでだけ発行できる。
    client = boto3.client(
        "sts",
        region_name=region,
        config=Config(
            connect_timeout=STS_CONNECT_TIMEOUT_SECONDS,
            read_timeout=STS_READ_TIMEOUT_SECONDS,
            retries={"total_max_attempts": 1},
        ),
    )

    def fetch_identity_token() -> str:
        response = client.get_web_identity_token(
            Audience=[TOKEN_AUDIENCE],
            SigningAlgorithm=TOKEN_SIGNING_ALGORITHM,
            DurationSeconds=TOKEN_LIFETIME_SECONDS,
        )
        return str(response["WebIdentityToken"])

    return fetch_identity_token
