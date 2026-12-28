"""Typed Python Contracts that auto-compile to JSON Schema Draft 2020-12."""

from __future__ import annotations

import re
from typing import Any, ClassVar, Dict, Optional

from pydantic import BaseModel, ConfigDict

_CAMEL_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_2 = re.compile(r"([a-z0-9])([A-Z])")


def event_name_from_class(cls: type[Any]) -> str:
    """Resolve event name from a Contract subclass (__event_name__ or CamelCase -> snake_case)."""
    explicit = getattr(cls, "__event_name__", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    name = _CAMEL_1.sub(r"\1_\2", cls.__name__)
    return _CAMEL_2.sub(r"\1_\2", name).lower()


class Contract(BaseModel):
    """Base class for typed BatonOrch handoff event contracts.

    Subclass this with standard Pydantic v2 fields to define an event payload.
    The framework automatically compiles it into a JSON Schema Draft 2020-12
    contract for deterministic runtime validation on the Hub.
    """

    model_config = ConfigDict(extra="forbid")
    __event_name__: ClassVar[Optional[str]] = None

    @classmethod
    def event_name(cls) -> str:
        return event_name_from_class(cls)

    @classmethod
    def to_json_schema(cls) -> Dict[str, Any]:
        schema = cls.model_json_schema(mode="validation")
        schema.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
        # Remove Pydantic 'title' at root only? No, Draft 2020-12 allows title & $defs cleanly.
        return schema
