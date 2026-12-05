"""Shape-checked JSON conversion for the frozen domain dataclasses.

Each model lists its fields once, in the order its ``to_dict`` writes them, and this
module turns that list into the ``to_dict``/``from_dict`` pair. Fields marked
``early`` are shape-checked before the required ones, the order the loaders have
always used. The messages keep the field name and the type it expected, because the
tolerant loaders and their tests depend on them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

Transform = Callable[[Any], Any]


class Field(NamedTuple):
    """How one field is written, read, pre-checked and what its absence means."""

    encode: Transform
    decode: Callable[..., Any]
    missing: Any = None
    early: bool = False


def _scalar(kind: type[Any], label: str, *, optional: bool = False,
            word: str = "None", missing: Any = None, early: bool = False) -> Field:
    """A required or nullable value of one Python kind; ``bool`` is never an ``int``."""

    def decode(name: str, value: Any, shape_only: bool = False) -> Any:
        if value is None and optional:
            return None
        ok = isinstance(value, kind) and not (kind is int and isinstance(value, bool))
        if not ok:
            suffix = f" or {word}" if optional else ""
            raise ValueError(f"field {name!r} must be {label}{suffix}")
        return value

    return Field(lambda value: value, decode, missing, early)


def text(*, optional: bool = False, word: str = "None", early: bool = False) -> Field:
    return _scalar(str, "str", optional=optional, word=word, early=early)


def count(*, optional: bool = False, early: bool = False) -> Field:
    return _scalar(int, "int", optional=optional, early=early)


def flag(missing: Any = None, *, early: bool = False) -> Field:
    return _scalar(bool, "bool", missing=missing, early=early)


def choice(allowed: frozenset[str], *, missing: Any = None, early: bool = False) -> Field:
    """A string restricted to one of ``allowed`` (a model ``Literal``)."""

    def decode(name: str, value: Any, shape_only: bool = False) -> Any:
        if not isinstance(value, str):
            raise ValueError(f"field {name!r} must be str")
        if value not in allowed:
            raise ValueError(f"field {name!r} has unexpected value {value!r}")
        return value

    return Field(lambda value: value, decode, missing, early)


def moment(formatter: Transform, parser: Transform, *, optional: bool = False,
           early: bool = False) -> Field:
    """An RFC3339 instant written with ``formatter`` and read with ``parser``."""

    def encode(value: Any) -> Any:
        return None if value is None else formatter(value)

    def decode(name: str, value: Any, shape_only: bool = False) -> Any:
        if value is None and optional:
            return None
        if not isinstance(value, str):
            suffix = " or None" if optional else ""
            raise ValueError(f"field {name!r} must be str{suffix}")
        return value if shape_only else parser(value)

    return Field(encode, decode, None, early)


def nested(dataclass: type[Any], *, early: bool = False) -> Field:
    """A nested model, written as an object and allowed to be null."""

    def encode(value: Any) -> Any:
        return None if value is None else value.to_dict()

    def decode(name: str, value: Any, shape_only: bool = False) -> Any:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError(f"field {name!r} must be an object or null")
        return value if shape_only else dataclass.from_dict(value)

    return Field(encode, decode, None, early)


def enumeration(enum: type[Any]) -> Field:
    """A string-backed Enum written as its value and read back by its constructor."""

    def decode(name: str, value: Any, shape_only: bool = False) -> Any:
        if not isinstance(value, str):
            raise ValueError(f"field {name!r} must be str")
        return enum(value)

    return Field(lambda member: member.value, decode)


def series(message: str, *, item: type[Any] | None = None,
           model: type[Any] | None = None, missing: Any = None) -> Field:
    """A JSON list written back as a tuple; every collection was pre-checked first."""

    def invalid(value: Any) -> bool:
        if item is None:
            return False
        if item is int:
            return isinstance(value, bool) or not isinstance(value, int)
        return not isinstance(value, item)

    def encode(value: Any) -> Any:
        return [model.to_dict(element) if model else element for element in value]

    def decode(name: str, values: Any, shape_only: bool = False) -> Any:
        if not isinstance(values, list) or any(invalid(value) for value in values):
            raise ValueError(f"field {name!r} must be {message}")
        if shape_only:
            return values
        return tuple(model.from_dict(value) if model else value for value in values)

    return Field(encode, decode, missing, True)


class JsonModel:
    """The one ``to_dict``/``from_dict`` pair a frozen model needs."""

    __slots__ = ()
    _fields: tuple[tuple[str, Field], ...] = ()
    _payload = ""

    def to_dict(self) -> dict[str, Any]:
        return {name: field.encode(getattr(self, name)) for name, field in self._fields}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Any:
        if cls._payload and not isinstance(data, Mapping):
            raise ValueError(f"{cls._payload} payload must be a mapping")
        for name, field in cls._fields:
            if field.early:
                field.decode(name, data.get(name, field.missing), shape_only=True)
        values = {
            name: field.decode(name, data.get(name, field.missing))
            for name, field in cls._fields
        }
        return cls(**values)
