from typing import Any

import pytest

from app.ai.aws_identity import make_identity_token_provider


class _FakeSts:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get_web_identity_token(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        return {"WebIdentityToken": f"dummy-token-{len(self.calls)}"}


def test_a_new_token_is_requested_from_the_regional_sts_each_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    sts = _FakeSts()
    created: list[tuple[str, dict[str, Any]]] = []

    def fake_client(service: str, **kwargs: Any) -> _FakeSts:
        created.append((service, kwargs))
        return sts

    monkeypatch.setattr(boto3, "client", fake_client)

    fetch = make_identity_token_provider("ap-northeast-1")

    # 同じトークンは、交換に2回使えないため、毎回、取り直す
    assert [fetch(), fetch()] == ["dummy-token-1", "dummy-token-2"]
    assert sts.calls[0] == {
        "Audience": ["https://api.anthropic.com"],
        "SigningAlgorithm": "RS256",
        "DurationSeconds": 900,
    }
    service, kwargs = created[0]
    assert (service, kwargs["region_name"]) == ("sts", "ap-northeast-1")
    config = kwargs["config"]
    assert (config.connect_timeout, config.read_timeout) == (3, 5)
    assert config.retries == {"total_max_attempts": 1}
    assert len(created) == 1
