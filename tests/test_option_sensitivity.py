"""First analysis: recorded numerical evidence and explicit cost/failure behavior."""

import copy
import json
import sys
from pathlib import Path

import httpx
import matplotlib
import pytest
from jsonschema import Draft202012Validator
from support import charged, problem

from examples import option_sensitivity as example
from morphiq_sdk import MorphIQ, OptionsBatchPriceResponse

matplotlib.use("Agg")
ROOT = Path(__file__).parents[1]
RECORDING = json.loads((ROOT / "tests/fixtures/option_sensitivity.json").read_text())
CASES = RECORDING["cases"]


def run_cli(monkeypatch, arguments, handler):
    client = MorphIQ(api_key="synthetic-test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(example, "MorphIQ", lambda: client)
    monkeypatch.setattr(sys, "argv", ["option_sensitivity.py", *arguments])
    try:
        example.main()
    finally:
        client.close()


def test_recorded_inputs_outputs_and_units_match_the_contract():
    schema = json.loads((ROOT / "contracts/openapi.json").read_text())
    baseline, sweep = example.build_requests()
    assert baseline.to_wire() == CASES[2]["request"]
    assert sweep.to_wire() == CASES[3]["request"]
    for case, name in zip(
        CASES,
        ["RateCardQuote", "RateCardQuote", "OptionsStandardGreeks", "OptionsBatchPrice"],
        strict=True,
    ):
        for part in ("request", "response"):
            Draft202012Validator(
                {"$ref": f"#/components/schemas/{name}{part.title()}", **schema}
            ).validate(case[part])
    # Independently recorded native fixture, not a locally calculated oracle.
    native = json.loads((ROOT / "tests/fixtures/standard_greeks.json").read_text())
    baseline_result = CASES[2]["response"]["result"]
    assert baseline_result == native["cases"][0]["response"]["result"]
    sweep_results = CASES[3]["response"]["results"]
    assert sweep_results[4]["result"]["price"] == baseline_result["price"]


@pytest.mark.parametrize(
    "arguments,expected_calls", [([], 2), (["--execute", "--max-total-cu", "11"], 4)]
)
def test_quotes_and_capped_executions_replay_without_changing_wire_values(
    arguments, expected_calls, monkeypatch, capsys
):
    calls = []

    def handle(wire):
        case = CASES[len(calls)]
        calls.append(wire)
        assert wire.url.path == case["path"]
        assert json.loads(wire.content) == case["request"]
        if len(calls) > 2:
            assert wire.headers["X-MorphIQ-Max-CU"] == str(
                CASES[len(calls) - 3]["response"]["quote"]["total_cu"]
            )
        return httpx.Response(200, json=case["response"])

    run_cli(monkeypatch, arguments, handle)
    assert len(calls) == expected_calls
    output = capsys.readouterr().out
    assert "synthetic-test-key" not in output
    if expected_calls == 4:
        result = CASES[2]["response"]["result"]
        assert str(result["price"]) in output
        for name, value in result["greeks"].items():
            assert f"{name} ({example.GREEK_UNITS[name]}): {value}" in output
        assert "Sweep minus baseline at spot 100: 0.0" in output
        for case in CASES:
            assert case["response"]["metadata"]["request_id"] in output


def test_insufficient_total_budget_stops_before_both_calculations(monkeypatch):
    calls = []

    def handle(wire):
        assert wire.url.path == "/v1/rate-card:quote"
        case = CASES[len(calls)]
        calls.append(wire)
        return httpx.Response(200, json=case["response"])

    with pytest.raises(SystemExit, match="Budget refused before any calculation"):
        run_cli(monkeypatch, ["--execute", "--max-total-cu", "10"], handle)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["--execute"],
        ["--execute", "--max-total-cu", "-1"],
        ["--plot", "x.png"],
        ["--volatility", "-0.1"],
        ["--volatility", "nan"],
        ["--volatility", "inf"],
    ],
)
def test_invalid_arguments_never_contact_the_api(arguments, monkeypatch):
    def unexpected(_):
        pytest.fail("Invalid local arguments must not send requests")

    with pytest.raises(SystemExit) as failure:
        run_cli(monkeypatch, arguments, unexpected)
    assert failure.value.code == 2


def test_changed_volatility_reaches_both_quotes(monkeypatch):
    calls = []

    def handle(wire):
        request = json.loads(wire.content)["request"]
        items = request.get("items", [request])
        assert all(item["volatility"] == 0.30 for item in items)
        assert all(item["option"]["strike"] == 100 for item in items)
        assert all(item["market"]["risk_free_rate"] == 0.05 for item in items)
        case = CASES[len(calls)]
        calls.append(wire)
        # Transport control only: quotes are replayed, not new numerical evidence.
        return httpx.Response(200, json=case["response"])

    run_cli(monkeypatch, ["--volatility", "0.30"], handle)
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["timeout", "unsupported_operation", "malformed"])
def test_later_failure_retains_baseline_receipt_without_retry(failure, monkeypatch, capsys):
    calls = []

    def handle(wire):
        calls.append(wire)
        if len(calls) <= 3:
            return httpx.Response(200, json=CASES[len(calls) - 1]["response"])
        if failure == "timeout":
            raise httpx.ReadTimeout("Synthetic timeout")
        metadata = charged(CASES[3]["response"]["metadata"], 9)
        if failure == "malformed":
            return httpx.Response(200, json={"metadata": metadata, "results": []})
        return httpx.Response(422, json=problem(failure, metadata=metadata))

    with pytest.raises(SystemExit):
        run_cli(monkeypatch, ["--execute", "--max-total-cu", "11"], handle)
    assert len(calls) == 4
    output = capsys.readouterr().out
    assert CASES[2]["response"]["metadata"]["request_id"] in output
    assert "Committed CU: 2" in output
    assert "receipts remain valid" in output and "No retry" in output
    if failure != "timeout":
        assert "Committed CU: 9" in output


def test_absent_charge_and_unavailable_greek_are_not_zero(monkeypatch, capsys):
    calls = []

    def handle(wire):
        case = copy.deepcopy(CASES[len(calls)])
        calls.append(wire)
        if len(calls) == 3:
            case["response"]["metadata"].pop("billing")
            greeks = case["response"]["result"]["greeks"]
            greeks.pop("vega")
            greeks["unavailable"] = {"vega": problem("greek_unavailable")}
        return httpx.Response(200, json=case["response"])

    run_cli(monkeypatch, ["--execute", "--max-total-cu", "11"], handle)
    output = capsys.readouterr().out
    assert "Committed CU: not reported" in output
    assert "vega (per unit volatility (1.0 = 100 percentage points)): unavailable" in output
    assert "greek_unavailable: Synthetic failure" in output
    assert "Problem(" not in output


def test_partial_sweep_preserves_gaps_and_has_nonzero_exit(monkeypatch, tmp_path, capsys):
    import matplotlib.pyplot as plt

    calls = []
    captured = []
    real_close = plt.close
    monkeypatch.setattr(plt, "close", lambda figure: captured.append(figure))

    def handle(wire):
        case = copy.deepcopy(CASES[len(calls)])
        calls.append(wire)
        if len(calls) == 4:
            case["response"]["results"][2] = {
                "index": 2,
                "status": "error",
                "error": problem("model_domain"),
            }
        return httpx.Response(200, json=case["response"])

    chart = tmp_path / "partial.png"
    with pytest.raises(SystemExit, match="Partial sweep"):
        run_cli(monkeypatch, ["--execute", "--max-total-cu", "11", "--plot", str(chart)], handle)
    figure = captured[-1]
    values = figure.axes[0].lines[0].get_ydata()
    assert len(values) == 9 and values[2] != values[2]
    assert figure.axes[0].get_ylabel() == "Option value (USD per share)"
    real_close(figure)
    assert len(calls) == 4 and chart.read_bytes().startswith(b"\x89PNG")
    assert "90.00  ERROR model_domain" in capsys.readouterr().out


def test_read_sweep_refuses_misassociated_results():
    body = copy.deepcopy(CASES[3]["response"])
    body["results"].reverse()
    with pytest.raises(ValueError, match="indices"):
        example.read_sweep(OptionsBatchPriceResponse.model_validate(body))


def test_future_batch_outcome_remains_unavailable(capsys):
    body = copy.deepcopy(CASES[3]["response"])
    body["results"][0] = {"index": 0, "status": "deferred"}
    prices = example.read_sweep(OptionsBatchPriceResponse.model_validate(body))
    assert len(prices) == 9 and prices[0] is None
    assert "Unrecognized outcome: deferred" in capsys.readouterr().out


def test_missing_plot_extra_stops_before_requests(monkeypatch):
    def missing(_):
        raise ImportError("Not installed")

    def unexpected(_):
        pytest.fail("Missing plotting extra must be detected before requests")

    monkeypatch.setattr(example.importlib, "import_module", missing)
    with pytest.raises(SystemExit) as failure:
        run_cli(monkeypatch, ["--execute", "--max-total-cu", "11", "--plot", "x.png"], unexpected)
    assert failure.value.code == 2


@pytest.mark.parametrize(
    "key,base_url,message",
    [
        (None, "http://127.0.0.1:9", "MORPHIQ_API_KEY"),
        ("secret ", "http://127.0.0.1:9", "without whitespace"),
        ("secret", "api.morphiqlabs.com", "base_url"),
    ],
)
def test_configuration_errors_are_guided_and_send_nothing(
    key, base_url, message, monkeypatch, capsys
):
    # The real client: an unroutable base URL turns any send into a transport failure.
    if key is None:
        monkeypatch.delenv("MORPHIQ_API_KEY", raising=False)
    else:
        monkeypatch.setenv("MORPHIQ_API_KEY", key)
    monkeypatch.setenv("MORPHIQ_API_BASE_URL", base_url)
    monkeypatch.setattr(sys, "argv", ["option_sensitivity.py"])
    with pytest.raises(SystemExit) as failure:
        example.main()
    assert failure.value.code == 2
    error = capsys.readouterr().err
    assert message in error and "No requests were sent" in error
    assert "Traceback" not in error


@pytest.mark.parametrize("destination", ["missing/chart.png", "chart.unknown", "."])
def test_unusable_chart_destination_stops_before_requests(
    destination, monkeypatch, tmp_path, capsys
):
    def unexpected(_):
        pytest.fail("An unusable chart destination must be detected before requests")

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as failure:
        run_cli(
            monkeypatch, ["--execute", "--max-total-cu", "11", "--plot", destination], unexpected
        )
    assert failure.value.code == 2
    assert "no requests were sent" in capsys.readouterr().err


def test_chart_write_failure_after_charges_keeps_receipts_without_retry(
    monkeypatch, tmp_path, capsys
):
    calls = []

    def handle(wire):
        case = CASES[len(calls)]
        calls.append(wire)
        return httpx.Response(200, json=case["response"])

    def refuse(*_):
        raise PermissionError("Synthetic write refusal")

    monkeypatch.setattr(example, "plot_results", refuse)
    with pytest.raises(SystemExit, match="No retry"):
        run_cli(
            monkeypatch,
            ["--execute", "--max-total-cu", "11", "--plot", str(tmp_path / "chart.png")],
            handle,
        )
    assert len(calls) == 4
    output = capsys.readouterr().out
    assert "Chart not saved: Synthetic write refusal" in output
    assert "receipts remain valid" in output
    assert CASES[3]["response"]["metadata"]["request_id"] in output


@pytest.mark.parametrize(
    "value,label", [(0.20, "20%"), (0.225, "22.5%"), (0.30, "30%"), (0.07, "7%")]
)
def test_chart_title_keeps_fractional_volatility(value, label):
    assert example.percent(value) == label


@pytest.mark.parametrize("retry_after", ["30", None])
def test_rate_limit_prints_retry_guidance_without_retry(retry_after, monkeypatch, capsys):
    calls = []

    def handle(wire):
        calls.append(wire)
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        return httpx.Response(429, json=problem("rate_limited", status=429), headers=headers)

    with pytest.raises(SystemExit):
        run_cli(monkeypatch, [], handle)
    assert len(calls) == 1
    output = capsys.readouterr().out
    assert "API refusal: 429" in output and "No retry" in output
    assert ("Retry-After: 30" in output) == (retry_after is not None)
