# Unary gRPC transport

The SDK maps all 20 operations in its API v1 snapshot to six unary gRPC
services. The default endpoint is `api.morphiqlabs.com:443` (TLS, ALPN `h2`).
Account inspection requires a deployment with the account reader enabled.
HTTP and gRPC share the same API key, request and response models, limits,
CU prices and error details. See the hosted [gRPC API guide](https://developers.morphiqlabs.com/docs/grpc).

## Install the optional extra

Core `morphiq-sdk` stays pure-Python (HTTPX + Pydantic). Install the `grpc`
extra to add `grpcio` and `protobuf`:

```sh
python -m pip install 'morphiq-sdk[grpc]'
```

## Switch any client call to gRPC

Pass `protocol="grpc"` to `MorphIQ` or `AsyncMorphIQ`. Every collection method,
typed request/response model, batch workflow and `max_cu` ceiling works
identically:

```python
from morphiq_sdk import Market, MorphIQ, Option, OptionsPriceRequest

request = OptionsPriceRequest(
    option=Option(type="call", exercise_style="european", strike=100.0, time_to_expiry_years=1.0),
    market=Market(spot=100.0, risk_free_rate=0.05, dividend_yield=0.0),
    volatility=0.20,
)

with MorphIQ(protocol="grpc") as client:
    response = client.options.price(request, max_cu=1)
    print(response.result.price, response.metadata.request_id)
```

For async code, use `AsyncMorphIQ(protocol="grpc")` (powered by `grpc.aio`):

```python
async with AsyncMorphIQ(protocol="grpc") as client:
    quote = await client.rate_card.quote(request)
    response = await client.options.price(request, max_cu=quote.quote.total_cu)
```

## Service coverage

| SDK collection | gRPC service (`morphiq.api.v1`) | Methods |
| --- | --- | --- |
| `client.options` | `OptionsService` | `Price`, `ImpliedVolatility`, `StandardGreeks`, `Greeks`, `ImpliedGreeks`, their 5 `Batch*` forms, `Revalue`, `SolveScenario` |
| `client.books` | `BooksService` | `Revalue`, `Explain`, `SolveScenario` |
| `client.series` | `SeriesService` | `IdentifyRegime` |
| `client.models` | `ModelsService` | `List` (public; sends no `authorization` metadata) |
| [`client.account`](API.md#account-status-and-cu-usage) | `AccountService` | `Get` (empty request, zero CU) |
| `client.rate_card` | `RateCardService` | `Get`, `Quote` (all 16 quotable operations) |

## Authentication, ceilings, errors and retries

- **Authentication:** `api_key` (or `MORPHIQ_API_KEY`) is sent in the
  `authorization` metadata entry as `Bearer <API key>`. `client.models.list()`
  sends no credential.
- **Cost ceilings:** `max_cu` is sent as `x-morphiq-max-cu` metadata and refuses
  calls whose quote exceeds it with `APIError` (`409 cost_limit_exceeded`) at
  zero charge.
- **Errors:** server refusals carry `morphiq.api.v1.ErrorResponse` in
  `grpc-status-details-bin`. The SDK decodes it into the exact same `APIError`
  (or `RateLimitError` on `429`) with `status_code`, `code`, `detail`, `field`,
  `solve_trial`, `request_id` and `metadata`.
- **No retries:** channels are created with `grpc.enable_retries=0`. Client
  deadlines (`DEADLINE_EXCEEDED` without an `ErrorResponse` detail) raise
  `RequestTimeout`; connection failures raise `TransportError`. Neither is
  retried automatically because a timeout may occur after a charge commits.

## Local development and custom channels

- `base_url="https://api.morphiqlabs.com"` (the default) connects over TLS to
  port `443`.
- `base_url="http://127.0.0.1:8080"` uses an insecure plaintext channel for a
  local development server (`MORPHIQ_API_GRPC_ENABLED=true`).
- Pass `grpc_channel=...` (with `protocol="grpc"`) to supply your own
  `grpc.Channel` or `grpc.aio.Channel` (custom TLS roots, keepalive tuning, or
  test channels). Caller-supplied channels are not closed by `client.close()` /
  `await client.aclose()`.

## Examples

- [Sync gRPC quickstart](../examples/grpc_quickstart.py): public `models.list()`,
  `options.price()`, and `books.revalue()`.
- [Async gRPC quote and batch](../examples/grpc_async.py): `rate_card.quote()`
  and optional `--execute` capped `options.batch_price()`.
