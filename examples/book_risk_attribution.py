"""Which positions and expiry/strike buckets drive a book's scenario P&L?

Synthetic call spread and put spread under a spot/vol/rate/time shock.
Default: one free quote. Run with --execute, optionally --plot book-risk.png.
"""

from __future__ import annotations

import argparse
import importlib
from pathlib import Path

from morphiq_sdk import (
    APIError,
    Book,
    BookPosition,
    BookScenarioDefinition,
    BooksExplainRequest,
    BooksExplainResponse,
    BookShockParallelVol,
    BookShockRate,
    BookShockRollDown,
    BookShockSpotRelative,
    BookStrategy,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    ResponseError,
)


def build_request() -> BooksExplainRequest:
    """All values are USD, quantity is signed contracts, multiplier is 100."""
    model = ModelSelection(id="black_scholes_merton")
    return BooksExplainRequest(
        currency="USD",
        markets={"SYNTH": Market(spot=100.0, risk_free_rate=0.04, dividend_yield=0.01)},
        books=[
            Book(
                id="hedged-call-spread",
                positions=[
                    BookPosition(
                        id="long-call",
                        underlying="SYNTH",
                        quantity=2.0,
                        multiplier=100.0,
                        volatility=0.20,
                        model=model,
                        option=Option(
                            type="call",
                            exercise_style="european",
                            strike=100.0,
                            time_to_expiry_years=0.5,
                        ),
                    ),
                    BookPosition(
                        id="short-call",
                        underlying="SYNTH",
                        quantity=-2.0,
                        multiplier=100.0,
                        volatility=0.20,
                        model=model,
                        option=Option(
                            type="call",
                            exercise_style="european",
                            strike=110.0,
                            time_to_expiry_years=0.5,
                        ),
                    ),
                    BookPosition(
                        id="long-put",
                        underlying="SYNTH",
                        quantity=1.0,
                        multiplier=100.0,
                        volatility=0.23,
                        model=model,
                        option=Option(
                            type="put",
                            exercise_style="european",
                            strike=90.0,
                            time_to_expiry_years=1.0,
                        ),
                    ),
                    BookPosition(
                        id="short-put",
                        underlying="SYNTH",
                        quantity=-1.0,
                        multiplier=100.0,
                        volatility=0.25,
                        model=model,
                        option=Option(
                            type="put",
                            exercise_style="european",
                            strike=80.0,
                            time_to_expiry_years=1.0,
                        ),
                    ),
                ],
                strategies=[
                    BookStrategy(id="call-spread", position_ids=["long-call", "short-call"]),
                    BookStrategy(id="put-spread", position_ids=["long-put", "short-put"]),
                ],
            )
        ],
        scenario=BookScenarioDefinition(
            name="risk-off",
            shocks=[
                BookShockSpotRelative(kind="spot_relative", relative=-0.10),
                BookShockParallelVol(kind="parallel_vol", shift=0.05),
                BookShockRate(kind="rate", shift=0.01),
                BookShockRollDown(kind="roll_down", years=1 / 12),
            ],
        ),
    )


def print_results(response: BooksExplainResponse) -> None:
    result = response.result
    print("Synthetic risk-off shock: spot −10%, vol +5 percentage points, rate +1 point, 1 month.")
    print(f"Base model value: {result.base_net_value:.2f} {result.currency}")
    print(f"Shocked model value: {result.shocked_net_value:.2f} {result.currency}")
    print(f"Model P&L: {result.pnl:+.2f} {result.currency}; basis: {result.pnl_basis}")
    print("P&L excludes entry costs, fees, financing and FX conversion.")
    print("position       signed contracts    base value    shocked value       P&L")
    for book in result.books:
        for position in book.positions:
            print(
                f"{position.id:14} {position.quantity:16g} {position.base_net_value:13.2f} "
                f"{position.shocked_net_value:16.2f} {position.pnl:+10.2f}"
            )
    if result.attribution is None:
        raise ValueError("books.explain omitted attribution; no attribution will be invented")
    print("Expiry buckets (years):")
    for expiry in result.attribution.expiry_buckets:
        print(expiry.time_to_expiry_years, expiry.pnl)
    print("Strike buckets (USD):")
    for strike in result.attribution.strike_buckets:
        print(strike.strike, strike.pnl)
    print("Each bucket set separately partitions P&L. Do not add the two sets together.")
    print("Strategies can overlap; their totals are not generally additive.")


def plot_results(response: BooksExplainResponse, destination: Path) -> None:
    import matplotlib.pyplot as plt

    result = response.result
    if result.attribution is None:
        raise ValueError("Cannot chart missing attribution")
    positions = [position for book in result.books for position in book.positions]
    panels = [
        ("Position contribution", [p.id for p in positions], [p.pnl for p in positions]),
        (
            "Expiry partition",
            [f"{p.time_to_expiry_years:g}y" for p in result.attribution.expiry_buckets],
            [p.pnl for p in result.attribution.expiry_buckets],
        ),
        (
            "Strike partition",
            [f"{p.strike:g}" for p in result.attribution.strike_buckets],
            [p.pnl for p in result.attribution.strike_buckets],
        ),
    ]
    figure, axes = plt.subplots(1, 3, figsize=(13, 4))
    for axis, (title, names, values) in zip(axes, panels, strict=True):
        axis.bar(names, values)
        axis.axhline(0, color="black", linewidth=0.8)
        axis.set(title=title, ylabel=f"Model P&L ({result.currency})")
        axis.tick_params(axis="x", labelrotation=35)
    figure.suptitle(f"Synthetic risk-off scenario · total P&L {result.pnl:+.2f} {result.currency}")
    figure.tight_layout()
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Add one capped book explanation")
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
    print("Four synthetic positions; the API prices each base and shocked value.")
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
            response = client.books.explain(request, max_cu=ceiling)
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
