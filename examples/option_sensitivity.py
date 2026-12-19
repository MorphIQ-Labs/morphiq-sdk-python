"""Price a synthetic European call, read its Greeks, then change spot.

Default: two quotes, no calculation. Add --execute --max-total-cu N to run.
Optional: --plot sensitivity.png (requires morphiq-sdk[plots]).
"""

from __future__ import annotations

import argparse
import importlib
import os
from pathlib import Path

from pydantic import ValidationError

from morphiq_sdk import (
    APIError,
    BatchFailure,
    BatchSuccess,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsBatchPriceRequest,
    OptionsBatchPriceResponse,
    OptionsPriceRequest,
    OptionsStandardGreeksRequest,
    RateLimitError,
    ResponseError,
    ResponseMetadata,
)

SPOTS = (80.0, 85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 120.0)
GREEK_UNITS = {
    "delta": "per unit spot",
    "gamma": "per spot squared",
    "theta": "per year",
    "vega": "per unit volatility (1.0 = 100 percentage points)",
    "rho": "per unit rate (1.0 = 100 percentage points)",
}


def build_requests(
    volatility: float = 0.20,
) -> tuple[OptionsStandardGreeksRequest, OptionsBatchPriceRequest]:
    """Hold every input except spot constant across the sweep."""
    option = Option(type="call", exercise_style="european", strike=100.0, time_to_expiry_years=1.0)
    model = ModelSelection(id="black_scholes_merton")
    baseline = OptionsStandardGreeksRequest(
        option=option,
        market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
        model=model,
        volatility=volatility,
    )
    sweep = OptionsBatchPriceRequest(
        items=[
            OptionsPriceRequest(
                option=option,
                market=Market(spot=spot, risk_free_rate=0.05, dividend_yield=0.0),
                model=model,
                volatility=volatility,
            )
            for spot in SPOTS
        ]
    )
    return baseline, sweep


def print_receipt(label: str, metadata: ResponseMetadata) -> None:
    """Print reported evidence; absent commercial CU is never treated as zero."""
    charge = metadata.charged_cu
    print(f"{label} request ID: {metadata.request_id}")
    print("Committed CU:", charge if charge is not None else "not reported")
    print("API version:", metadata.service_version, "contract:", metadata.contract.sha256)
    for engine in metadata.engines or []:
        print("Engine:", engine.name, engine.version, engine.revision)


def read_sweep(response: OptionsBatchPriceResponse) -> list[float | None]:
    """Keep all nine rows, including failed points, associated with their inputs."""
    if [item.index for item in response.results] != list(range(len(SPOTS))):
        raise ValueError("Response indices do not match the nine requested spots")
    prices: list[float | None] = []
    print("Spot (USD)  Option value (USD/share) / refusal")
    for spot, item in zip(SPOTS, response.results, strict=True):
        if isinstance(item, BatchSuccess):
            prices.append(item.result.price)
            print(
                f"{spot:10.2f}  {item.result.price:.10f}  "
                f"{item.result.model.id} ({item.result.model.version})"
            )
        elif isinstance(item, BatchFailure):
            prices.append(None)
            print(f"{spot:10.2f}  ERROR {item.error.code}: {item.error.detail}")
        else:
            prices.append(None)
            print(f"{spot:10.2f}  Unrecognized outcome: {item.status}")
    return prices


def percent(value: float) -> str:
    """0.20 -> 20%, 0.225 -> 22.5%: keep fractional percentages without padding."""
    return f"{value * 100:.2f}".rstrip("0").rstrip(".") + "%"


def plot_destination_problem(destination: Path) -> str | None:
    """Describe why a chart could not be written, checked before any request."""
    from matplotlib.backend_bases import FigureCanvasBase

    formats = FigureCanvasBase.get_supported_filetypes()
    if destination.suffix.lower().lstrip(".") not in formats:
        return f"--plot needs a file name ending in one of: {', '.join(sorted(formats))}"
    if destination.is_dir():
        return f"--plot {destination} is a directory; name a file such as sensitivity.png"
    folder = destination.parent
    if not folder.is_dir():
        return f"--plot folder {folder} does not exist; create it or choose another path"
    target = destination if destination.exists() else folder
    if not os.access(target, os.W_OK):
        return f"--plot {destination} is not writable; choose another path"
    return None


def plot_results(prices: list[float | None], volatility: float, destination: Path) -> None:
    """Draw returned prices only; refused points remain gaps in the line."""
    import matplotlib.pyplot as plt

    figure, axis = plt.subplots(figsize=(8, 5))
    axis.plot(SPOTS, [float("nan") if price is None else price for price in prices], "o-")
    axis.axvline(100.0, color="gray", linestyle="--", linewidth=1, label="Base spot = strike")
    axis.set(
        xlabel="Underlying spot (USD)",
        ylabel="Option value (USD per share)",
        title=f"Synthetic European call · annual volatility {percent(volatility)}",
    )
    axis.legend()
    figure.text(
        0.5,
        0.02,
        "Strike 100 · expiry 1 year · rate 5% · yield 0% · Black–Scholes–Merton\n"
        "Markers are returned prices; lines connect samples. Failed points are gaps.",
        ha="center",
        fontsize=8,
    )
    figure.tight_layout(rect=(0, 0.09, 1, 1))
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--volatility", type=float, default=0.20, help="Annual decimal, e.g. 0.30")
    parser.add_argument("--execute", action="store_true", help="Add two sequential calculations")
    parser.add_argument("--max-total-cu", type=int, help="Required execution budget for both calls")
    parser.add_argument(
        "--plot", type=Path, help="Save a chart; requires --execute and plots extra"
    )
    args = parser.parse_args()
    if args.volatility < 0:
        parser.error("--volatility must be nonnegative; use decimals, e.g. 0.20 for 20%")
    if args.execute and (args.max_total_cu is None or args.max_total_cu < 0):
        parser.error("--execute requires a nonnegative --max-total-cu; no requests were sent")
    if args.plot:
        if not args.execute:
            parser.error("--plot requires --execute; no requests were sent")
        try:
            importlib.import_module("matplotlib.pyplot")
        except ImportError:
            parser.error("Install morphiq-sdk[plots] before requesting a chart")
        if problem := plot_destination_problem(args.plot):
            parser.error(f"{problem}; no requests were sent")
    try:
        baseline_request, sweep_request = build_requests(args.volatility)
    except ValidationError as error:
        parser.error(f"Invalid input; no requests were sent: {error}")

    print("Synthetic European call: spot/strike USD 100, expiry 1 year, rate 5%, yield 0%.")
    print(f"Annual volatility: {args.volatility:.2%}. Prices are USD/share; no multiplier.")
    print("Two quotes; --execute adds one standard-Greeks call and one nine-item price batch.")
    try:
        client = MorphIQ()
    except ValueError as error:  # Key or MORPHIQ_API_BASE_URL rejected by the SDK.
        parser.error(f"{error} No requests were sent.")
    try:
        with client:
            try:
                baseline_quote = client.rate_card.quote(baseline_request)
            except ValueError as error:  # The SDK checks the key before sending.
                parser.error(f"{error} No requests were sent.")
            print_receipt("Baseline quote", baseline_quote.metadata)
            sweep_quote = client.rate_card.quote(sweep_request)
            print_receipt("Sweep quote", sweep_quote.metadata)
            baseline_cu = baseline_quote.quote.total_cu
            sweep_cu = sweep_quote.quote.total_cu
            print("Conditional execution CU: baseline", baseline_cu, "+ sweep", sweep_cu)
            print("Total conditional execution CU:", baseline_cu + sweep_cu)
            if not args.execute:
                print("No calculation submitted. Review the quote, then choose --max-total-cu.")
                return
            if baseline_cu + sweep_cu > args.max_total_cu:
                raise SystemExit("Budget refused before any calculation. Review the new quote.")

            baseline = client.options.standard_greeks(baseline_request, max_cu=baseline_cu)
            print_receipt("Baseline", baseline.metadata)
            print("Price:", baseline.result.price, "USD/share")
            print("Model:", baseline.result.model.id, baseline.result.model.version)
            for name, unit in GREEK_UNITS.items():
                value = getattr(baseline.result.greeks, name)
                reason = baseline.result.greeks.unavailable.get(name)
                if value is not None:
                    print(f"{name} ({unit}): {value}")
                elif reason is not None:
                    print(f"{name} ({unit}): unavailable {reason.code}: {reason.detail}")
                else:
                    print(f"{name} ({unit}): not reported")

            sweep = client.options.batch_price(sweep_request, max_cu=sweep_cu)
            print_receipt("Sweep (count once for the whole batch)", sweep.metadata)
            prices = read_sweep(sweep)
            center = prices[SPOTS.index(baseline_request.market.spot)]
            if center is not None:
                print("Sweep minus baseline at spot 100:", center - baseline.result.price)
            else:
                print("Base spot was refused in the batch; no comparison available.")
            if args.plot:
                try:
                    plot_results(prices, args.volatility, args.plot)
                except OSError as error:
                    print("Chart not saved:", error)
                    print("The calculations above completed; their receipts remain valid.")
                    raise SystemExit(
                        "Rerunning repeats both requests and charges. No retry."
                    ) from None
                print("Chart:", args.plot)
            if any(price is None for price in prices):
                raise SystemExit("Partial sweep: inspect refused rows; no retry was attempted.")
    except APIError as error:
        print("API refusal:", error.status_code, error.code, error.detail, "field:", error.field)
        print("Request ID:", error.request_id)
        if isinstance(error, RateLimitError) and error.retry_after is not None:
            print("Retry-After:", error.retry_after)
        charge = error.metadata.charged_cu if error.metadata else None
        print("Committed CU:", charge if charge is not None else "not reported")
        print("Earlier printed receipts remain valid. No retry was attempted.")
        raise SystemExit(1) from None
    except MorphIQError as error:
        print(error)
        if isinstance(error, ResponseError) and error.metadata is not None:
            print_receipt("Invalid response", error.metadata)
        print("Execution or charges may be unknown; earlier receipts remain valid. No retry.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
