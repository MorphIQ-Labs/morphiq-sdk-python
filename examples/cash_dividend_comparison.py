"""How do explicit cash-dividend assumptions change American put price and IV?

Synthetic inputs, same finite-difference algorithm with/without cash events.
Default: four free quotes. Execution requires an explicit whole-recipe CU budget.
"""

from __future__ import annotations

import argparse
import importlib
from pathlib import Path

from morphiq_sdk import (
    APIError,
    DividendEvent,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsImpliedVolatilityRequest,
    OptionsPriceRequest,
    ResponseError,
)

LABELS = ("No cash events", "Two cash events")


def build_requests() -> tuple[list[OptionsPriceRequest], list[OptionsImpliedVolatilityRequest]]:
    option = Option(type="put", exercise_style="american", strike=100.0, time_to_expiry_years=1.0)
    model = ModelSelection(id="black_scholes_merton_fd")
    markets = [
        Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
        Market(
            spot=100.0,
            risk_free_rate=0.05,
            dividend_yield=0.0,
            dividends=[
                DividendEvent(ex_time_years=0.25, cash_amount=1.0),
                DividendEvent(ex_time_years=0.75, cash_amount=1.0),
            ],
        ),
    ]
    # Rates/volatility are decimals, event times are years, cash is USD per share.
    # Do not subtract dividend PV from spot or substitute continuous yield locally.
    prices = [
        OptionsPriceRequest(option=option, market=market, model=model, volatility=0.20)
        for market in markets
    ]
    ivs = [
        OptionsImpliedVolatilityRequest(option=option, market=market, model=model, market_price=8.0)
        for market in markets
    ]
    return prices, ivs


def plot_results(prices: list[float], ivs: list[float], destination: Path) -> None:
    import matplotlib.pyplot as plt

    figure, axes = plt.subplots(1, 2, figsize=(10, 4))
    axes[0].bar(LABELS, prices)
    axes[0].set(title="Price at assumed 20% volatility", ylabel="USD per share")
    axes[1].bar(LABELS, ivs)
    axes[1].set(
        title="IV from the same invented USD 8 premium", ylabel="Annual volatility (decimal)"
    )
    figure.suptitle(
        "Synthetic American put · same finite-difference algorithm, different cash events"
    )
    figure.tight_layout()
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--max-total-cu", type=int, help="Required acceptance budget for four executions"
    )
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    if args.execute and (args.max_total_cu is None or args.max_total_cu < 0):
        parser.error("--execute requires a nonnegative --max-total-cu; no requests were sent")
    if args.plot:
        if not args.execute:
            parser.error("--plot requires --execute; no requests were sent")
        try:
            importlib.import_module("matplotlib.pyplot")
        except ImportError:
            parser.error("Install morphiq-sdk[plots] before requesting a chart")
    price_requests, iv_requests = build_requests()
    print("Synthetic American put: spot/strike 100 USD, one year, rate 5%, continuous yield 0%.")
    print("Cash case: USD 1/share at 0.25 and 0.75 years; compare to no cash events.")
    print("Four quotes; --execute adds four sequential single calls. Cash models have no batches.")
    print("Prices use 20% volatility; IV uses the same invented USD 8 premium in both cases.")
    try:
        with MorphIQ() as client:
            quotes = [client.rate_card.quote(request) for request in price_requests] + [
                client.rate_card.quote(inverse) for inverse in iv_requests
            ]
            total = sum(quote.quote.total_cu for quote in quotes)
            for name, quote in zip(
                ("Price/no cash", "Price/cash", "IV/no cash", "IV/cash"), quotes, strict=True
            ):
                print(
                    name,
                    "conditional CU:",
                    quote.quote.total_cu,
                    "quote receipt:",
                    quote.metadata.request_id,
                    quote.metadata.charged_cu,
                )
            print("Total conditional execution CU:", total)
            if not args.execute:
                print("No calculation submitted. Review quotes, then choose --max-total-cu.")
                return
            if total > args.max_total_cu:
                print("Budget refused before any execution; choose a budget only after review.")
                raise SystemExit(1)
            prices, ivs = [], []
            # No implicit batching, solving, retries, or rerunning earlier successful calls.
            for label, request, quote in zip(LABELS, price_requests, quotes[:2], strict=True):
                price = client.options.price(request, max_cu=quote.quote.total_cu)
                print(
                    label,
                    "price:",
                    price.result.price,
                    "USD/share",
                    "model:",
                    price.result.model.id,
                    price.result.model.version,
                )
                print("Price receipt:", price.metadata.request_id, price.metadata.charged_cu)
                prices.append(price.result.price)
            for label, inverse, quote in zip(LABELS, iv_requests, quotes[2:], strict=True):
                solved = client.options.implied_volatility(inverse, max_cu=quote.quote.total_cu)
                result = solved.result
                print(
                    label,
                    "IV:",
                    result.implied_volatility,
                    "iterations:",
                    result.iterations,
                    "residual:",
                    result.residual,
                    result.residual_basis,
                    "fallback:",
                    result.used_fallback,
                )
                print("IV receipt:", solved.metadata.request_id, solved.metadata.charged_cu)
                ivs.append(result.implied_volatility)
        print("This compares dividend assumptions, not trading recommendations or market IV.")
        if args.plot:
            plot_results(prices, ivs, args.plot)
            print("Chart:", args.plot)
    except APIError as error:
        print("API refusal:", error.status_code, error.code, error.detail, error.request_id)
        print("Committed CU for this call:", error.metadata.charged_cu if error.metadata else None)
        print("Earlier printed receipts remain valid; nothing is replayed.")
        raise SystemExit(1) from None
    except MorphIQError as error:
        print(error)
        if isinstance(error, ResponseError) and error.metadata is not None:
            print("Request ID:", error.metadata.request_id)
            print("Committed CU:", error.metadata.charged_cu)
        print("This call's outcome may be unknown; retain earlier receipts. No retry attempted.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
