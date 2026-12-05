"""Where does a price, position P&L or delta target occur, and what remains unresolved?

Synthetic BSM call. Default: one free quote. --execute adds one capped target solve.
The optional chart shows reported evidence, never a locally sampled pricing curve.
"""

from __future__ import annotations

import argparse
import importlib
from pathlib import Path
from typing import Literal

from morphiq_sdk import (
    APIError,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsSolveScenarioRequest,
    OptionsSolveScenarioResponse,
    ResponseError,
    ScenarioPosition,
    ScenarioSolveTargetGreek,
    ScenarioSolveTargetOptionPrice,
    ScenarioSolveTargetPositionPnl,
)
from morphiq_sdk.models import (
    ScenarioSolveBoundaryInterval,
    ScenarioSolveBoundaryPoint,
    ScenarioSolveCoordinate,
    ScenarioSolveCoverageResolved,
    ScenarioSolveCoverageUnresolved,
    ScenarioSolveTarget,
)

BOUNDS: dict[ScenarioSolveCoordinate, tuple[float, float]] = {
    "spot": (50.0, 150.0),
    "strike": (50.0, 150.0),
    "time_to_expiry": (0.05, 3.0),
    "elapsed_time": (0.0, 0.95),
    "rate": (-0.05, 0.20),
    "dividend_yield": (0.0, 0.15),
    "volatility": (0.01, 1.0),
}
Target = Literal["price", "pnl", "delta"]


def build_request(
    coordinate: ScenarioSolveCoordinate = "spot",
    target: Target = "price",
    value: float | None = None,
    lower: float | None = None,
    upper: float | None = None,
) -> OptionsSolveScenarioRequest:
    if coordinate == "volatility" and target != "delta":
        raise ValueError("Volatility coordinates require a Greek target; use IV for price targets")
    objective: ScenarioSolveTarget
    if target == "price":
        objective = ScenarioSolveTargetOptionPrice(
            kind="option_price", value=10.0 if value is None else value
        )
    elif target == "pnl":
        objective = ScenarioSolveTargetPositionPnl(
            kind="position_pnl",
            value=0.0 if value is None else value,
            position=ScenarioPosition(quantity=2.0, multiplier=100.0),
        )
    else:
        objective = ScenarioSolveTargetGreek(
            kind="greek", greek="delta", value=0.7 if value is None else value
        )
    default_lower, default_upper = BOUNDS[coordinate]
    return OptionsSolveScenarioRequest(
        option=Option(
            type="call", exercise_style="european", strike=100.0, time_to_expiry_years=1.0
        ),
        market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
        volatility=0.20,
        model=ModelSelection(id="black_scholes_merton"),
        coordinate=coordinate,
        target=objective,
        lower=default_lower if lower is None else lower,
        upper=default_upper if upper is None else upper,
    )


def print_results(response: OptionsSolveScenarioResponse) -> None:
    result = response.result
    print("Resolved model:", result.model.id, result.model.version)
    print("Target:", result.target.model_dump(exclude_unset=True), "unit:", result.target_unit)
    print("Coordinate:", result.coordinate, "unit:", result.coordinate_unit)
    print("Search range:", result.lower, result.upper)
    print("Outcome:", result.outcome, "coverage:", result.coverage.model_dump(exclude_unset=True))
    print("Fixed profile:", result.profile.model_dump(exclude_unset=True))
    print("Price evaluations:", result.price_evaluations, "(work count, NOT the CU charge)")
    print("Boundaries:")
    for boundary in result.boundaries:
        print(boundary.model_dump(exclude_unset=True))
    print("Reported sign regions:")
    for region in result.regions:
        print(region.model_dump(exclude_unset=True))
    if result.pnl_basis is not None:
        print("P&L basis:", result.pnl_basis, "reference net value:", result.reference_net_value)
    print("Incomplete coverage is not no solution. Resolved means resolved at scan resolution.")
    print("Intervals are sampled evidence; narrower features may remain undetected.")


def plot_results(response: OptionsSolveScenarioResponse, destination: Path) -> None:
    import matplotlib.pyplot as plt

    result = response.result
    coverage = result.coverage
    if not isinstance(coverage, (ScenarioSolveCoverageResolved, ScenarioSolveCoverageUnresolved)):
        raise ValueError("Unknown coverage variant; inspect the full response instead of charting")
    if coverage.basis != "scan_resolution":
        raise ValueError("Unknown coverage basis; no completeness interpretation will be invented")
    levels = {"below_target": 0, "at_target": 1, "above_target": 2}
    if any(region.sign not in levels for region in result.regions):
        raise ValueError("Unknown sign region; inspect the full response")
    if any(
        not isinstance(boundary, (ScenarioSolveBoundaryPoint, ScenarioSolveBoundaryInterval))
        for boundary in result.boundaries
    ):
        raise ValueError("Unknown boundary variant; inspect the full response")
    figure, axis = plt.subplots(figsize=(10, 4))
    for region in result.regions:
        axis.broken_barh(
            [(region.lower, region.upper - region.lower)],
            (levels[region.sign] - 0.25, 0.5),
            facecolors="tab:blue",
            alpha=0.5,
        )
    points = [b for b in result.boundaries if isinstance(b, ScenarioSolveBoundaryPoint)]
    intervals = [b for b in result.boundaries if isinstance(b, ScenarioSolveBoundaryInterval)]
    for index, point in enumerate(points):
        axis.axvline(
            point.coordinate,
            color="tab:green",
            linestyle="--",
            label="Reported point boundary" if index == 0 else None,
        )
    for index, interval in enumerate(intervals):
        axis.axvspan(
            interval.lower,
            interval.upper,
            color="tab:green",
            alpha=0.2,
            label="Sampled target interval" if index == 0 else None,
        )
    if isinstance(coverage, ScenarioSolveCoverageUnresolved):
        for index, cell in enumerate(coverage.cells):
            axis.axvspan(
                cell.lower,
                cell.upper,
                color="tab:orange",
                alpha=0.3,
                hatch="//",
                label="Unresolved cell" if index == 0 else None,
            )
    axis.set_xlim(result.lower, result.upper)
    axis.set_ylim(-0.5, 2.5)
    axis.set_yticks([0, 1, 2], ["Below target", "At target", "Above target"])
    axis.set_xlabel(f"{result.coordinate} ({result.coordinate_unit})")
    axis.set_title(f"Synthetic solve evidence · {result.outcome} · {coverage.status}")
    handles, labels = axis.get_legend_handles_labels()
    if handles:
        axis.legend(handles, labels)
    figure.text(
        0.5,
        0.02,
        "At scan resolution. This is not a function curve or a global completeness proof.",
        ha="center",
        fontsize=9,
    )
    figure.tight_layout(rect=(0, 0.05, 1, 1))
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coordinate", choices=list(BOUNDS), default="spot")
    parser.add_argument("--target", choices=["price", "pnl", "delta"], default="price")
    parser.add_argument("--value", type=float, help="Defaults: price 10, position P&L 0, delta 0.7")
    parser.add_argument("--lower", type=float)
    parser.add_argument("--upper", type=float)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--max-cu", type=int)
    parser.add_argument("--plot", type=Path)
    parser.add_argument(
        "--json", action="store_true", help="Also print the full response and metadata"
    )
    args = parser.parse_args()
    try:
        request = build_request(args.coordinate, args.target, args.value, args.lower, args.upper)
    except ValueError as error:
        parser.error(str(error))
    if args.plot:
        if not args.execute:
            parser.error("--plot requires --execute; no requests were sent")
        try:
            importlib.import_module("matplotlib.pyplot")
        except ImportError:
            parser.error("Install morphiq-sdk[plots] before requesting a chart")
    print("One quote; --execute adds exactly one target solve. No retries or local pricing.")
    print("Price is USD/share; P&L is USD for 2 contracts × 100, relative to the base model mark.")
    print("Delta is per-option, unscaled; it is not a position delta.")
    try:
        with MorphIQ() as client:
            quote = client.rate_card.quote(request)
            print("Conditional execution quote CU:", quote.quote.total_cu)
            print("Quote receipt:", quote.metadata.request_id, quote.metadata.charged_cu)
            if not args.execute:
                print("No solve submitted. Use --execute to accept the capped solve.")
                return
            ceiling = args.max_cu if args.max_cu is not None else quote.quote.total_cu
            response = client.options.solve_scenario(request, max_cu=ceiling)
        print("Solve receipt:", response.metadata.request_id, response.metadata.charged_cu)
        print_results(response)
        if args.json:
            print(response.model_dump_json(indent=2, exclude_unset=True))
        if args.plot:
            plot_results(response, args.plot)
            print("Chart:", args.plot)
    except APIError as error:
        print("API refusal:", error.status_code, error.code, error.detail, error.request_id)
        print("Trial context:", error.solve_trial)
        print("Committed CU:", error.metadata.charged_cu if error.metadata else None)
        raise SystemExit(1) from None
    except MorphIQError as error:
        print(error)
        if isinstance(error, ResponseError) and error.metadata is not None:
            print("Request ID:", error.metadata.request_id)
            print("Committed CU:", error.metadata.charged_cu)
        print("Execution or charges may be unknown. No retry was attempted.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
