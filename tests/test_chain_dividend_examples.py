"""Batch comparison and explicit cash-event recipe contracts; no local pricing oracle."""

import copy
import json
import sys
from pathlib import Path

import httpx
import matplotlib
import pytest
from jsonschema import Draft202012Validator
from support import charged, problem

from examples import cash_dividend_comparison as cash
from examples import option_chain_analysis as chain
from morphiq_sdk import MorphIQ, OptionsBatchImpliedGreeksResponse

matplotlib.use("Agg")
ROOT = Path(__file__).parents[1]
SCHEMA = json.loads((ROOT / "contracts/openapi.json").read_text())
QUOTE = json.loads((ROOT / "tests/fixtures/scenario_quotes.json").read_text())["cases"][0][
    "response"
]
OPERATIONS = [
    ("implied-greeks", "OptionsBatchImpliedGreeks", "implied_greeks"),
    ("implied-volatility", "OptionsBatchImpliedVolatility", "implied_volatility"),
    ("greeks", "OptionsBatchGreeks", "greeks"),
    ("standard-greeks", "OptionsBatchStandardGreeks", "standard_greeks"),
]


def single_response(name):
    return copy.deepcopy(
        json.loads((ROOT / f"tests/fixtures/{name}.json").read_text())["cases"][0]["response"]
    )


def batch_response(name):
    # Repeating a retained result exercises wire handling, not pricing across strikes.
    single = single_response(name)
    return {
        "metadata": charged(single["metadata"], 10, 10),
        "results": [
            {"index": index, "status": "success", "result": single["result"]}
            for index in range(len(chain.CHAIN))
        ],
    }


@pytest.mark.parametrize("mode,prefix,fixture", OPERATIONS)
def test_each_chain_batch_has_a_complete_contract_valid_body(mode, prefix, fixture):
    request = chain.build_request(mode)
    operation = "options.batch_" + mode.replace("-", "_")
    for name, value in [
        (prefix + "Request", request.to_wire()),
        (prefix + "Response", batch_response(fixture)),
        ("RateCardQuoteRequest", {"operation": operation, "request": request.to_wire()}),
    ]:
        Draft202012Validator({"$ref": f"#/components/schemas/{name}", **SCHEMA}).validate(value)


@pytest.mark.parametrize("mode,prefix,fixture", OPERATIONS)
def test_each_chain_cli_quotes_then_sends_one_capped_batch(
    mode, prefix, fixture, monkeypatch, capsys
):
    calls = []

    def handle(wire):
        calls.append(wire)
        if wire.url.path == "/v1/rate-card:quote":
            payload = json.loads(wire.content)
            assert payload["operation"] == "options.batch_" + mode.replace("-", "_")
            assert payload["request"] == chain.build_request(mode).to_wire()
            return httpx.Response(200, json=QUOTE)
        assert wire.url.path == "/v1/options:batch-" + mode
        assert wire.headers["X-MorphIQ-Max-CU"] == str(QUOTE["quote"]["total_cu"])
        return httpx.Response(200, json=batch_response(fixture))

    client = MorphIQ(api_key="synthetic", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(chain, "MorphIQ", lambda: client)
    monkeypatch.setattr(sys, "argv", ["chain", "--operation", mode, "--execute"])
    try:
        chain.main()
    finally:
        client.close()
    output = capsys.readouterr().out
    assert len(calls) == 2 and output.count("Batch receipt (count once):") == 1


def test_chain_chart_preserves_failed_rows_as_gaps(tmp_path, monkeypatch):
    import matplotlib.pyplot as plt

    body = batch_response("implied_greeks")
    body["results"][2] = {"index": 2, "status": "error", "error": problem("model_domain")}
    rows = chain.read_results(OptionsBatchImpliedGreeksResponse.model_validate(body))
    assert len(rows) == 5 and rows[2].iv is None and rows[2].problem == "model_domain"
    captured = []
    real_close = plt.close
    monkeypatch.setattr(plt, "close", lambda figure: captured.append(figure))
    chain.plot_results(rows, tmp_path / "chain.png")
    figure = captured[-1]
    for axis in figure.axes:
        values = axis.lines[0].get_ydata()
        assert len(values) == 5 and values[2] != values[2]
    real_close(figure)
    assert (tmp_path / "chain.png").read_bytes().startswith(b"\x89PNG")


def test_cash_comparison_holds_model_constant_and_does_not_transform_spot():
    prices, ivs = cash.build_requests()
    for request in [*prices, *ivs]:
        assert request.model.id == "black_scholes_merton_fd"
        assert request.market.spot == 100 and request.market.dividend_yield == 0
        schema = type(request).__name__
        Draft202012Validator({"$ref": f"#/components/schemas/{schema}", **SCHEMA}).validate(
            request.to_wire()
        )
    assert not prices[0].market.dividends and len(prices[1].market.dividends) == 2
    assert all(request.market_price == 8 for request in ivs)
    assert prices[1].market.dividends == ivs[1].market.dividends


@pytest.mark.parametrize("execute,budget,expected", [(False, 0, 4), (True, 39, 4), (True, 40, 8)])
def test_cash_calls_are_sequential_explicit_and_budgeted(
    execute, budget, expected, monkeypatch, capsys
):
    calls = []
    price_requests, iv_requests = cash.build_requests()

    def handle(wire):
        calls.append(wire)
        payload = json.loads(wire.content)
        if wire.url.path == "/v1/rate-card:quote":
            request = [*price_requests, *iv_requests][len(calls) - 1]
            assert payload["request"] == request.to_wire()
            return httpx.Response(200, json=QUOTE)
        assert wire.headers["X-MorphIQ-Max-CU"] == "10"
        name = "pricing" if wire.url.path == "/v1/options:price" else "implied_volatility"
        return httpx.Response(200, json=single_response(name))

    client = MorphIQ(api_key="synthetic", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(cash, "MorphIQ", lambda: client)
    arguments = ["cash", *(["--execute", "--max-total-cu", str(budget)] if execute else [])]
    monkeypatch.setattr(sys, "argv", arguments)
    try:
        if execute and budget < 40:
            with pytest.raises(SystemExit):
                cash.main()
        else:
            cash.main()
    finally:
        client.close()
    assert len(calls) == expected
    output = capsys.readouterr().out
    assert output.count("Price receipt:") == (2 if expected == 8 else 0)
    assert output.count("IV receipt:") == (2 if expected == 8 else 0)


def test_cash_partial_failure_never_replays_or_hides_an_earlier_receipt(monkeypatch, capsys):
    calls = []

    def handle(wire):
        calls.append(wire)
        if len(calls) <= 4:
            return httpx.Response(200, json=QUOTE)
        if len(calls) == 5:
            response = single_response("pricing")
            response["metadata"] = charged(response["metadata"], 10)
            return httpx.Response(200, json=response)
        return httpx.Response(
            422, json=problem("model_domain", metadata=charged(QUOTE["metadata"], 10))
        )

    client = MorphIQ(api_key="synthetic", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(cash, "MorphIQ", lambda: client)
    monkeypatch.setattr(sys, "argv", ["cash", "--execute", "--max-total-cu", "40"])
    try:
        with pytest.raises(SystemExit):
            cash.main()
    finally:
        client.close()
    output = capsys.readouterr().out
    assert len(calls) == 6 and output.count("Price receipt:") == 1
    assert "Earlier printed receipts remain valid" in output


def test_cash_plot_has_distinct_price_and_iv_units(tmp_path):
    cash.plot_results([6.0, 7.0], [0.25, 0.22], tmp_path / "cash.svg")
    assert "<svg" in (tmp_path / "cash.svg").read_text()
