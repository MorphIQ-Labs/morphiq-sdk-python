"""Worked analyses: visible requests, explicit execution, receipts and honest charts."""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import matplotlib
import pytest
from jsonschema import Draft202012Validator
from support import charged, problem

from examples import book_risk_attribution as book
from examples import scenario_heatmap as heatmap
from morphiq_sdk import BooksExplainResponse, MorphIQ, OptionsRevalueResponse

matplotlib.use("Agg")
ROOT = Path(__file__).parents[1]
CONTRACT = json.loads((ROOT / "contracts/openapi.json").read_text())
CASES = json.loads((ROOT / "tests/fixtures/scenarios.json").read_text())["cases"]
QUOTE = json.loads((ROOT / "tests/fixtures/scenario_quotes.json").read_text())["cases"][0][
    "response"
]
RECIPES = [
    (heatmap, "options.revalue", "OptionsRevalueRequest", "OptionsRevalueResponse"),
    (book, "books.explain", "BooksRevalueRequest", "BooksRevalueResponse"),
]


def grid_response():
    """Synthetic chart-test values, not recorded valuations or a local pricing oracle."""
    wire = copy.deepcopy(CASES[0]["response"])
    request = heatmap.build_request().to_wire()
    wire["result"]["position"] = request["position"]
    base = wire["result"]["base"]
    base["inputs"] = {key: request[key] for key in ("option", "market", "model", "volatility")}
    wire["result"]["scenarios"] = []
    for index, point in enumerate(request["scenarios"]):
        inputs = copy.deepcopy(base["inputs"])
        inputs["market"]["spot"] = point["spot"]
        inputs["volatility"] = point["volatility"]
        wire["result"]["scenarios"].append(
            {
                "index": index,
                "status": "success",
                "inputs": inputs,
                "result": base["result"],
                "price_change": (index - 12) / 200,
                "pnl": float(index - 12),
            }
        )
    wire["metadata"] = charged(wire["metadata"], 26, 26)
    return wire


def recipe_response(module):
    if module is heatmap:
        return grid_response()
    return copy.deepcopy(
        next(case for case in CASES if case["operation"] == "books.explain")["response"]
    )


@pytest.mark.parametrize("module,operation,request_schema,response_schema", RECIPES)
def test_requests_and_display_fixtures_match_the_contract(
    module, operation, request_schema, response_schema
):
    request = module.build_request().to_wire()
    for schema, value in [
        (request_schema, request),
        (response_schema, recipe_response(module)),
        ("RateCardQuoteRequest", {"operation": operation, "request": request}),
    ]:
        Draft202012Validator({"$ref": f"#/components/schemas/{schema}", **CONTRACT}).validate(value)


@pytest.mark.parametrize("module,operation,request_schema,response_schema", RECIPES)
@pytest.mark.parametrize("execute", [False, True])
def test_cli_quotes_exact_request_and_executes_only_when_requested(
    module, operation, request_schema, response_schema, execute, monkeypatch, capsys
):
    calls = []
    quote = copy.deepcopy(QUOTE)
    quote["quote"]["total_cu"] = 37
    quote["quote"]["variable_cu"] = 37
    response = recipe_response(module)
    response["metadata"] = charged(response["metadata"], 37, 37)
    request = module.build_request().to_wire()

    def handle(wire):
        calls.append(wire)
        if wire.url.path == "/v1/rate-card:quote":
            assert json.loads(wire.content) == {"operation": operation, "request": request}
            return httpx.Response(200, json=quote)
        collection, method = operation.split(".")
        assert wire.url.path == f"/v1/{collection}:{method}"
        assert json.loads(wire.content) == request
        assert wire.headers["X-MorphIQ-Max-CU"] == "37"
        return httpx.Response(200, json=response)

    client = MorphIQ(api_key="synthetic-example-key", transport=httpx.MockTransport(handle))
    try:
        monkeypatch.setattr(module, "MorphIQ", lambda: client)
        monkeypatch.setattr(sys, "argv", [module.__name__, *(["--execute"] if execute else [])])
        module.main()
    finally:
        client.close()
    output = capsys.readouterr().out
    assert len(calls) == (2 if execute else 1)
    assert ("Execution receipt:" in output) is execute
    assert "synthetic-example-key" not in output
    assert "Conditional execution quote CU: 37" in output


@pytest.mark.parametrize("module,operation,request_schema,response_schema", RECIPES)
def test_refused_execution_retains_receipt_and_does_not_retry(
    module, operation, request_schema, response_schema, monkeypatch, capsys
):
    calls = []
    body = problem(
        "cost_limit_exceeded",
        status=409,
        metadata=charged(CASES[0]["response"]["metadata"], 0, 26),
    )

    def handle(wire):
        calls.append(wire)
        if wire.url.path == "/v1/rate-card:quote":
            return httpx.Response(200, json=QUOTE)
        assert wire.headers["X-MorphIQ-Max-CU"] == "0"
        return httpx.Response(409, json=body)

    client = MorphIQ(api_key="synthetic-key", transport=httpx.MockTransport(handle))
    try:
        monkeypatch.setattr(module, "MorphIQ", lambda: client)
        monkeypatch.setattr(sys, "argv", [module.__name__, "--execute", "--max-cu", "0"])
        with pytest.raises(SystemExit) as error:
            module.main()
    finally:
        client.close()
    assert error.value.code == 1 and len(calls) == 2
    assert "Committed CU: 0" in capsys.readouterr().out


def test_grid_chart_keeps_real_zero_and_masks_failed_cells(tmp_path, monkeypatch):
    import matplotlib.pyplot as plt

    wire = grid_response()
    failure = wire["result"]["scenarios"][0]
    failure.pop("result")
    failure.pop("pnl")
    failure.pop("price_change")
    failure.update(status="error", error=problem("model_domain"))
    response = OptionsRevalueResponse.model_validate(wire)
    figures = []
    real_close = plt.close
    monkeypatch.setattr(plt, "close", lambda figure: figures.append(figure))
    destination = tmp_path / "grid.png"
    heatmap.plot_results(response, destination)
    assert destination.read_bytes().startswith(b"\x89PNG")
    figure = figures[-1]
    image = figure.axes[0].images[0].get_array()
    assert image.mask[0, 0]
    assert not image.mask[2, 2] and image[2, 2] == 0
    assert any(text.get_text() == "model_domain" for text in figure.axes[0].texts)
    real_close(figure)


def test_grid_chart_refuses_wrong_order_or_unknown_pnl_basis(tmp_path):
    for change in ["order", "basis"]:
        wire = grid_response()
        if change == "order":
            wire["result"]["scenarios"][0]["inputs"]["market"]["spot"] = 999
        else:
            wire["result"]["pnl_basis"] = "future_basis"
        with pytest.raises(ValueError):
            heatmap.plot_results(OptionsRevalueResponse.model_validate(wire), tmp_path / "bad.png")
    assert not (tmp_path / "bad.png").exists()


def test_book_chart_uses_three_separate_partitions_and_requires_attribution(tmp_path, monkeypatch):
    import matplotlib.pyplot as plt

    wire = recipe_response(book)
    response = BooksExplainResponse.model_validate(wire)
    figures = []
    real_close = plt.close
    monkeypatch.setattr(plt, "close", lambda figure: figures.append(figure))
    book.plot_results(response, tmp_path / "book.svg")
    figure = figures[-1]
    assert len(figure.axes) == 3
    for axis in figure.axes:
        assert sum(rectangle.get_height() for rectangle in axis.patches) == pytest.approx(
            response.result.pnl
        )
    real_close(figure)
    wire["result"].pop("attribution")
    with pytest.raises(ValueError, match="missing attribution"):
        book.plot_results(BooksExplainResponse.model_validate(wire), tmp_path / "bad.svg")


@pytest.mark.parametrize("filename", ["scenario_heatmap.py", "book_risk_attribution.py"])
def test_import_needs_no_credentials_network_or_plotting(filename):
    environment = {k: v for k, v in os.environ.items() if k != "MORPHIQ_API_KEY"}
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import runpy,sys; runpy.run_path(sys.argv[1],run_name='recipe_import'); "
            "assert 'matplotlib' not in sys.modules",
            str(ROOT / "examples" / filename),
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == result.stderr == ""
