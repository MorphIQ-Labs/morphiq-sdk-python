"""A malformed result must not erase independently valid committed-CU evidence."""

import json
import sys
from pathlib import Path

import httpx
import pytest
from support import charged

from examples import (
    book_risk_attribution,
    cash_dividend_comparison,
    option_chain_analysis,
    scenario_heatmap,
    solver_coverage,
)
from morphiq_sdk import MorphIQ

ROOT = Path(__file__).parents[1]
QUOTE = json.loads((ROOT / "tests/fixtures/scenario_quotes.json").read_text())["cases"][0][
    "response"
]


@pytest.mark.parametrize(
    "module,arguments,quote_count",
    [
        (scenario_heatmap, ["--execute"], 1),
        (book_risk_attribution, ["--execute"], 1),
        (option_chain_analysis, ["--execute"], 1),
        (cash_dividend_comparison, ["--execute", "--max-total-cu", "40"], 4),
        (solver_coverage, ["--execute"], 1),
    ],
)
def test_malformed_result_keeps_the_reported_charge(
    module, arguments, quote_count, monkeypatch, capsys
):
    calls = []

    def handle(wire):
        calls.append(wire)
        if wire.url.path == "/v1/rate-card:quote":
            return httpx.Response(200, json=QUOTE)
        return httpx.Response(200, json={"metadata": charged(QUOTE["metadata"], 9), "result": {}})

    client = MorphIQ(api_key="receipt-test-key", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(module, "MorphIQ", lambda: client)
    monkeypatch.setattr(sys, "argv", [module.__name__, *arguments])
    try:
        with pytest.raises(SystemExit) as failure:
            module.main()
    finally:
        client.close()
    output = capsys.readouterr().out
    assert failure.value.code == 1 and len(calls) == quote_count + 1
    assert "Committed CU: 9" in output
    assert QUOTE["metadata"]["request_id"] in output
    assert "receipt-test-key" not in output
