"""Quote and optionally execute a batch over async unary gRPC.

Requires the optional gRPC extra:
    python -m pip install 'morphiq-sdk[grpc]'

Run (free quote only):
    python examples/grpc_async.py

Run (quote, then execute capped at the quoted CU):
    python examples/grpc_async.py --execute
"""

import argparse
import asyncio
import os
import sys
from getpass import getpass

from morphiq_sdk import (
    APIError,
    AsyncMorphIQ,
    BatchSuccess,
    Market,
    ModelSelection,
    Option,
    OptionsBatchPriceRequest,
    OptionsPriceRequest,
    ResponseError,
    TransportError,
)


async def run(*, execute: bool, max_cu: int | None) -> None:
    api_key = os.environ.get("MORPHIQ_API_KEY") or getpass("MorphIQ API key: ")

    batch = OptionsBatchPriceRequest(
        items=[
            OptionsPriceRequest(
                option=Option(
                    type="call",
                    exercise_style="european",
                    strike=100.0,
                    time_to_expiry_years=1.0,
                ),
                market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
                volatility=0.20,
                model=ModelSelection(id="auto"),
            ),
            OptionsPriceRequest(
                option=Option(
                    type="put",
                    exercise_style="american",
                    strike=105.0,
                    time_to_expiry_years=0.5,
                ),
                market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.01),
                volatility=0.20,
                model=ModelSelection(id="auto"),
            ),
        ]
    )

    try:
        async with AsyncMorphIQ(api_key=api_key, protocol="grpc") as client:
            # RateCardService/Quote: free, non-billable utility call.
            quoted = await client.rate_card.quote(batch)
            print("Quoted CU:", quoted.quote.total_cu)
            print("Quote Request ID:", quoted.metadata.request_id)

            if not execute:
                print("Pass --execute to run OptionsService/BatchPrice with this CU ceiling.")
                return

            ceiling = quoted.quote.total_cu if max_cu is None else max_cu
            # OptionsService/BatchPrice with explicit x-morphiq-max-cu metadata ceiling.
            response = await client.options.batch_price(batch, max_cu=ceiling)
            print("Batch Request ID:", response.metadata.request_id)
            for item in response.results:
                if isinstance(item, BatchSuccess):
                    print(
                        f"  [{item.index}] price={item.result.price} "
                        f"model={item.result.model.version}"
                    )
                else:
                    print(f"  [{item.index}] status={item.status}")
            charged = response.metadata.charged_cu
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
        raise SystemExit(
            "No complete response; execution and charges may be unknown. No retry."
        ) from None
    except ResponseError as error:
        raise SystemExit(
            f"Invalid response; request_id={error.request_id}. Charges may be unknown. No retry."
        ) from None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute", action="store_true", help="Execute the quoted batch with a CU ceiling"
    )
    parser.add_argument(
        "--max-cu", type=int, help="Explicit CU ceiling (defaults to the returned quote)"
    )
    args = parser.parse_args()
    if args.max_cu is not None and not 0 <= args.max_cu <= 2**64 - 1:
        parser.error("--max-cu must be an unsigned 64-bit integer")
    if args.max_cu is not None and not args.execute:
        parser.error("--max-cu requires --execute")
    asyncio.run(run(execute=args.execute, max_cu=args.max_cu))


if __name__ == "__main__":
    main()
