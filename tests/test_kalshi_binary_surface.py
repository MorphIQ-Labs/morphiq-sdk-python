"""Tests for the Kalshi binary-option threshold-ladder SDK workflow example."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from examples.kalshi_binary_surface import (
    SYNTHETIC_SNAPSHOT,
    build_implied_greeks_requests,
    fit_kalshi_surface,
    main,
)

ROOT = Path(__file__).resolve().parents[1]


def test_kalshi_example_imports_without_credentials():
    env = {
        k: v for k, v in os.environ.items() if k not in ("MORPHIQ_API_BASE_URL", "MORPHIQ_API_KEY")
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import examples.kalshi_binary_surface"],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout == proc.stderr == ""


def test_synthetic_fit_pools_monotonicity_and_holds_out_focal():
    fit = fit_kalshi_surface(SYNTHETIC_SNAPSHOT)
    assert fit.monotonicity_violations == 1
    assert fit.focal.ticker == "SYNTH-BELOW-6000"
    assert 5990.0 < fit.empirical_cdf.forward < 6010.0

    # Synthetic put prices must be non-decreasing in strike and above zero-rate intrinsic.
    prices = [p for _, p in fit.synthetic_put_prices]
    for prev, curr in zip(prices, prices[1:], strict=False):
        assert curr >= prev
    for strike, price in fit.synthetic_put_prices:
        assert price >= max(0.0, strike - fit.empirical_cdf.forward) - 1e-9

    # Moving the focal contract quote must not alter the leave-one-out fitted probability.
    perturbed = copy.deepcopy(SYNTHETIC_SNAPSHOT)
    for market in perturbed["markets"]:
        if market["ticker"] == "SYNTH-BELOW-6000":
            market["yes_bid_dollars"] = "0.7000"
            market["yes_ask_dollars"] = "0.7200"
    fit_perturbed = fit_kalshi_surface(perturbed)
    assert fit_perturbed.fitted_focal_probability == pytest.approx(fit.fitted_focal_probability)
    assert fit_perturbed.signal == "sell_yes"


def test_validation_rejects_crossed_quotes_and_non_positive_expiry():
    crossed = copy.deepcopy(SYNTHETIC_SNAPSHOT)
    crossed["markets"][0]["yes_bid_dollars"] = "0.4000"
    crossed["markets"][0]["yes_ask_dollars"] = "0.2000"
    with pytest.raises(ValueError, match="crossed YES quotes"):
        fit_kalshi_surface(crossed)

    expired = copy.deepcopy(SYNTHETIC_SNAPSHOT)
    expired["event"]["settlement_time"] = expired["captured_at"]
    with pytest.raises(ValueError, match="must be after captured_at"):
        fit_kalshi_surface(expired)


def test_build_implied_greeks_requests_uses_zero_rate_bsm():
    fit = fit_kalshi_surface(SYNTHETIC_SNAPSHOT)
    requests = build_implied_greeks_requests(fit)
    assert len(requests) == len(SYNTHETIC_SNAPSHOT["markets"])
    for req, (strike, price) in zip(requests, fit.synthetic_put_prices, strict=True):
        assert req.option.type == "put"
        assert req.option.exercise_style == "european"
        assert req.option.strike == strike
        assert req.market.spot == fit.empirical_cdf.forward
        assert req.market.risk_free_rate == 0.0
        assert req.market.dividend_yield == 0.0
        assert req.market_price == price
        assert req.model.id == "black_scholes_merton"


def test_local_only_cli_runs_without_credentials(capsys):
    rc = main(["--local-only"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "SYNTH-INDEX-27FEB01" in out
    assert "synthetic_put_price" in out


def test_quote_and_execute_workflow_with_wing_refusal(monkeypatch, capsys):
    seen_paths: list[str] = []
    contract_meta = {"version": "0.1.0", "sha256": "a" * 64}
    rate_card_id = {"id": "fcu-qdfp-v1", "version": "2026-11-12-regime-rate"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/v1/rate-card:quote":
            assert body["operation"] == "options.batch_implied_greeks"
            count = len(body["request"]["items"])
            total_cu = 3 * count
            return httpx.Response(
                200,
                json={
                    "metadata": {
                        "request_id": f"req-quote-{len(seen_paths)}",
                        "service_version": "1.4.0",
                        "contract": contract_meta,
                        "billing": {"charged_cu": 0, "rate_card": rate_card_id},
                    },
                    "quote": {
                        "total_cu": total_cu,
                        "fixed_cu": 0,
                        "variable_cu": total_cu,
                        "minimum_charge_cu": 0,
                        "lines": [
                            {
                                "rate_class": "implied_greeks",
                                "model": "black_scholes_merton/1",
                                "billing_unit": "contract",
                                "quantity": count,
                                "cu_per_unit": 3,
                                "variable_cu": total_cu,
                            }
                        ],
                    },
                    "resolved_models": [{"model": "black_scholes_merton/1", "quantity": count}],
                },
            )
        if request.url.path == "/v1/options:batch-implied-greeks":
            results = []
            for idx, item in enumerate(body["items"]):
                if item["option"]["strike"] == 5960.0:
                    results.append(
                        {
                            "index": idx,
                            "status": "error",
                            "error": {
                                "type": "https://developers.morphiqlabs.com/docs/errors#invalid_request",
                                "title": "Invalid request",
                                "status": 422,
                                "code": "invalid_request",
                                "detail": "synthetic wing premium outside solver bracket",
                                "field": "market_price",
                            },
                        }
                    )
                else:
                    results.append(
                        {
                            "index": idx,
                            "status": "ok",
                            "result": {
                                "price": item["market_price"],
                                "implied_volatility": {
                                    "implied_volatility": 0.145,
                                    "iterations": 4,
                                    "residual": 1e-12,
                                    "residual_basis": "price",
                                    "used_fallback": False,
                                },
                                "greeks": {
                                    "delta": -0.45,
                                    "gamma": 0.012,
                                    "vega": 42.5,
                                },
                                "model": {
                                    "id": "black_scholes_merton",
                                    "version": "bsm-analytic-v1",
                                },
                            },
                        }
                    )
            charged = 3 * sum(1 for r in results if r["status"] == "ok")
            return httpx.Response(
                200,
                json={
                    "metadata": {
                        "request_id": f"req-exec-{len(seen_paths)}",
                        "service_version": "1.4.0",
                        "contract": contract_meta,
                        "billing": {"charged_cu": charged, "rate_card": rate_card_id},
                        "engines": [
                            {
                                "name": "morphiq-risk",
                                "version": "0.46.1",
                                "revision": "deadbeef",
                            }
                        ],
                    },
                    "results": results,
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    transport = httpx.MockTransport(handler)
    from morphiq_sdk import MorphIQ as RealMorphIQ

    def fake_morphiq(*, api_key: str, **kwargs):
        return RealMorphIQ(
            api_key=api_key,
            base_url="https://api.morphiqlabs.test",
            transport=transport,
        )

    monkeypatch.setenv("MORPHIQ_API_KEY", "test-key")
    monkeypatch.setattr("examples.kalshi_binary_surface.MorphIQ", fake_morphiq)

    # Quote-only default sends only quote calls (2 chunks of 5 for 10 strikes).
    rc_quote = main(["--chunk-size", "5"])
    assert rc_quote == 0
    assert seen_paths == ["/v1/rate-card:quote", "/v1/rate-card:quote"]
    out_quote = capsys.readouterr().out
    assert "Total quoted CU: 30" in out_quote
    assert "Quote only" in out_quote

    # --execute runs quotes + 2 chunked batch_implied_greeks calls and preserves refusal.
    seen_paths.clear()
    rc_exec = main(["--chunk-size", "5", "--execute"])
    assert rc_exec == 0
    assert seen_paths == [
        "/v1/rate-card:quote",
        "/v1/rate-card:quote",
        "/v1/options:batch-implied-greeks",
        "/v1/options:batch-implied-greeks",
    ]
    out_exec = capsys.readouterr().out
    assert "refused:invalid_request" in out_exec
    assert "morphiq-risk 0.46.1 (deadbeef)" in out_exec
    assert "Commercial CU charged: 27" in out_exec
