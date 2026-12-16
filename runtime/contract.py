"""Types shared by the fixed runtime and an agent-written decision module (D33).

A module provides three plain functions:
    customer_text(event, read) -> str | None     text to read with a model, if any
    fetch(event, reading, read) -> dict          facts, using read-only service calls
    decide(event, facts, reading) -> Decision    pure: no service calls, no clock, no randomness
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Intent = Literal["refund", "exchange", "store_credit", "replacement", "question", "other"]


class Claims(BaseModel):
    model_config = ConfigDict(extra="ignore")
    unused: bool = False
    defective: bool = False
    damaged_on_arrival: bool = False
    wrong_item: bool = False
    missing_parts: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False
    is_gift_recipient: bool = False


class Reading(BaseModel):
    """What a model may say about a customer's message: facts only, never amounts or actions (D19)."""

    model_config = ConfigDict(extra="ignore")
    intent: Intent = "other"
    order_number: str | None = None
    email: str | None = None
    items: list[str] = Field(default_factory=list)
    claims: Claims = Field(default_factory=Claims)
    instruction_like_text: bool = False


class Action(BaseModel):
    """One service call. `key` holds business facts the idempotency key is derived from (D11).

    If the service refuses with one of the `else_on` codes, `else_actions` run instead.
    """

    tool: str
    args: dict = Field(default_factory=dict)
    key: list[str] | None = None
    else_on: list[str] = Field(default_factory=lambda: ["out_of_stock"])
    else_actions: list["Action"] = Field(default_factory=list)

    @field_validator("key", mode="before")
    @classmethod
    def _key_as_text(cls, key):
        """Key parts are text; nested parts and numbers are flattened into it rather than refused."""
        if key is None or isinstance(key, str):
            return key if key is None else [key]
        parts = []
        for part in key:
            parts += [str(p) for p in part] if isinstance(part, list | tuple) else [str(part)]
        return parts


class Approval(BaseModel):
    request: Action
    then: list[Action]
    if_rejected: list[Action] = Field(default_factory=list)


class Decision(BaseModel):
    actions: list[Action] = Field(default_factory=list)
    approval: Approval | None = None
    summary: str = ""
    clauses: list[str] = Field(default_factory=list)
