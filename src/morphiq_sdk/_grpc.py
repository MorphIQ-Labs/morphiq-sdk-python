"""Optional unary gRPC transport over the reviewed ``morphiq.api.v1`` descriptors.

The core SDK stays pure-Python (HTTPX + Pydantic). Installing ``morphiq-sdk[grpc]``
adds ``grpcio`` and ``protobuf`` and enables ``MorphIQ(protocol="grpc")`` and
``AsyncMorphIQ(protocol="grpc")`` across all 20 public API v1 operations using the
same typed request/response models, ``max_cu`` ceilings, error classes, and
no-retry semantics as HTTP.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Any

import httpx
from pydantic import ValidationError

from .errors import APIError, RateLimitError, RequestTimeout, ResponseError, TransportError
from .models import ErrorResponse, ResponseMetadata

_PACKAGE = "morphiq.api.v1"
_ERROR_RESPONSE_TYPE_URL = "type.googleapis.com/morphiq.api.v1.ErrorResponse"
_TAGGED_ONEOFS = frozenset({"kind", "status", "operation"})
_OMIT_WHEN_EMPTY_REPEATED = frozenset(
    {
        ("morphiq.api.v1.ResponseMetadata", "engines"),
        ("morphiq.api.v1.Market", "dividends"),
    }
)
_OMIT_WHEN_EMPTY_MAP = frozenset(
    {
        ("morphiq.api.v1.StandardGreeks", "unavailable"),
        ("morphiq.api.v1.Greeks", "unavailable"),
    }
)
_CHANNEL_OPTIONS: tuple[tuple[str, Any], ...] = (
    # Never silently retry a billable call: a timeout may follow charge commitment.
    ("grpc.enable_retries", 0),
    # Match httpx trust_env=False so ambient proxy env vars cannot intercept API keys.
    ("grpc.enable_http_proxy", 0),
    ("grpc.primary_user_agent", "morphiq-sdk-python"),
)


@dataclass(frozen=True)
class GrpcRoute:
    """Mapping from an HTTP path to its unary gRPC method and message names."""

    full_method: str
    request_message: str
    response_message: str


GRPC_ROUTES: dict[str, GrpcRoute] = {
    "v1/options:price": GrpcRoute(
        "/morphiq.api.v1.OptionsService/Price", "PriceRequest", "PriceResponse"
    ),
    "v1/options:batch-price": GrpcRoute(
        "/morphiq.api.v1.OptionsService/BatchPrice", "BatchPriceRequest", "BatchPriceResponse"
    ),
    "v1/options:implied-volatility": GrpcRoute(
        "/morphiq.api.v1.OptionsService/ImpliedVolatility",
        "ImpliedVolatilityRequest",
        "ImpliedVolatilityResponse",
    ),
    "v1/options:batch-implied-volatility": GrpcRoute(
        "/morphiq.api.v1.OptionsService/BatchImpliedVolatility",
        "BatchImpliedVolatilityRequest",
        "BatchImpliedVolatilityResponse",
    ),
    "v1/options:standard-greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/StandardGreeks",
        "StandardGreeksRequest",
        "StandardGreeksResponse",
    ),
    "v1/options:batch-standard-greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/BatchStandardGreeks",
        "BatchStandardGreeksRequest",
        "BatchStandardGreeksResponse",
    ),
    "v1/options:greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/Greeks", "GreeksRequest", "GreeksResponse"
    ),
    "v1/options:batch-greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/BatchGreeks", "BatchGreeksRequest", "BatchGreeksResponse"
    ),
    "v1/options:implied-greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/ImpliedGreeks",
        "ImpliedGreeksRequest",
        "ImpliedGreeksResponse",
    ),
    "v1/options:batch-implied-greeks": GrpcRoute(
        "/morphiq.api.v1.OptionsService/BatchImpliedGreeks",
        "BatchImpliedGreeksRequest",
        "BatchImpliedGreeksResponse",
    ),
    "v1/options:revalue": GrpcRoute(
        "/morphiq.api.v1.OptionsService/Revalue", "RevalueRequest", "RevalueResponse"
    ),
    "v1/options:solve-scenario": GrpcRoute(
        "/morphiq.api.v1.OptionsService/SolveScenario",
        "SolveScenarioRequest",
        "SolveScenarioResponse",
    ),
    "v1/books:revalue": GrpcRoute(
        "/morphiq.api.v1.BooksService/Revalue",
        "BooksServiceRevalueRequest",
        "BooksServiceRevalueResponse",
    ),
    "v1/books:explain": GrpcRoute(
        "/morphiq.api.v1.BooksService/Explain",
        "BooksServiceExplainRequest",
        "BooksServiceExplainResponse",
    ),
    "v1/books:solve-scenario": GrpcRoute(
        "/morphiq.api.v1.BooksService/SolveScenario",
        "BooksServiceSolveScenarioRequest",
        "BooksServiceSolveScenarioResponse",
    ),
    "v1/series:identify-regime": GrpcRoute(
        "/morphiq.api.v1.SeriesService/IdentifyRegime",
        "SeriesServiceIdentifyRegimeRequest",
        "SeriesServiceIdentifyRegimeResponse",
    ),
    "v1/account": GrpcRoute(
        "/morphiq.api.v1.AccountService/Get",
        "AccountServiceGetRequest",
        "AccountServiceGetResponse",
    ),
    "v1/models": GrpcRoute(
        "/morphiq.api.v1.ModelsService/List",
        "ModelsServiceListRequest",
        "ModelsServiceListResponse",
    ),
    "v1/rate-card": GrpcRoute(
        "/morphiq.api.v1.RateCardService/Get",
        "RateCardServiceGetRequest",
        "RateCardServiceGetResponse",
    ),
    "v1/rate-card:quote": GrpcRoute(
        "/morphiq.api.v1.RateCardService/Quote",
        "RateCardServiceQuoteRequest",
        "RateCardServiceQuoteResponse",
    ),
}


def _import_grpc() -> tuple[Any, Any, Any, Any, Any]:
    """Import optional gRPC and Protobuf dependencies with an actionable message."""
    try:
        import grpc
        from google.protobuf import any_pb2, descriptor_pb2, descriptor_pool, message_factory
    except ImportError as error:
        raise ImportError(
            "gRPC support requires the optional grpc extra: pip install 'morphiq-sdk[grpc]'"
        ) from error
    return grpc, any_pb2, descriptor_pb2, descriptor_pool, message_factory


def _import_grpc_aio() -> Any:
    """Import ``grpc.aio`` with the same optional-extra guidance."""
    _import_grpc()
    import grpc.aio as grpc_aio

    return grpc_aio


def parse_grpc_target(base_url: str) -> tuple[str, bool]:
    """Convert an HTTP(S) base URL into ``(host:port, use_tls)`` for gRPC."""
    url = httpx.URL(base_url)
    if url.path not in ("", "/"):
        raise ValueError("gRPC base_url must not include a URL path.")
    host = url.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    use_tls = url.scheme == "https"
    port = url.port if url.port is not None else (443 if use_tls else 80)
    return f"{host}:{port}", use_tls


def timeout_seconds(timeout: float | httpx.Timeout) -> float | None:
    """Derive a scalar gRPC call deadline in seconds from a client timeout."""
    if isinstance(timeout, httpx.Timeout):
        for value in (timeout.read, timeout.connect, timeout.write, timeout.pool):
            if value is not None:
                return float(value)
        return None
    return float(timeout)


def _enum_prefix(name: str) -> str:
    """Convert ``PricingModel`` to ``PRICING_MODEL_`` (buf STANDARD naming)."""
    out: list[str] = []
    prev_lower = False
    for char in name:
        if char.isupper() and prev_lower:
            out.append("_")
        prev_lower = char.islower() or char.isdigit()
        out.append(char.upper())
    out.append("_")
    return "".join(out)


def _is_tagged_oneof(oneof: Any) -> bool:
    return not _is_synthetic_oneof(oneof) and oneof.name in _TAGGED_ONEOFS


def _is_synthetic_oneof(oneof: Any) -> bool:
    """Detect proto3 ``optional`` synthetic oneofs across protobuf 4–7."""
    fields = oneof.fields
    return len(fields) == 1 and bool(getattr(fields[0], "proto3_optional", False))


def _is_map_field(field: Any) -> bool:
    return bool(
        field.is_repeated
        and field.type == field.TYPE_MESSAGE
        and field.message_type.GetOptions().map_entry
    )


@lru_cache(maxsize=1)
def _descriptor_pool() -> Any:
    _, _, descriptor_pb2, descriptor_pool, _ = _import_grpc()
    raw = files("morphiq_sdk").joinpath("_grpc_descriptor.bin").read_bytes()
    fds = descriptor_pb2.FileDescriptorSet()
    fds.ParseFromString(raw)
    pool = descriptor_pool.DescriptorPool()
    for file_proto in fds.file:
        pool.Add(file_proto)
    return pool


@lru_cache(maxsize=256)
def _message_class(name: str) -> Any:
    _, _, _, _, message_factory = _import_grpc()
    descriptor = _descriptor_pool().FindMessageTypeByName(f"{_PACKAGE}.{name}")
    return message_factory.GetMessageClass(descriptor)


def _encode_scalar(field: Any, value: Any) -> Any:
    if field.type == field.TYPE_ENUM:
        enum_desc = field.enum_type
        enum_name = f"{_enum_prefix(enum_desc.name)}{str(value).upper()}"
        enum_val = enum_desc.values_by_name.get(enum_name)
        if enum_val is None:
            raise ValueError(f"Unknown enum value {value!r} for {enum_desc.full_name}")
        return int(enum_val.number)
    if field.type in (field.TYPE_DOUBLE, field.TYPE_FLOAT):
        return float(value)
    if field.type == field.TYPE_BOOL:
        return bool(value)
    if field.type == field.TYPE_STRING:
        return str(value)
    return int(value)


def _populate_message(msg: Any, data: dict[str, Any]) -> None:
    descriptor = msg.DESCRIPTOR
    tagged_oneofs = [o for o in descriptor.oneofs if _is_tagged_oneof(o)]
    tagged_names = {o.name for o in tagged_oneofs}
    plain_fields = {
        field.name: field
        for field in descriptor.fields
        if not (field.containing_oneof is not None and _is_tagged_oneof(field.containing_oneof))
    }

    for oneof in tagged_oneofs:
        if oneof.name == "operation":
            op = data.get("operation")
            if op is None:
                continue
            branch_name = str(op).replace(".", "_", 1)
            branch_field = descriptor.fields_by_name.get(branch_name)
            if branch_field is None:
                raise ValueError(f"No gRPC quote branch for operation {op!r}")
            sub = getattr(msg, branch_name)
            req = data.get("request")
            if isinstance(req, dict):
                _populate_message(sub, req)
                if not req:
                    sub.SetInParent()
            continue

        tag = data.get(oneof.name)
        if tag is None:
            continue
        branch_name = str(tag)
        branch_field = descriptor.fields_by_name.get(branch_name)
        if branch_field is None:
            raise ValueError(f"No gRPC branch {branch_name!r} in {descriptor.full_name}")
        rest = {
            key: val
            for key, val in data.items()
            if key not in plain_fields and key not in tagged_names
        }
        sub = getattr(msg, branch_name)
        _populate_message(sub, rest)
        if not rest:
            sub.SetInParent()

    for name, value in data.items():
        field = plain_fields.get(name)
        if field is None or value is None:
            continue
        if _is_map_field(field):
            target_map = getattr(msg, name)
            val_field = field.message_type.fields_by_name["value"]
            for map_key, map_val in value.items():
                if val_field.type == val_field.TYPE_MESSAGE:
                    entry = target_map[map_key]
                    _populate_message(entry, map_val)
                    if not map_val:
                        entry.SetInParent()
                else:
                    target_map[map_key] = _encode_scalar(val_field, map_val)
        elif field.is_repeated:
            target_list = getattr(msg, name)
            if field.type == field.TYPE_MESSAGE:
                for item in value:
                    elem = target_list.add()
                    _populate_message(elem, item)
            else:
                for item in value:
                    target_list.append(_encode_scalar(field, item))
        elif field.type == field.TYPE_MESSAGE:
            sub = getattr(msg, name)
            _populate_message(sub, value)
            if not value:
                sub.SetInParent()
        else:
            setattr(msg, name, _encode_scalar(field, value))


def encode_request(message_name: str, data: dict[str, Any] | None) -> bytes:
    """Serialize a JSON-shaped request dict into a Protobuf wire message."""
    msg = _message_class(message_name)()
    if data:
        _populate_message(msg, data)
    return bytes(msg.SerializeToString())


def _decode_enum(field: Any, number: int) -> str | None:
    if number == 0:
        return None
    enum_desc = field.enum_type
    enum_val = enum_desc.values_by_number.get(number)
    if enum_val is None:
        return str(number)
    prefix = _enum_prefix(enum_desc.name)
    name = str(enum_val.name)
    return (name[len(prefix) :] if name.startswith(prefix) else name).lower()


def _decode_message_obj(msg: Any) -> dict[str, Any]:
    descriptor = msg.DESCRIPTOR
    out: dict[str, Any] = {}

    real_oneofs = [o for o in descriptor.oneofs if not _is_synthetic_oneof(o)]
    tagged_oneof_fields: set[str] = set()

    for oneof in real_oneofs:
        if oneof.name == "outcome":
            for field in oneof.fields:
                tagged_oneof_fields.add(field.name)
            branch = msg.WhichOneof("outcome")
            if branch == "result":
                out["status"] = "success"
                out["result"] = _decode_message_obj(msg.result)
            elif branch == "error":
                out["status"] = "error"
                out["error"] = _decode_message_obj(msg.error)
            continue

        if oneof.name in _TAGGED_ONEOFS:
            for field in oneof.fields:
                tagged_oneof_fields.add(field.name)
            branch = msg.WhichOneof(oneof.name)
            if branch is None:
                continue
            sub_dict = _decode_message_obj(getattr(msg, branch))
            if oneof.name == "operation":
                out["operation"] = branch.replace("_", ".", 1)
                out["request"] = sub_dict
            else:
                out[oneof.name] = branch
                out.update(sub_dict)

    for field in descriptor.fields:
        if field.name in tagged_oneof_fields:
            continue
        if _is_map_field(field):
            raw_map = getattr(msg, field.name)
            if not raw_map and (descriptor.full_name, field.name) in _OMIT_WHEN_EMPTY_MAP:
                continue
            val_field = field.message_type.fields_by_name["value"]
            decoded_map: dict[str, Any] = {}
            for map_key, map_val in raw_map.items():
                if val_field.type == val_field.TYPE_MESSAGE:
                    decoded_map[map_key] = _decode_message_obj(map_val)
                elif val_field.type == val_field.TYPE_ENUM:
                    enum_text = _decode_enum(val_field, int(map_val))
                    if enum_text is not None:
                        decoded_map[map_key] = enum_text
                else:
                    decoded_map[map_key] = map_val
            out[field.name] = decoded_map
        elif field.is_repeated:
            raw_list = getattr(msg, field.name)
            if not raw_list:
                if (descriptor.full_name, field.name) in _OMIT_WHEN_EMPTY_REPEATED:
                    continue
                if descriptor.full_name == "morphiq.api.v1.QuantityValidity" and (
                    field.name == "region" and getattr(msg, "status", 0) != 1
                ):
                    continue
                out[field.name] = []
                continue
            if field.type == field.TYPE_MESSAGE:
                out[field.name] = [_decode_message_obj(item) for item in raw_list]
            elif field.type == field.TYPE_ENUM:
                decoded_enums = [_decode_enum(field, int(item)) for item in raw_list]
                out[field.name] = [val for val in decoded_enums if val is not None]
            else:
                out[field.name] = list(raw_list)
        elif field.type == field.TYPE_MESSAGE:
            if msg.HasField(field.name):
                out[field.name] = _decode_message_obj(getattr(msg, field.name))
        elif field.has_presence:
            if msg.HasField(field.name):
                raw_val = getattr(msg, field.name)
                if field.type == field.TYPE_ENUM:
                    enum_text = _decode_enum(field, int(raw_val))
                    if enum_text is not None:
                        out[field.name] = enum_text
                else:
                    out[field.name] = raw_val
        else:
            raw_val = getattr(msg, field.name)
            if field.type == field.TYPE_ENUM:
                enum_text = _decode_enum(field, int(raw_val))
                if enum_text is not None:
                    out[field.name] = enum_text
            else:
                out[field.name] = raw_val

    return out


def decode_response(message_name: str, raw: bytes) -> dict[str, Any]:
    """Decode a Protobuf wire response into the JSON-shaped dict models expect."""
    msg = _message_class(message_name)()
    msg.ParseFromString(raw)
    return _decode_message_obj(msg)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while pos < len(buf):
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
    raise ValueError("Truncated varint in google.rpc.Status")


def _extract_error_response_bytes(status_details_bin: bytes) -> bytes | None:
    """Extract ``morphiq.api.v1.ErrorResponse`` bytes from ``google.rpc.Status``."""
    _, any_pb2, _, _, _ = _import_grpc()
    pos = 0
    size = len(status_details_bin)
    while pos < size:
        tag, pos = _read_varint(status_details_bin, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            _, pos = _read_varint(status_details_bin, pos)
        elif wire_type == 2:
            length, pos = _read_varint(status_details_bin, pos)
            if pos + length > size:
                return None
            payload = status_details_bin[pos : pos + length]
            pos += length
            if field_num == 3:
                detail = any_pb2.Any()
                detail.ParseFromString(payload)
                if detail.type_url == _ERROR_RESPONSE_TYPE_URL:
                    return bytes(detail.value)
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            return None
    return None


def _metadata_to_dict(metadata: Any, key: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if not metadata:
        return result
    for entry_key, entry_val in metadata:
        if isinstance(entry_val, bytes):
            continue
        text = str(entry_val)
        if key:
            text = text.replace(key, "[REDACTED]")
        result[str(entry_key).lower()] = text
    return result


def _status_details_bin(metadata: Any) -> bytes | None:
    if not metadata:
        return None
    for entry_key, entry_val in metadata:
        if str(entry_key).lower() == "grpc-status-details-bin" and isinstance(entry_val, bytes):
            return entry_val
    return None


def _redact_json_bytes(body: bytes, key: str | None) -> bytes:
    if not key:
        return body
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body.replace(key.encode(), b"[REDACTED]")
    changed = False

    def visit(value: Any) -> Any:
        nonlocal changed
        if isinstance(value, str):
            if key in value:
                changed = True
                return value.replace(key, "[REDACTED]")
        elif isinstance(value, list):
            return [visit(item) for item in value]
        elif isinstance(value, dict):
            return {visit(k): visit(v) for k, v in value.items()}
        return value

    sanitized = visit(payload)
    return json.dumps(sanitized).encode() if changed else body


def decode_grpc_success(
    raw_bytes: bytes,
    message_name: str,
    model: type[Any],
    *,
    headers: dict[str, str],
    key: str | None,
) -> Any:
    """Decode a successful gRPC response message into its Pydantic SDK model."""
    request_id = headers.get("x-request-id")
    try:
        decoded = decode_response(message_name, raw_bytes)
        body = _redact_json_bytes(json.dumps(decoded).encode(), key)
    except Exception:
        raise ResponseError(
            request_id=request_id, body=raw_bytes, headers=headers, metadata=None
        ) from None
    try:
        result = model.model_validate_json(body)
    except ValidationError:
        metadata = None
        try:
            payload = json.loads(body)
            if isinstance(payload, dict):
                metadata = ResponseMetadata.model_validate(payload.get("metadata"))
        except (ValueError, UnicodeDecodeError, ValidationError):
            pass
        raise ResponseError(
            request_id=request_id, body=body, headers=headers, metadata=metadata
        ) from None
    result._raw_body = body
    result._headers = headers
    return result


def raise_grpc_error(
    rpc_error: Any,
    *,
    billable: bool,
    key: str | None,
    transport_message: Any,
) -> None:
    """Map a ``grpc.RpcError`` to ``APIError`` / ``RateLimitError`` / ``TransportError``."""
    grpc, _, _, _, _ = _import_grpc()
    initial = rpc_error.initial_metadata() if hasattr(rpc_error, "initial_metadata") else ()
    trailing = rpc_error.trailing_metadata() if hasattr(rpc_error, "trailing_metadata") else ()
    headers = {**_metadata_to_dict(initial, key), **_metadata_to_dict(trailing, key)}
    request_id = headers.get("x-request-id")

    details_bin = _status_details_bin(trailing)
    if details_bin:
        try:
            error_bytes = _extract_error_response_bytes(details_bin)
        except Exception:
            error_bytes = None
        if error_bytes is not None:
            try:
                decoded = decode_response("ErrorResponse", error_bytes)
                flattened: dict[str, Any] = dict(decoded.get("error") or {})
                if "metadata" in decoded:
                    flattened["metadata"] = decoded["metadata"]
                body = _redact_json_bytes(json.dumps(flattened).encode(), key)
                problem = ErrorResponse.model_validate_json(body)
            except Exception:
                problem = None
                body = error_bytes
            if problem is not None:
                error_cls = RateLimitError if problem.status == 429 else APIError
                raise error_cls(
                    status_code=problem.status,
                    problem=problem,
                    request_id=request_id,
                    body=body,
                    headers=headers,
                ) from None

    code = rpc_error.code() if hasattr(rpc_error, "code") else None
    if code == grpc.StatusCode.DEADLINE_EXCEEDED:
        raise RequestTimeout(transport_message("timed out", billable)) from None
    raise TransportError(transport_message("failed before a complete response", billable)) from None


def build_call_metadata(
    *, api_key: str | None, max_cu: int | None, public: bool
) -> tuple[tuple[str, str], ...]:
    """Construct gRPC request metadata (never sending credentials on public calls)."""
    entries: list[tuple[str, str]] = []
    if not public and api_key:
        entries.append(("authorization", f"Bearer {api_key}"))
    if max_cu is not None:
        entries.append(("x-morphiq-max-cu", str(max_cu)))
    return tuple(entries)


def create_sync_channel(base_url: str) -> Any:
    """Create a synchronous gRPC channel with retries disabled."""
    grpc, _, _, _, _ = _import_grpc()
    target, use_tls = parse_grpc_target(base_url)
    if use_tls:
        return grpc.secure_channel(target, grpc.ssl_channel_credentials(), options=_CHANNEL_OPTIONS)
    return grpc.insecure_channel(target, options=_CHANNEL_OPTIONS)


def create_async_channel(base_url: str) -> Any:
    """Create an async ``grpc.aio`` channel with retries disabled."""
    grpc, _, _, _, _ = _import_grpc()
    grpc_aio = _import_grpc_aio()
    target, use_tls = parse_grpc_target(base_url)
    if use_tls:
        return grpc_aio.secure_channel(
            target, grpc.ssl_channel_credentials(), options=_CHANNEL_OPTIONS
        )
    return grpc_aio.insecure_channel(target, options=_CHANNEL_OPTIONS)


def invoke_sync(
    channel: Any,
    path: str,
    payload: dict[str, Any] | None,
    model: type[Any],
    *,
    timeout: float | None,
    metadata: tuple[tuple[str, str], ...],
    billable: bool,
    key: str | None,
    transport_message: Any,
) -> Any:
    """Execute one unary gRPC call synchronously."""
    grpc, _, _, _, _ = _import_grpc()
    route = GRPC_ROUTES[path]
    request_bytes = encode_request(route.request_message, payload)
    unary = channel.unary_unary(route.full_method)
    try:
        response_bytes, call = unary.with_call(request_bytes, timeout=timeout, metadata=metadata)
    except grpc.RpcError as error:
        raise_grpc_error(error, billable=billable, key=key, transport_message=transport_message)
        raise AssertionError("unreachable") from None
    headers = {
        **_metadata_to_dict(call.initial_metadata(), key),
        **_metadata_to_dict(call.trailing_metadata(), key),
    }
    return decode_grpc_success(
        bytes(response_bytes), route.response_message, model, headers=headers, key=key
    )


async def invoke_async(
    channel: Any,
    path: str,
    payload: dict[str, Any] | None,
    model: type[Any],
    *,
    timeout: float | None,
    metadata: tuple[tuple[str, str], ...],
    billable: bool,
    key: str | None,
    transport_message: Any,
) -> Any:
    """Execute one unary gRPC call asynchronously via ``grpc.aio``."""
    grpc, _, _, _, _ = _import_grpc()
    route = GRPC_ROUTES[path]
    request_bytes = encode_request(route.request_message, payload)
    unary = channel.unary_unary(route.full_method)
    call = unary(request_bytes, timeout=timeout, metadata=metadata)
    try:
        response_bytes = await call
    except grpc.RpcError as error:
        raise_grpc_error(error, billable=billable, key=key, transport_message=transport_message)
        raise AssertionError("unreachable") from None
    initial = await call.initial_metadata()
    trailing = await call.trailing_metadata()
    headers = {**_metadata_to_dict(initial, key), **_metadata_to_dict(trailing, key)}
    return decode_grpc_success(
        bytes(response_bytes), route.response_message, model, headers=headers, key=key
    )
