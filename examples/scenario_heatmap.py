"""What happens to a long call if spot and volatility move together?

Synthetic inputs, no market data. Default: one free quote, no execution.
Run: python examples/scenario_heatmap.py --execute --plot scenario-risk.png
"""

from __future__ import annotations

import argparse
import importlib
import math
from pathlib import Path

from morphiq_sdk import (
    APIError,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsRevalueRequest,
    OptionsRevalueResponse,
    ResponseError,
    ScenarioError,
    ScenarioPoint,
    ScenarioPosition,
    ScenarioSuccess,
)

SPOTS = (80.0, 90.0, 100.0, 110.0, 120.0)
VOLATILITIES = (0.10, 0.15, 0.20, 0.25, 0.30)


def build_request() -> OptionsRevalueRequest:
    """Rows are volatility, columns spot; the service preserves this exact order."""
    return OptionsRevalueRequest(
        option=Option(
            type="call", exercise_style="european", strike=100.0, time_to_expiry_years=0.5
        ),
        market=Market(spot=100.0, risk_free_rate=0.04, dividend_yield=0.01),
        model=ModelSelection(id="black_scholes_merton"),
        volatility=0.20,
        position=ScenarioPosition(quantity=2.0, multiplier=100.0),
        scenarios=[
            ScenarioPoint(spot=spot, volatility=volatility)
            for volatility in VOLATILITIES
            for spot in SPOTS
        ],
    )


def print_results(response: OptionsRevalueResponse) -> None:
    print("Synthetic long 2 calls, multiplier 100; quote currency USD.")
    print("P&L is change from the base model mark, not trade entry or a forecast.")
    print(f"Base option price per share: {response.result.base.result.price:.6f}")
    print("index  spot     annual vol  position P&L / refusal")
    for item in response.result.scenarios:
        if isinstance(item, ScenarioSuccess):
            print(
                f"{item.index:5}  {item.inputs.market.spot:7.2f}  "
                f"{item.inputs.volatility:10.2%}  {item.pnl}"
            )
        elif isinstance(item, ScenarioError):
            print(f"{item.index:5}  ERROR {item.error.code}: {item.error.detail}")
        else:
            print(f"{item.index:5}  Unrecognized outcome: {item.status}")


def plot_results(response: OptionsRevalueResponse, destination: Path) -> None:
    """Plot only reported P&L. Failed, unknown and missing quantities remain gaps."""
    import matplotlib.pyplot as plt

    if response.result.pnl_basis != "base_model_value":
        raise ValueError("The heatmap requires the reported base-model-value P&L basis")
    if len(response.result.scenarios) != len(SPOTS) * len(VOLATILITIES):
        raise ValueError("The response does not contain the complete requested grid")
    matrix = [[float("nan") for _ in SPOTS] for _ in VOLATILITIES]
    labels = [["unavailable" for _ in SPOTS] for _ in VOLATILITIES]
    for item in response.result.scenarios:
        row, column = divmod(item.index, len(SPOTS))
        if item.inputs.market.spot != SPOTS[column] or item.inputs.volatility != VOLATILITIES[row]:
            raise ValueError("The response inputs do not match the requested grid order")
        if isinstance(item, ScenarioSuccess) and item.pnl is not None:
            matrix[row][column] = item.pnl
            labels[row][column] = f"{item.pnl:+.0f}"
        elif isinstance(item, ScenarioError):
            labels[row][column] = item.error.code
    bound = max(
        (abs(value) for row in matrix for value in row if math.isfinite(value)), default=1.0
    )
    cmap = plt.get_cmap("RdBu").with_extremes(bad="lightgray")
    figure, axis = plt.subplots(figsize=(10, 5))
    image = axis.imshow(matrix, origin="lower", cmap=cmap, vmin=-bound or -1, vmax=bound or 1)
    axis.set_xticks(range(len(SPOTS)), [f"{spot:g}" for spot in SPOTS])
    axis.set_yticks(range(len(VOLATILITIES)), [f"{vol:.0%}" for vol in VOLATILITIES])
    for row in range(len(VOLATILITIES)):
        for column in range(len(SPOTS)):
            axis.text(column, row, labels[row][column], ha="center", va="center", fontsize=8)
    axis.set(xlabel="Underlying spot (USD)", ylabel="Annual volatility")
    axis.set_title("Synthetic long-call position: model P&L versus the base mark")
    figure.colorbar(image, ax=axis, label="Position P&L (USD); gray cells have no value")
    figure.tight_layout()
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Add one capped revaluation request")
    parser.add_argument(
        "--max-cu", type=int, help="Execution ceiling; defaults to the quoted total"
    )
    parser.add_argument(
        "--plot", type=Path, help="Save a chart; requires --execute and the plots extra"
    )
    args = parser.parse_args()
    if args.plot:
        if not args.execute:
            parser.error("--plot requires --execute; no requests were sent")
        try:
            importlib.import_module("matplotlib.pyplot")
        except ImportError:
            parser.error("Install morphiq-sdk[plots] before requesting a chart")
    request = build_request()
    print("Synthetic 5 × 5 grid: 25 points plus the base; account limits still apply.")
    print("One quote request; --execute adds exactly one calculation. No retries.")
    try:
        with MorphIQ() as client:
            quote = client.rate_card.quote(request)
            print("Conditional execution quote CU:", quote.quote.total_cu)
            print("Quote receipt:", quote.metadata.request_id, quote.metadata.charged_cu)
            if not args.execute:
                print("No calculation submitted. Use --execute to accept a capped calculation.")
                return
            ceiling = args.max_cu if args.max_cu is not None else quote.quote.total_cu
            response = client.options.revalue(request, max_cu=ceiling)
        print("Execution receipt:", response.metadata.request_id, response.metadata.charged_cu)
        print("Contract:", response.metadata.contract.sha256)
        print_results(response)
        if args.plot:
            plot_results(response, args.plot)
            print("Chart:", args.plot)
    except APIError as error:
        print("API refusal:", error.status_code, error.code, error.detail)
        print("Request ID:", error.request_id)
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
