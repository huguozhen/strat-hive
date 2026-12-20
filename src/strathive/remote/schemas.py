"""Argument shapes for business tools: published in tools/list and checked before any use case strategies.

The ledger core keeps its own rules (ranges, ownership, state); these shapes only make the expected
structure discoverable and reject misspelt or unknown fields with their path."""
import functools
import inspect
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import BeforeValidator, ConfigDict, Field, ValidationError, create_model, with_config

from strathive.core.rules import LedgerError

STRICT = ConfigDict(extra="forbid")


def _decimal_text(value):
    """JSON numbers become their shortest decimal text, so 4.05 stays 4.05."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return repr(value)
    return value


Amount = Annotated[str, BeforeValidator(_decimal_text),
                   Field(pattern=r"^[0-9]+(\.[0-9]+)?$", description="Decimal string, e.g. \"10.25\"")]
Count = Annotated[int, Field(ge=0, description="Shares for stocks, units for ETFs")]
Time = Annotated[str, Field(description="ISO 8601 time; without an offset it is Beijing time")]
Day = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD")]
Security = Annotated[str, Field(description="Code (600000), symbol (SH.600000) or exact name")]
Side = Literal["buy", "sell"]


@with_config(STRICT)
class OpeningPosition(TypedDict):
    security: Security
    quantity: Count
    unit_cost: Amount
    position_date: NotRequired[Day]


@with_config(STRICT)
class BrokerPosition(TypedDict):
    security: Security
    quantity: Count
    unit_cost: NotRequired[Amount | Literal[""] | None]


@with_config(STRICT)
class HandoffValuation(TypedDict):
    security: Security
    price: Amount
    source: Annotated[str, Field(description="Where the price comes from")]


@with_config(STRICT)
class Fees(TypedDict, total=False):
    """Actual fees from the broker receipt; null restores the computed fee."""
    commission: Amount | None
    stamp_duty: Amount | None
    transfer_fee: Amount | None


InstructionReason = Annotated[str, Field(description="先用 100 字以内的通俗中文说明依据、风险和时效。通知展示前 100 字，账本保留全文。")]


@with_config(STRICT)
class InstructionTerms(TypedDict):
    quantity_min: Count
    quantity_max: Count
    price_min: NotRequired[Amount | None]
    price_max: NotRequired[Amount | None]
    valid_from: Time
    valid_until: Time
    urgent: NotRequired[Annotated[bool, Field(strict=True, description="重大异动才标记紧急，尝试飞书应用内加急")]]
    trigger_condition: NotRequired[Annotated[str, Field(max_length=100, description="交易员在券商端设置的触发条件")]]
    watch_id: NotRequired[Annotated[int, Field(strict=True, gt=0, description="依赖人工盯盘时填写已确认的预约编号")]]


@with_config(STRICT)
class MonitoringPolicy(TypedDict, total=False):
    mode: Literal["off", "manual", "external"]
    interval_seconds: Count
    grace_seconds: Count
    timeout_seconds: Count
    reconciliation_seconds: Count
    next_expected_at: Time
    max_position_weight: Amount


@with_config(STRICT)
class Resource(TypedDict):
    purpose: str
    uri: str
    revision: NotRequired[str]
    digest: NotRequired[str]


@with_config(STRICT)
class StrategyDefinition(TypedDict, total=False):
    body: Annotated[str, Field(description="Markdown text of the strategy")]
    parameters: dict[str, Any]
    resources: list[Resource]


@with_config(STRICT)
class FillFact(TypedDict):
    """A broker receipt that cannot be assigned to a strategy yet."""
    security: Security
    side: Side
    count: Count
    price: Amount
    effective_at: Time
    overrides: NotRequired[Fees]
    reason: NotRequired[str]
    note: NotRequired[str]
    instruction_id: NotRequired[int]
    instruction_revision_id: NotRequired[int]


@with_config(STRICT)
class TradeChanges(TypedDict, total=False):
    """Only the fields that change."""
    security: Security
    side: Side
    quantity: Count
    price: Amount
    effective_at: Time
    overrides: Fees
    instruction_id: int | None
    instruction_revision_id: int | None
    reason: str
    note: str


@with_config(ConfigDict(extra="allow"))
class ReviewContent(TypedDict, total=False):
    """Review notes; further fields are kept as written."""
    start: Annotated[Time, Field(description="Window start, e.g. the week's first session, for trade deviations")]
    observation: str
    conclusion: str
    next_action: str
    evidence: list[Any]


@functools.cache
def _model(method):
    fields = {}
    for p in inspect.signature(method).parameters.values():
        if p.name != "self":
            fields[p.name] = (p.annotation, ... if p.default is p.empty else p.default)
    return create_model(f"{method.__name__}_arguments", __config__=STRICT, **fields)


def arguments(method, values):
    """Validated arguments the caller actually gave; defaults stay with the method."""
    try:
        model = _model(method).model_validate(values if isinstance(values, dict) else {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in exc.errors())
        raise LedgerError("invalid_input", problems) from None
    return {name: getattr(model, name) for name in model.model_fields_set}


@with_config(STRICT)
class Handoff(TypedDict):
    strategy_id: int
    expected_revision: int
    cash: Amount
    valuations: NotRequired[list[HandoffValuation]]
