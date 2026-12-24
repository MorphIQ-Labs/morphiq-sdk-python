"""Call MorphIQ API v1 operations over unary gRPC.

Requires the optional gRPC extra:
    python -m pip install 'morphiq-sdk[grpc]'

Run:
    python examples/grpc_quickstart.py
"""

import os
import sys
from getpass import getpass

from morphiq_sdk import (
    APIError,
    Book,
    BookPosition,
    BookScenarioDefinition,
    BookShockParallelVol,
    BookShockSpotRelative,
    BooksRevalueRequest,
    Market,
    ModelSelection,
    MorphIQ,
    Option,
    OptionsPriceRequest,
    ResponseError,
    TransportError,
)


def main() -> None:
    api_key = os.environ.get("MORPHIQ_API_KEY") or getpass("MorphIQ API key: ")

    price_request = OptionsPriceRequest(
        option=Option(
            type="call",
            exercise_style="european",
            strike=100.0,
            time_to_expiry_years=1.0,
        ),
        market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
        volatility=0.20,
        model=ModelSelection(id="auto"),
    )

    book_request = BooksRevalueRequest(
        currency="USD",
        markets={"XYZ": Market(spot=100.0, risk_free_rate=0.04, dividend_yield=0.01)},
        books=[
            Book(
                id="desk-a",
                positions=[
                    BookPosition(
                        id="XYZ-P105",
                        underlying="XYZ",
                        quantity=-2.0,
                        multiplier=100.0,
                        option=Option(
                            type="put",
                            exercise_style="european",
                            strike=105.0,
                            time_to_expiry_years=0.75,
                        ),
                        volatility=0.30,
                        model=ModelSelection(id="black_scholes_merton"),
                    )
                ],
            )
        ],
        scenario=BookScenarioDefinition(
            name="spot_up_5_vol_up_2",
            shocks=[
                BookShockSpotRelative(kind="spot_relative", relative=0.05),
                BookShockParallelVol(kind="parallel_vol", shift=0.02),
            ],
        ),
    )

    try:
        with MorphIQ(api_key=api_key, protocol="grpc") as client:
            # ModelsService/List is public and needs no API key or CU charge.
            catalog = client.models.list()
            print("Compiled models:", ", ".join(model.id for model in catalog.models))

            # OptionsService/Price
            priced = client.options.price(price_request)
            print(f"Price: {priced.result.price}")
            print(f"Model: {priced.result.model.id} ({priced.result.model.version})")
            print(f"Request ID: {priced.metadata.request_id}")
            charged = priced.metadata.charged_cu
            print("Commercial CU charged:", charged if charged is not None else "not reported")

            # BooksService/Revalue
            revalued = client.books.revalue(book_request)
            print(
                f"Book base net value ({revalued.result.currency}): "
                f"{revalued.result.base_net_value}"
            )
            print(f"Book shocked net value: {revalued.result.shocked_net_value}")
            print(f"Book P&L: {revalued.result.pnl}")
            print(f"Request ID: {revalued.metadata.request_id}")
            charged = revalued.metadata.charged_cu
            print("Commercial CU charged:", charged if charged is not None else "not reported")
    except APIError as error:
        print(f"HTTP {error.status_code}: {error.code}: {error.detail}", file=sys.stderr)
        print(f"Request ID: {error.request_id}", file=sys.stderr)
        charged = error.metadata.charged_cu if error.metadata else None
        print(
            f"Commercial CU charged: {charged if charged is not None else 'not reported'}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except TransportError:
        # Includes gRPC DEADLINE_EXCEEDED without an ErrorResponse detail.
        raise SystemExit(
            "No complete response; execution and charges may be unknown. No retry."
        ) from None
    except ResponseError as error:
        raise SystemExit(
            f"Invalid response; request_id={error.request_id}. Charges may be unknown. No retry."
        ) from None


if __name__ == "__main__":
    main()
