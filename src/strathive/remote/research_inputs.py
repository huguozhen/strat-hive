"""Discoverable private inputs shared by the manager and the signed user actions."""
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field, with_config

from .schemas import STRICT, Time

Symbol = Annotated[str, Field(pattern=r"^(SH|SZ|BJ)\.[0-9]{6}$")]
Number = Annotated[int, Field(strict=True, ge=1, le=2**63-1)]


@with_config(STRICT)
class ResearchInput(TypedDict):
    source: str
    key: str
    value: Any
    version: str
    available_at: Time
    acquired_at: NotRequired[Time]
    observed_at: NotRequired[Time]
    unit: NotRequired[str]
    scope: NotRequired[str]
    reference: NotRequired[str]


@with_config(STRICT)
class HypothesisRef(TypedDict):
    hypothesis_id: Number
    revision: Number
    stance: NotRequired[Literal["adopt", "question", "stop"]]


@with_config(STRICT)
class Decision(TypedDict):
    """Use a full symbol, or a non-trading subject for a research decision."""
    symbol: str
    action: Literal["buy", "sell", "hold", "defer", "decline", "withdraw", "adopt", "question", "stop"]
    reason: NotRequired[str]
    target_quantity: NotRequired[Number]
    thesis: NotRequired[str]
    invalidation: NotRequired[str]
    logic_changed: NotRequired[bool]
    hypotheses: NotRequired[list[HypothesisRef]]
    inputs: NotRequired[list[ResearchInput]]
    rule: NotRequired[str]
    batch: NotRequired[str]
    next_check: NotRequired[str]
    decision_id: NotRequired[Number]
    expected_revision: NotRequired[Number]
    previous_decision_id: NotRequired[Number]
    cycle_id: NotRequired[str]
    cycle_revision: NotRequired[Number]


@with_config(STRICT)
class HypothesisRecord(TypedDict, total=False):
    """New claims set a review deadline, including those triggered by an external event."""
    hypothesis_id: Number
    expected_revision: Number
    previous_hypothesis_id: Number
    decision_id: Number
    decision_revision: Number
    thesis: str
    invalidation: str
    scope: str
    symbols: list[Symbol]
    condition: str
    evidence_source: str
    target_period: str
    due_at: Time
    event: str
    inputs: list[ResearchInput]
    reason: str
    tracking: Literal["tracking", "paused", "stopped"]
    result: Literal["met", "missed", "insufficient"]


HypothesisOperation = Literal["create", "extract", "evidence", "observe", "verify", "track"]


@with_config(STRICT)
class Adoption(TypedDict, total=False):
    """Only materials explicitly listed on the user ticket are adopted."""
    hypotheses: list[HypothesisRef]
    inputs: list[ResearchInput]
    adopt_check: bool
