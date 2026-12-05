"""Compare a synthetic option chain's IV smile and sensitivities across strikes.

All quotes are invented, not market data. Default: one free quote, no execution.
--operation selects one of four explicit batch APIs; --execute adds one request.
"""

from __future__ import annotations

import argparse
import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from morphiq_sdk import (
    APIError,
    BatchFailure,
    BatchSuccess,
    GreeksResult,
    ImpliedGreeksResult,
    ImpliedVolatilityResult,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsBatchGreeksRequest,
    OptionsBatchGreeksResponse,
    OptionsBatchImpliedGreeksRequest,
    OptionsBatchImpliedGreeksResponse,
    OptionsBatchImpliedVolatilityRequest,
    OptionsBatchImpliedVolatilityResponse,
    OptionsBatchStandardGreeksRequest,
    OptionsBatchStandardGreeksResponse,
    OptionsGreeksRequest,
    OptionsImpliedGreeksRequest,
    OptionsImpliedVolatilityRequest,
    OptionsStandardGreeksRequest,
    ResponseError,
    StandardGreeksResult,
)

# Synthetic premiums per share for calls on the same underlying and expiry.
CHAIN = ((90.0, 16.70), (95.0, 13.20), (100.0, 10.450583572185577), (105.0, 8.10), (110.0, 6.20))
Operation = Literal["implied-greeks", "implied-volatility", "greeks", "standard-greeks"]
Request = (
    OptionsBatchImpliedGreeksRequest
    | OptionsBatchImpliedVolatilityRequest
    | OptionsBatchGreeksRequest
    | OptionsBatchStandardGreeksRequest
)
Response = (
    OptionsBatchImpliedGreeksResponse
    | OptionsBatchImpliedVolatilityResponse
    | OptionsBatchGreeksResponse
    | OptionsBatchStandardGreeksResponse
)


def build_request(operation: Operation) -> Request:
    market = Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0)
    model = ModelSelection(id="black_scholes_merton")
    options = [
        Option(type="call", exercise_style="european", strike=strike, time_to_expiry_years=1.0)
        for strike, _ in CHAIN
    ]
    if operation == "implied-greeks":
        return OptionsBatchImpliedGreeksRequest(
            items=[
                OptionsImpliedGreeksRequest(
                    option=option, market=market, model=model, market_price=premium
                )
                for option, (_, premium) in zip(options, CHAIN, strict=True)
            ]
        )
    if operation == "implied-volatility":
        return OptionsBatchImpliedVolatilityRequest(
            items=[
                OptionsImpliedVolatilityRequest(
                    option=option, market=market, model=model, market_price=premium
                )
                for option, (_, premium) in zip(options, CHAIN, strict=True)
            ]
        )
    if operation == "greeks":
        return OptionsBatchGreeksRequest(
            items=[
                OptionsGreeksRequest(option=option, market=market, model=model, volatility=0.20)
                for option in options
            ]
        )
    if operation == "standard-greeks":
        return OptionsBatchStandardGreeksRequest(
            items=[
                OptionsStandardGreeksRequest(
                    option=option, market=market, model=model, volatility=0.20
                )
                for option in options
            ]
        )
    raise ValueError("Unknown chain operation")


@dataclass(frozen=True)
class ChainRow:
    strike: float
    iv: float | None = None
    delta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    problem: str | None = None


def read_results(response: Response) -> list[ChainRow]:
    rows = []
    for item in response.results:
        strike, _ = CHAIN[item.index]
        if not isinstance(item, BatchSuccess):
            code = item.error.code if isinstance(item, BatchFailure) else item.status
            rows.append(ChainRow(strike=strike, problem=code))
            print(f"Strike {strike:g}: no result ({code})")
            continue
        result = item.result
        iv = None
        if isinstance(result, ImpliedVolatilityResult):
            iv = result.implied_volatility
            print(
                "IV diagnostics:",
                strike,
                result.iterations,
                result.residual,
                result.residual_basis,
                result.used_fallback,
            )
        if isinstance(result, ImpliedGreeksResult) and result.implied_volatility is not None:
            solved = result.implied_volatility
            iv = solved.implied_volatility
            print(
                "IV diagnostics:",
                strike,
                solved.iterations,
                solved.residual,
                solved.residual_basis,
                solved.used_fallback,
            )
        if isinstance(result, (GreeksResult, StandardGreeksResult)):
            greek = result.greeks
            rows.append(ChainRow(strike, iv, greek.delta, greek.gamma, greek.vega))
            print("All reported Greeks:", strike, greek.model_dump(exclude_unset=True))
        else:
            rows.append(ChainRow(strike=strike, iv=iv))
        print("Resolved model:", result.model.id, result.model.version)
    print("strike    IV (decimal)    delta          gamma          vega / unit volatility")
    for row in rows:
        print(row.strike, row.iv, row.delta, row.gamma, row.vega, row.problem or "")
    print("None means unavailable/not requested, never zero. Failed items are retained.")
    return rows


def plot_results(rows: list[ChainRow], destination: Path) -> None:
    import matplotlib.pyplot as plt

    panels = [
        ("IV smile", "Annual volatility (decimal)", [row.iv for row in rows]),
        ("Delta", "Unscaled delta", [row.delta for row in rows]),
        ("Gamma", "Unscaled gamma", [row.gamma for row in rows]),
        ("Vega", "Vega / unit volatility", [row.vega for row in rows]),
    ]
    panels = [panel for panel in panels if any(value is not None for value in panel[2])]
    if not panels:
        raise ValueError("No reported quantities to chart; inspect per-item refusals")
    figure, axes = plt.subplots(len(panels), 1, figsize=(9, 2.5 * len(panels)), squeeze=False)
    for axis, (title, unit, values) in zip(axes[:, 0], panels, strict=True):
        axis.plot(
            [row.strike for row in rows],
            [float("nan") if value is None else value for value in values],
            marker="o",
        )
        axis.set(title=title, xlabel="Strike (USD)", ylabel=unit)
    figure.suptitle(
        "Synthetic one-year call chain · connections aid reading, not interpolation advice"
    )
    figure.tight_layout()
    figure.savefig(destination)
    plt.close(figure)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--operation",
        choices=["implied-greeks", "implied-volatility", "greeks", "standard-greeks"],
        default="implied-greeks",
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--max-cu", type=int)
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    if args.plot:
        if not args.execute:
            parser.error("--plot requires --execute; no requests were sent")
        try:
            importlib.import_module("matplotlib.pyplot")
        except ImportError:
            parser.error("Install morphiq-sdk[plots] before requesting a chart")
    request = build_request(args.operation)
    print("Five invented call premiums, spot 100 USD, one year, rate 5%, no dividends.")
    print("Implied operations solve each premium's IV; forward Greeks use assumed volatility 20%.")
    print("One quote; --execute adds one five-item batch, not five HTTP requests. No retries.")
    try:
        with MorphIQ() as client:
            quote = client.rate_card.quote(request)
            print("Conditional execution quote CU:", quote.quote.total_cu)
            print("Quote receipt:", quote.metadata.request_id, quote.metadata.charged_cu)
            if not args.execute:
                print("No batch submitted. Use --execute for one capped calculation.")
                return
            ceiling = args.max_cu if args.max_cu is not None else quote.quote.total_cu
            # The four API calls stay explicit; no local solving or model substitution.
            response: Response
            if isinstance(request, OptionsBatchImpliedGreeksRequest):
                response = client.options.batch_implied_greeks(request, max_cu=ceiling)
            elif isinstance(request, OptionsBatchImpliedVolatilityRequest):
                response = client.options.batch_implied_volatility(request, max_cu=ceiling)
            elif isinstance(request, OptionsBatchGreeksRequest):
                response = client.options.batch_greeks(request, max_cu=ceiling)
            else:
                response = client.options.batch_standard_greeks(request, max_cu=ceiling)
        print(
            "Batch receipt (count once):",
            response.metadata.request_id,
            response.metadata.charged_cu,
        )
        rows = read_results(response)
        if args.plot:
            plot_results(rows, args.plot)
            print("Chart:", args.plot)
    except APIError as error:
        print("API refusal:", error.status_code, error.code, error.detail, error.request_id)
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
