"""Authenticated, non-billable account reads over HTTP."""

import asyncio

import httpx
import pytest

import morphiq_sdk as sdk


def read(handler, mode="sync"):
    settings = {"api_key": "fixture-key", "transport": httpx.MockTransport(handler)}
    if mode == "sync":
        with sdk.MorphIQ(**settings) as client:
            return client.account.get()

    async def run():
        async with sdk.AsyncMorphIQ(**settings) as client:
            return await client.account.get()

    return asyncio.run(run())


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_account_read(mode, account_response):
    def handler(request):
        assert request.method == "GET" and request.url.raw_path == b"/v1/account"
        assert request.headers["authorization"] == "Bearer fixture-key"
        assert "x-morphiq-max-cu" not in request.headers
        assert not request.content
        return httpx.Response(
            200, json=account_response, headers={"cache-control": "private, no-store"}
        )

    result = read(handler, mode)
    assert isinstance(result, sdk.AccountGetResponse)
    assert result.account.usage.deposited_cu_all_time == 2**64 - 1
    assert result.account.usage.provisional
    assert result.account.policy.limit_scope == "instance"
    assert result.account.budget.allowance_cu == 5000
    assert result.metadata.charged_cu == 0
    assert result.headers["cache-control"] == "private, no-store"


def test_account_requires_key_and_has_no_selector(monkeypatch):
    monkeypatch.delenv("MORPHIQ_API_KEY", raising=False)
    with sdk.MorphIQ(
        transport=httpx.MockTransport(lambda _: pytest.fail("sent request"))
    ) as client:
        with pytest.raises(ValueError, match="api_key"):
            client.account.get()
        with pytest.raises(TypeError):
            client.account.get(account_id="other")


@pytest.mark.parametrize("invalid", [-1, 2**64, "1", True, 1.5, None])
def test_invalid_counter_preserves_receipt(account_response, invalid):
    account_response["account"]["usage"]["settled_cu_all_time"] = invalid
    with pytest.raises(sdk.ResponseError) as caught:
        read(lambda _: httpx.Response(200, json=account_response))
    assert caught.value.metadata.charged_cu == 0


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_read_limit_is_not_retried(mode, account_response):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            429,
            headers={"retry-after": "10"},
            json={
                "type": "https://developers.morphiqlabs.com/docs/errors#rate_limited",
                "title": "Rate limited",
                "status": 429,
                "code": "rate_limited",
                "detail": "Try again later",
                "metadata": account_response["metadata"],
            },
        )

    with pytest.raises(sdk.RateLimitError) as caught:
        read(handler, mode)
    assert caught.value.retry_delay() == 10
    assert caught.value.metadata.charged_cu == 0
    assert len(calls) == 1


def test_account_timeout_is_non_billable():
    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(sdk.RequestTimeout, match="performs no calculation or CU charge"):
        read(timeout)


def test_account_example_handles_suspended_account_without_policy(
    account_response, monkeypatch, capsys
):
    from examples import account

    body = account_response["account"]
    body.pop("policy")
    body.pop("budget")
    body["status"] = "suspended"
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=account_response)

    monkeypatch.setattr(
        account,
        "MorphIQ",
        lambda: sdk.MorphIQ(api_key="fixture-key", transport=httpx.MockTransport(handler)),
    )
    account.main()
    output = capsys.readouterr().out
    assert "suspended" in output and "CU charged for this read 0" in output
    assert "fixture-key" not in output and body["account_id"] not in output
    assert calls == ["/v1/account"]
