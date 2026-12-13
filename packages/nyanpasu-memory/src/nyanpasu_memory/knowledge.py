"""Small independently retrievable conclusions. Access and provenance are assigned by the service."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00\r\n]+$")
]


class KnowledgePoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)

    subject: Label
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400, pattern=r"^[^\x00]+$")]
    topics: list[Label] = Field(max_length=12)
    symbols: list[Label] = Field(max_length=16)
    paths: list[Label] = Field(max_length=12)
    audience: Label

    @field_validator("body")
    @classmethod
    def _no_references(cls, value: str) -> str:
        if "memory:" in value:
            raise ValueError("memory references are attached by the service")
        return value


class KnowledgeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    items: list[KnowledgePoint] = Field(max_length=16)

    @field_validator("items")
    @classmethod
    def _distinct_subjects(cls, items: list[KnowledgePoint]) -> list[KnowledgePoint]:
        if len({(item.audience, item.subject.casefold()) for item in items}) != len(items):
            raise ValueError("knowledge subjects must be distinct per audience")
        return items

    def validate_audiences(self, audiences: tuple[str, ...]) -> None:
        if any(item.audience not in ("project", *audiences) for item in self.items):
            raise ValueError("unknown knowledge audience")


class Knowledge(KnowledgePoint):
    """One authorized conclusion as seen by an agent or the Dashboard."""

    id: str
    domain: str
    context_key: str
    context_generation: int
    sources: list[str]
    revision: str
    updated_at: str
    stale: bool
