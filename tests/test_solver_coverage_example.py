"""Solver recipe contracts and honest visual treatment of incomplete/unknown evidence."""

import copy
import json
import sys
from pathlib import Path
from typing import get_args

import httpx
import matplotlib
import pytest
from jsonschema import Draft202012Validator

from examples import solver_coverage as solver
from morphiq_sdk import MorphIQ, OptionsSolveScenarioResponse
from morphiq_sdk.models import ScenarioSolveCoordinate

matplotlib.use("Agg")
ROOT = Path(__file__).parents[1]
SCHEMA = json.loads((ROOT / "contracts/openapi.json").read_text())
CASES = json.loads((ROOT / "tests/fixtures/scenarios.json").read_text())["cases"]
QUOTE = json.loads((ROOT / "tests/fixtures/scenario_quotes.json").read_text())["cases"][1][
    "response"
]


@pytest.mark.parametrize("coordinate", get_args(ScenarioSolveCoordinate))
@pytest.mark.parametrize("target", ["price", "pnl", "delta"])
def test_all_coordinates_and_three_target_families_have_valid_requests(coordinate, target):
    if coordinate == "volatility" and target != "delta":
        with pytest.raises(ValueError, match="Greek target"):
            solver.build_request(coordinate, target)
        return
    request = solver.build_request(coordinate, target)
    Draft202012Validator(
        {"$ref": "#/components/schemas/OptionsSolveScenarioRequest", **SCHEMA}
    ).validate(request.to_wire())
    assert set(solver.BOUNDS) == set(get_args(ScenarioSolveCoordinate))


@pytest.mark.parametrize("execute", [False, True])
def test_solver_has_one_quote_then_optional_single_capped_execution(execute, monkeypatch, capsys):
    calls = []
    case = next(case for case in CASES if case["name"] == "option_solve")

    def handle(wire):
        calls.append(wire)
        if wire.url.path == "/v1/rate-card:quote":
            payload = json.loads(wire.content)
            assert payload == {
                "operation": "options.solve_scenario",
                "request": solver.build_request().to_wire(),
            }
            return httpx.Response(200, json=QUOTE)
        assert wire.url.path == "/v1/options:solve-scenario"
        assert wire.headers["X-MorphIQ-Max-CU"] == str(QUOTE["quote"]["total_cu"])
        return httpx.Response(200, json=case["response"])

    client = MorphIQ(api_key="synthetic", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(solver, "MorphIQ", lambda: client)
    monkeypatch.setattr(sys, "argv", ["solve", *(["--execute"] if execute else [])])
    try:
        solver.main()
    finally:
        client.close()
    assert len(calls) == (2 if execute else 1)
    assert ("Solve receipt:" in capsys.readouterr().out) is execute


@pytest.mark.parametrize("name", ["option_solve", "option-unresolved"])
def test_native_boundary_and_unresolved_evidence_render_without_local_evaluations(
    name, tmp_path, monkeypatch
):
    import matplotlib.pyplot as plt

    case = next(case for case in CASES if case["name"] == name)
    response = OptionsSolveScenarioResponse.model_validate(case["response"])
    figures = []
    real_close = plt.close
    monkeypatch.setattr(plt, "close", lambda figure: figures.append(figure))
    destination = tmp_path / f"{name}.png"
    solver.plot_results(response, destination)
    figure = figures[-1]
    assert destination.read_bytes().startswith(b"\x89PNG")
    assert response.result.outcome in figure.axes[0].get_title()
    if name == "option-unresolved":
        assert any(patch.get_hatch() == "//" for patch in figure.axes[0].patches)
    # No inferred target-function curve: only vertical reported boundary lines.
    assert all(len(set(line.get_xdata())) == 1 for line in figure.axes[0].lines)
    real_close(figure)


@pytest.mark.parametrize("variant", ["coverage", "basis", "boundary", "sign"])
def test_new_response_variants_are_not_silently_charted(variant, tmp_path):
    body = copy.deepcopy(next(case for case in CASES if case["name"] == "option_solve")["response"])
    result = body["result"]
    if variant == "coverage":
        result["coverage"] = {"status": "future_coverage"}
    elif variant == "basis":
        result["coverage"]["basis"] = "future_basis"
    elif variant == "boundary":
        result["boundaries"] = [{"kind": "future_boundary"}]
    else:
        result["regions"][0]["sign"] = "future_sign"
    response = OptionsSolveScenarioResponse.model_validate(body)
    assert response.model_dump(exclude_unset=True) == body
    with pytest.raises(ValueError, match="Unknown"):
        solver.plot_results(response, tmp_path / "unknown.png")
    assert not (tmp_path / "unknown.png").exists()


def test_unsupported_price_for_volatility_is_rejected_before_any_request(monkeypatch):
    monkeypatch.setattr(solver, "MorphIQ", lambda: pytest.fail("No request is permitted"))
    monkeypatch.setattr(sys, "argv", ["solve", "--coordinate", "volatility", "--target", "price"])
    with pytest.raises(SystemExit) as error:
        solver.main()
    assert error.value.code == 2
