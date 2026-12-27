"""One config per server, composed from the sections the server registers.

A server's config is not one big class. It is a root section plus keyed sections, each
a pydantic model marked with ``@config``, and this module composes them into one strict
model. It imports no FastMCP, so a config can be loaded and described without a server.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import keyword
import os
import re
import string
import types
import typing
import warnings
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, TypeVar

import yaml
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Json,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
    TypeAdapter,
    ValidationError,
    create_model,
)
from pydantic import Field as _PydanticField
from pydantic.errors import PydanticUndefinedAnnotation, PydanticUserError
from pydantic.fields import FieldInfo
from pydantic.json_schema import GenerateJsonSchema, PydanticJsonSchemaWarning

from ._references import (
    PREFIXES,
    SCHEME,
    Held,
    References,
    Resolver,
    _ReadFailed,
    _Ref,
    _Referenced,
    _ReferencedBytes,
    _ReferencedStr,
)
from .components import Component, _components

M = TypeVar("M", bound=BaseModel)


class ConfigError(ValueError):
    """A config that did not load: the message names each path and its source."""


class _SectionError(TypeError):
    """A section the config refuses when it composes them.

    A ``TypeError`` to a library caller. The CLI prints its one line and exits 2.
    """


# The stamp ``config`` leaves on a class. A dunder name, so pydantic leaves it alone,
# and read from the class's own ``vars()``, so a subclass never inherits a key.
_STAMP = "__kubed_config_key__"

# "No default given" for ``Field``, so ``None`` stays a usable default.
_UNSET: Any = object()


class Config(BaseModel):
    """The base a section may subclass. It refuses unknown keys.

    ``Inject[Config]`` resolves to the whole loaded config.
    """

    model_config = ConfigDict(extra="forbid")


def _builtin_sections() -> tuple[type[BaseModel], ...]:
    """The sections every server has, composed before its own.

    Imported here, not at the top: ``_builtins`` defines them with this module's
    ``Config``, ``Field`` and ``config``.
    """
    from ._builtins import BUILTINS

    return BUILTINS


def _builtin_keys() -> tuple[str, ...]:
    """The built-in sections' keys, in the order they are composed."""
    return tuple(vars(cls)[_STAMP] for cls in _builtin_sections())


def _check_hooks(keys: Iterable[object], what: str) -> frozenset[str]:
    """The keys, each checked to be a built-in's key, as a set.

    ``what`` is the argument named in the error, ``"hooks="`` or ``"hooked="``.

    Raises:
        ValueError: A key isn't a built-in's.
    """
    builtins = _builtin_keys()
    checked = list(keys)
    for key in checked:
        if not isinstance(key, str) or key not in builtins:
            raise ValueError(
                f"{what} takes a built-in's key, one of "
                f"{', '.join(repr(k) for k in builtins)}; got {key!r}"
            )
    return frozenset(checked)


def _check_key(key: object) -> None:
    if not isinstance(key, str):
        raise TypeError(f"A config key must be a str, got a {type(key).__qualname__}")
    if (
        not key.isidentifier()
        or keyword.iskeyword(key)
        or key.startswith(("_", "model_"))
        or hasattr(BaseModel, key)
    ):
        raise ValueError(
            f"{key!r} can't be a config key: it must be an identifier that isn't a "
            "Python keyword, doesn't start with '_' or 'model_', and isn't an "
            "attribute of a pydantic model"
        )


def config(key: str | None = None) -> Callable[[type[M]], type[M]]:
    """Mark a pydantic model as a section of the server's config.

    ``@config()`` marks the root section, whose fields sit at the top of the config.
    ``@config("recording")`` marks a keyed section, which sits under that key. The class
    is returned unchanged, and the server picks it up through ``sections=``.

    A subclass doesn't inherit its parent's mark: a subclass that should replace its
    parent carries its own ``@config(key)``. A section may be any ``BaseModel`` that
    forbids unknown keys, and ``Config`` is one.

    The composed top level is frozen, and so a ``mode="after"`` validator on the root
    section can't assign to ``self``. Keyed sections aren't frozen, so their validators
    can.

    Args:
        key: The section's key, an identifier that isn't a Python keyword, doesn't
            start with ``_`` or ``model_`` and isn't an attribute of ``BaseModel``.
            ``None`` is the root.

    Raises:
        TypeError: The key isn't a ``str``, the decorator was written without
            parentheses, or the decorated class isn't a ``BaseModel`` subclass.
        ValueError: The key can't name a section.
    """
    if isinstance(key, type):
        raise TypeError(
            f"Write @config(), with parentheses, to mark {key.__qualname__} "
            "as the root section"
        )
    if key is not None:
        _check_key(key)

    def stamp(cls: type[M]) -> type[M]:
        if not (isinstance(cls, type) and issubclass(cls, BaseModel)):
            kind = cls.__qualname__ if isinstance(cls, type) else type(cls).__qualname__
            raise TypeError(
                f"@config marks a pydantic BaseModel subclass, got {kind}"
                f"{'' if isinstance(cls, type) else ' (an instance)'}"
            )
        setattr(cls, _STAMP, key)
        return cls

    return stamp


def Field(
    default: Any = _UNSET,
    *,
    doc: str | None = None,
    env: str | None = None,
    arg: str | None = None,
    sensitive: bool = False,
    references: bool | Literal["optional"] | None = None,
    **kwargs: Any,
) -> Any:
    """Pydantic's ``Field``, with the config item's metadata.

    ``doc`` is the field's description. ``env`` is the environment variable and ``arg``
    the command-line flag that set it, taken literally: nothing derives or prefixes
    them. A sensitive item is one whose type is a secret type, ``SecretStr``,
    ``SecretBytes`` or ``Secret[T]``: pydantic masks it in ``repr``, ``str`` and every
    dump, ``get_secret_value()`` reads it, and the schema never writes its default.
    ``sensitive=True`` says so, and is refused at composition on a field with no
    secret type. ``references`` says whether the field follows references (CFG-7):
    ``None`` takes its type's default, and ``"optional"`` follows them and lets one be
    missing. They are written to the field's ``json_schema_extra``, and only the ones
    given. Every other keyword goes to pydantic.

    Raises:
        TypeError: ``env`` or ``arg`` isn't a non-empty ``str``, ``references`` isn't
            one of its four values, or ``description`` or ``json_schema_extra`` is
            passed, which ``doc=`` and the item keywords replace.
    """
    for name in ("description", "json_schema_extra"):
        if name in kwargs:
            raise TypeError(
                f"Field() takes doc=, env=, arg= and sensitive= in place of {name}="
            )
    extra: dict[str, Any] = {}
    for name, value in (("env", env), ("arg", arg)):
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            raise TypeError(
                f"Field({name}=) must be a non-empty str, got a "
                f"{type(value).__qualname__}"
            )
        extra[name] = value
    if sensitive:
        extra["sensitive"] = True
    if references is not None:
        if not (references is True or references is False or references == "optional"):
            raise TypeError(
                'Field(references=) takes None, True, False or "optional", got a '
                f"{type(references).__qualname__}"
            )
        extra["references"] = references
    if doc is not None:
        kwargs["description"] = doc
    if extra:
        kwargs["json_schema_extra"] = extra
    if default is _UNSET:
        return _PydanticField(**kwargs)
    return _PydanticField(default, **kwargs)


class _Top(Config):
    """The top of the composed config: frozen, whatever the root section says, and
    holding the config's own items, which no section supplies."""

    model_config = ConfigDict(frozen=True)

    transport: Literal["stdio", "http", "sse", "streamable-http"] = Field(
        "stdio",
        doc="The transport FastMCP serves on.",
        env="TRANSPORT",
        arg="--transport",
    )


class NoDecode:
    """Marks a field whose env var or flag reaches its validators as the raw text.

    Written as ``Annotated[list[str], NoDecode]``. Without it, a list, tuple, set, dict
    or model field reads its env var or flag as JSON. With it, the text is passed as it
    is, so the field's own ``mode="before"`` validator can split it as it likes.
    """


class _Item(NamedTuple):
    """One field of the composed config, reached from the top through model fields.

    ``loc`` is the keys its value is validated under, ``attrs`` the attribute names
    that read it back from the loaded config, and ``path`` the dotted ``loc``. A
    ``leaf`` is a field the walk doesn't descend into. ``env`` and ``arg`` are the names
    that set it, as written, ``sensitive`` says a secret type is in its annotation or,
    on a leaf, a model with a secret field at any depth, and ``takes`` says how a raw
    value from an env var or a flag decodes. ``references`` is the field's setting as
    given (CFG-7). ``info`` is the field itself, for its default and its description.
    """

    loc: tuple[str, ...]
    attrs: tuple[str, ...]
    path: str
    leaf: bool
    env: str | None
    arg: str | None
    sensitive: bool
    takes: Literal["string", "array", "object"]
    references: bool | Literal["optional"] | None
    info: FieldInfo


class _Composition(NamedTuple):
    """What ``_compose`` returns: the model, who holds and lost each key, its items."""

    model: type[Config]
    held: dict[str | None, type[BaseModel]]
    replaced: dict[str | None, tuple[type[BaseModel], ...]]
    items: tuple[_Item, ...]


def _where(key: str | None) -> str:
    return "the root section" if key is None else f"the section {key!r}"


def _register(
    cls: Any,
    held: dict[str | None, type[BaseModel]],
    replaced: dict[str | None, list[type[BaseModel]]],
) -> None:
    if not isinstance(cls, type):
        raise _SectionError(
            f"Sections are classes, got an instance of {type(cls).__qualname__}: "
            "values for the config go in config="
        )
    if _STAMP not in vars(cls):
        raise _SectionError(
            f"{cls.__qualname__} has no @config of its own: add @config(...) to it"
        )
    key = vars(cls)[_STAMP]
    holder = held.get(key)
    if holder is None:
        held[key] = cls
    elif cls is holder or cls in replaced.get(key, ()):
        return
    elif issubclass(cls, holder):
        replaced.setdefault(key, []).append(holder)
        held[key] = cls
    elif issubclass(holder, cls):
        replaced.setdefault(key, []).append(cls)
    else:
        raise ValueError(
            f"{_where(key)} is claimed by both {holder.__qualname__} and "
            f"{cls.__qualname__}; one must subclass the other"
        )


def _parts(annotation: object) -> Iterable[object]:
    """Every node of an annotation: itself, then the arguments of its generics.

    A NewType and a type alias are followed to what they name, and a subscripted alias
    to its arguments too. ``Annotated`` metadata, such as a nested ``FieldInfo``, is a
    node too.
    """
    if hasattr(annotation, "__supertype__"):  # a NewType
        yield from _parts(annotation.__supertype__)
        return
    if hasattr(annotation, "__value__") and not isinstance(annotation, type):
        # A TypeAliasType, or one subscripted, as Many[Login]: its body holds a
        # TypeVar where the subscript holds the type, so both are followed.
        yield from _parts(annotation.__value__)
        for arg in typing.get_args(annotation):
            yield from _parts(arg)
        return
    yield annotation
    for arg in typing.get_args(annotation):
        yield from _parts(arg)


def _models_in(annotation: object) -> Iterable[type]:
    """The classes an annotation reaches: itself, and the arguments of its generics."""
    return (part for part in _parts(annotation) if isinstance(part, type))


def _is_secret(annotation: object) -> bool:
    """Whether an annotation is a secret type, which pydantic masks wherever it prints.

    That is ``SecretStr``, ``SecretBytes``, ``Secret[T]``, or a subclass of any of them.
    """
    origin = typing.get_origin(annotation) or annotation
    return isinstance(origin, type) and issubclass(
        origin, (SecretStr, SecretBytes, Secret)
    )


# Per class, as pydantic's own per-class data is. Weak, so a composed model that's
# dropped isn't kept alive.
_SENSITIVE: weakref.WeakKeyDictionary[type, frozenset[str]] = (
    weakref.WeakKeyDictionary()
)


def _sensitive_fields(cls: type[BaseModel]) -> frozenset[str]:
    """The names of ``cls``'s fields with a secret type anywhere in the annotation.

    ``SecretStr | None``, ``list[SecretStr]`` and ``dict[str, SecretStr]`` all count. A
    field that holds another model isn't sensitive for that model's fields.
    """
    names = _SENSITIVE.get(cls)
    if names is None:
        names = frozenset(
            name
            for name, info in cls.model_fields.items()
            if any(_is_secret(part) for part in _parts(info.annotation))
        )
        _SENSITIVE[cls] = names
    return names


def _holds_secret(annotation: object) -> bool:
    """Whether an annotation reaches a model with a secret field, at any depth.

    Such a model is dumped by its own serializer, which may write its secret as
    anything, so a leaf holding it is shown as a secret.
    """
    queue = [m for m in _models_in(annotation) if issubclass(m, BaseModel)]
    seen = set(queue)
    while queue:
        cls = queue.pop()
        if _sensitive_fields(cls):
            return True
        for info in cls.model_fields.values():
            for model in _models_in(info.annotation):
                if issubclass(model, BaseModel) and model not in seen:
                    seen.add(model)
                    queue.append(model)
    return False


# The keywords ``Field`` writes that only mean something on the field itself.
_ITEM_KEYWORDS = ("env", "arg", "sensitive", "references")


def _check_item_keywords(cls: type[BaseModel], name: str, path: str) -> None:
    """Refuse item keywords that would silently do nothing, or a false ``sensitive``.

    A name on a field whose alias isn't a ``str`` is refused too: the name's value is
    written under one key, and such a field takes its value under others.
    """
    info = cls.model_fields[name]
    alias = info.validation_alias
    named = [
        k
        for k in ("env", "arg")
        if isinstance(info.json_schema_extra, dict) and k in info.json_schema_extra
    ]
    if named and not (alias is None or isinstance(alias, str)):
        written = " and ".join(f"{k}=" for k in named)
        raise _SectionError(
            f"{path}: a named item takes a plain string alias or none, not an "
            f"{type(alias).__name__}: drop its {written} or its validation_alias"
        )
    for part in _parts(info.annotation):
        if isinstance(part, FieldInfo) and isinstance(part.json_schema_extra, dict):
            given = [k for k in _ITEM_KEYWORDS if k in part.json_schema_extra]
            if given:
                written = " and ".join(f"{k}=" for k in given)
                raise _SectionError(
                    f"{path}: {written} in a Field inside the annotation is never "
                    "read: put Field(...) on the field itself"
                )
    extra = info.json_schema_extra
    if (
        isinstance(extra, dict)
        and extra.get("sensitive")
        and name not in _sensitive_fields(cls)
    ):
        raise _SectionError(
            f"{path}: sensitive=True needs a secret type: use SecretStr, "
            "SecretBytes or Secret[T]"
        )
    _check_inherited_names(cls, name, path)


def _names_of(info: FieldInfo) -> dict[str, str]:
    """The ``env`` and ``arg`` a field was given, by keyword."""
    extra = info.json_schema_extra
    if not isinstance(extra, dict):
        return {}
    return {k: extra[k] for k in ("env", "arg") if k in extra}


def _check_inherited_names(cls: type[BaseModel], name: str, path: str) -> None:
    """Refuse a field that drops an ``env`` or ``arg`` a model base's field gave it.

    Pydantic drops a parent field's metadata when a subclass redefines the field, so
    a bare redefinition would lose the names that set it, at any depth of the chain.
    Each keyword is compared on its own, with the nearest model base whose field of
    the same name has that keyword. The error lists every keyword dropped and names
    the nearest base that has any of them. Restating either under another name is
    allowed.
    """
    kept = _names_of(cls.model_fields[name])
    dropped: dict[str, str] = {}
    nearest: type[BaseModel] | None = None
    for base in cls.__mro__[1:]:
        if not (isinstance(base, type) and issubclass(base, BaseModel)):
            continue
        field = base.model_fields.get(name)
        given = {} if field is None else _names_of(field)
        for kind in ("env", "arg"):
            if kind in kept or kind in dropped or kind not in given:
                continue
            dropped[kind] = given[kind]
            nearest = nearest or base
    if nearest is None:
        return
    # In the keyword order, whichever base each one came from.
    dropped = {k: dropped[k] for k in ("env", "arg") if k in dropped}
    written = " and ".join(f"{k}={v!r}" for k, v in dropped.items())
    restated = ", ".join(f"{k}={v!r}" for k, v in dropped.items())
    them = "them" if len(dropped) > 1 else "it"
    raise _SectionError(
        f"{path}: redefines {nearest.__qualname__}.{name} without its "
        f"{written}: restate Field(..., {restated}) to keep {them}"
    )


def _is_typed_dict(cls: object) -> bool:
    """Whether ``cls`` is a TypedDict, from ``typing`` or from ``typing_extensions``.

    Before Python 3.12 ``typing.is_typeddict`` doesn't know the latter's classes, so
    the check is structural: a ``dict`` subclass that carries the TypedDict key sets.
    """
    return typing.is_typeddict(cls) or (
        isinstance(cls, type)
        and issubclass(cls, dict)
        and hasattr(cls, "__required_keys__")
        and hasattr(cls, "__optional_keys__")
    )


def _check_strict(
    cls: type,
    path: str,
    seen: set[type],
) -> None:
    if cls in seen:
        return
    seen.add(cls)
    if isinstance(cls, type) and issubclass(cls, BaseModel):
        if issubclass(cls, RootModel):
            raise _SectionError(
                f"{cls.__qualname__} at {path} is a RootModel, which can't forbid "
                "unknown keys: use a model with named fields"
            )
        if cls.model_config.get("extra") != "forbid":
            raise _SectionError(
                f"{cls.__qualname__} at {path} allows unknown keys: "
                "give it model_config = ConfigDict(extra='forbid')"
            )
        if not cls.__pydantic_complete__:
            try:
                cls.model_rebuild(raise_errors=True)
            except (PydanticUndefinedAnnotation, PydanticUserError) as exc:
                raise _SectionError(
                    f"{cls.__qualname__} at {path} has an annotation that doesn't "
                    "resolve, so its fields can't be checked"
                ) from exc
        prefix = "" if path == "the root section" else f"{path}."
        for name, info in cls.model_fields.items():
            _check_item_keywords(cls, name, f"{prefix}{name}")
            _check_references(info, f"{prefix}{name}")
            for inner in _models_in(info.annotation):
                _check_strict(inner, f"{prefix}{name}", seen)
    elif dataclasses.is_dataclass(cls) or _is_typed_dict(cls):
        raise _SectionError(
            f"{cls.__qualname__} at {path} is a dataclass or TypedDict, which doesn't "
            "refuse unknown keys: make it a pydantic model that forbids them"
        )


def _strip(annotation: object) -> object:
    """The annotation under any ``Annotated``, NewType and type alias wrapping it."""
    while True:
        if typing.get_origin(annotation) is Annotated:
            annotation = typing.get_args(annotation)[0]
        elif hasattr(annotation, "__supertype__"):
            annotation = annotation.__supertype__
        elif hasattr(annotation, "__value__") and not isinstance(annotation, type):
            annotation = annotation.__value__
        else:
            return annotation


def _members(annotation: object) -> tuple[object, ...] | None:
    """A union's members other than ``None``, or ``None`` when it isn't a union."""
    if typing.get_origin(annotation) not in (typing.Union, types.UnionType):
        return None
    return tuple(m for m in typing.get_args(annotation) if m is not type(None))


def _model_typed(annotation: object) -> type[BaseModel] | None:
    """The one model class a field holds, past ``Annotated`` and a ``None``, or None.

    A union of several models, a list, dict or tuple of models and a secret aren't
    model-typed.
    """
    annotation = _strip(annotation)
    members = _members(annotation)
    if members is not None:
        if len(members) != 1:
            return None
        annotation = _strip(members[0])
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _kind(annotation: object) -> Literal["string", "array", "object"]:
    """How a raw value for ``annotation`` decodes: as text, a JSON array or object."""
    annotation = _strip(annotation)
    members = _members(annotation)
    if members is not None:
        kinds = {_kind(m) for m in members}
        return kinds.pop() if len(kinds) == 1 else "string"
    origin = typing.get_origin(annotation) or annotation
    if not isinstance(origin, type):
        return "string"
    if issubclass(origin, Secret):  # Secret[T] decodes as T
        args = typing.get_args(annotation) or next(
            (
                typing.get_args(base)
                for base in getattr(origin, "__orig_bases__", ())
                if isinstance(typing.get_origin(base), type)
                and issubclass(typing.get_origin(base), Secret)
            ),
            (),
        )
        return _kind(args[0]) if args else "string"
    if issubclass(origin, (SecretStr, SecretBytes, str, bytes, bytearray)):
        return "string"
    if issubclass(origin, (BaseModel, Mapping)):
        return "object"
    if issubclass(origin, (Sequence, AbstractSet)):
        return "array"
    return "string"


def _takes(info: FieldInfo) -> Literal["string", "array", "object"]:
    """How a field's raw value decodes. ``NoDecode`` anywhere on it makes it text.

    So does pydantic's ``Json``, whose validator parses the raw string itself and
    refuses one already decoded.
    """
    marks = (*info.metadata, *_parts(info.annotation))
    if any(m in (NoDecode, Json) or isinstance(m, (NoDecode, Json)) for m in marks):
        return "string"
    return _kind(info.annotation)


# Where a reference can stand: a terminal node of a field's annotation, of one of five
# kinds by its union's members, ``None`` aside. A secret kind holds only secret types,
# a union a plain type too; the read-once ones hold ``Secret[T]`` and no ``SecretStr``
# or ``SecretBytes``, which read again (CFG-27).
_RefKind = Literal["secret", "read-once secret", "union", "read-once union", "plain"]
_SECRET_KINDS = frozenset({"secret", "read-once secret"})
# The kinds that may say a reference may be missing (CFG-28).
_REREAD_KINDS = frozenset({"secret", "union"})
# A walk's value for an annotation walked without data.
_NO_VALUE: Any = object()


def _container(origin: object) -> Literal["object", "array"] | None:
    """Whether a node the walk goes through holds values by key or by index."""
    if not isinstance(origin, type) or issubclass(
        origin, (str, bytes, bytearray, SecretStr, SecretBytes, Secret, BaseModel)
    ):
        return None
    if issubclass(origin, Mapping):
        return "object"
    if issubclass(origin, (Sequence, AbstractSet)):
        return "array"
    return None


def _is_model(node: object) -> bool:
    origin = typing.get_origin(node) or node
    return isinstance(origin, type) and issubclass(origin, BaseModel)


def _walks(node: object) -> bool:
    """Whether the walk goes into ``node``, a model or a collection, rather than
    stopping at it as a position."""
    return _is_model(node) or _container(typing.get_origin(node) or node) is not None


def _ref_kind(node: object) -> _RefKind | None:
    """The kind of position ``node`` is, by its members that aren't models or
    collections, or ``None`` for a node the walk goes into: models, entered by their
    own fields."""
    node = _strip(node)
    members = _members(node)
    members = (node,) if members is None else tuple(_strip(m) for m in members)
    holds = set()
    for member in members:
        origin = typing.get_origin(member) or member
        if _walks(member):
            continue
        if isinstance(origin, type) and issubclass(origin, (SecretStr, SecretBytes)):
            holds.add("reread")
        elif isinstance(origin, type) and issubclass(origin, Secret):
            holds.add("once")
        else:
            holds.add("plain")
    if not holds:
        return None
    if "plain" not in holds:
        return "secret" if "reread" in holds else "read-once secret"
    if "reread" in holds:
        return "union"
    return "read-once union" if "once" in holds else "plain"


def _shape(value: Any) -> Literal["object", "array"] | None:
    """Which of a union's walked members a value can take: a mapping or a model takes
    models and mappings, a list, tuple or set the other collections. A marker, a
    tuple too, is text."""
    if isinstance(value, (Mapping, BaseModel)):
        return "object"
    if isinstance(value, (list, tuple, AbstractSet)) and not isinstance(value, _Marker):
        return "array"
    return None


def _positions(
    annotation: object, value: Any = _NO_VALUE, below: tuple[int | str, ...] = ()
) -> Iterable[tuple[tuple[int | str, ...], object, Any]]:
    """Each position ``value`` reaches in ``annotation``, as its loc below the field,
    its node and the value there. A union is entered by the members the value's shape
    can take: a mapping by its models and mappings, a list by its other collections,
    anything else by the rest, which are one position. A mapping or a list that no
    such member takes reaches the rest, as a ``Secret[list[str]]`` takes a list.
    Models are yielded as one node, to be entered by each one's own fields. Without a
    value, each position of the annotation is yielded once, and each member is entered.
    """
    node = _strip(annotation)
    members = _members(node)
    if members is None:
        members = (node,)
    elif value is None:
        return
    ends = tuple(m for m in members if not _walks(_strip(m)))
    walked = [_strip(m) for m in members if _walks(_strip(m))]
    if value is not _NO_VALUE:
        shape = _shape(value)
        if shape is None:
            walked = []
        else:
            walked = [
                m
                for m in walked
                if ("object" if _is_model(m) else _container(typing.get_origin(m) or m))
                == shape
            ]
            if walked:
                ends = ()
    if ends:
        whole = len(ends) == len(members)
        yield below, node if whole else typing.Union[ends], value  # noqa: UP007
    models = tuple(m for m in walked if _is_model(m))
    if models:
        yield below, models[0] if len(models) == 1 else typing.Union[models], value  # noqa: UP007
    for member in walked:
        if not _is_model(member):
            yield from _inside(member, value, below)


def _inside(
    node: object, value: Any, below: tuple[int | str, ...]
) -> Iterable[tuple[tuple[int | str, ...], object, Any]]:
    """The positions ``value`` reaches inside a collection."""
    origin = typing.get_origin(node) or node
    args = typing.get_args(node)
    if _container(origin) == "object":
        inner = args[1] if len(args) == 2 else Any
        if value is _NO_VALUE:
            yield from _positions(inner, value, below)
        elif isinstance(value, Mapping):
            for key, item in value.items():
                yield from _positions(inner, item, (*below, key))
        return
    fixed = origin is tuple and args and args[-1] is not Ellipsis
    inners = args if fixed else (args[0] if args else Any,)
    if value is _NO_VALUE:
        for inner in inners:
            yield from _positions(inner, value, below)
    elif isinstance(value, (list, tuple, AbstractSet)):
        for i, item in enumerate(value):
            if fixed and i >= len(inners):
                break
            yield from _positions(inners[i if fixed else 0], item, (*below, i))


def _below(loc: tuple[int | str, ...]) -> str:
    """A loc below an item, as a path writes it: ``[0]`` for an index, ``.key`` for a
    key or a field."""
    return "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc)


def _setting(info: FieldInfo) -> bool | Literal["optional"] | None:
    """A field's ``references`` as given."""
    extra = info.json_schema_extra
    return extra.get("references") if isinstance(extra, dict) else None


def _follows(
    setting: bool | Literal["optional"] | None, kind: _RefKind
) -> Literal[False, True, "optional"]:
    """Whether a position of ``kind`` follows references under a field's setting
    (CFG-23). Only a secret that reads again may be missing (CFG-28)."""
    if setting is None:
        return kind != "plain"
    if setting == "optional" and kind not in _REREAD_KINDS:
        return True
    return setting


def _field_follows(info: FieldInfo) -> Literal[False, True, "optional"]:
    """Whether any of a field's own positions follows, and as what (CFG-15)."""
    setting = _setting(info)
    kinds = {_ref_kind(node) for _, node, _ in _positions(info.annotation)}
    if not any(_follows(setting, k) for k in kinds if k is not None):
        return False
    return "optional" if setting == "optional" else True


def _text(value: Any) -> str | None:
    """The text a value written in code holds, to be checked for a reference, or
    ``None`` when it holds none. A referenced secret is never read here."""
    if isinstance(value, _Referenced):
        return None
    if isinstance(value, (SecretStr, SecretBytes, Secret)):
        value = value.get_secret_value()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else None


def _is_reference(text: str, kind: _RefKind) -> bool:
    """Whether text at a following position is a reference: on a secret kind, any
    scheme is one (CFG-25); elsewhere, only a prefix a connection answers (CFG-23)."""
    if kind in _SECRET_KINDS:
        return SCHEME.match(text) is not None
    return text.startswith(PREFIXES)


_DEFAULT_REFERENCE = (
    "{}: a default can't be a reference; write it in the config file, an env var or "
    "a flag"
)


def _refuse_reference_default(
    annotation: object,
    setting: bool | Literal["optional"] | None,
    value: Any,
    path: str,
) -> None:
    """Refuse a default written as a reference, at any depth (CFG-24)."""
    for below, node, held in _positions(annotation, value):
        kind = _ref_kind(node)
        if kind is None:  # models, each entered by its own fields
            if isinstance(held, BaseModel):
                models: tuple[Any, ...] = (type(held),)
            else:
                models = tuple(
                    typing.get_origin(m) or m for m in _members(node) or (node,)
                )
            for model in models:
                for name, info in model.model_fields.items():
                    key = _key(model, name, info)
                    if isinstance(held, BaseModel):
                        inner = getattr(held, name, None)
                    elif isinstance(held, Mapping) and key in held:
                        inner = held[key]
                    else:
                        continue
                    _refuse_reference_default(
                        info.annotation,
                        _setting(info),
                        inner,
                        f"{path}{_below(below)}.{key}",
                    )
        elif _follows(setting, kind):
            text = _text(held)
            if text is not None and _is_reference(text, kind):
                raise _SectionError(_DEFAULT_REFERENCE.format(f"{path}{_below(below)}"))


_OPTIONAL_REFUSED = (
    '{}: references="optional" takes an item holding SecretStr or SecretBytes, alone, '
    "with a plain type or in a collection"
)


def _check_references(info: FieldInfo, path: str) -> None:
    """Refuse ``"optional"`` where no secret reads again (CFG-28), and a default
    written as a reference (CFG-24)."""
    setting = _setting(info)
    if setting == "optional":
        kinds = {_ref_kind(node) for _, node, _ in _positions(info.annotation)}
        if not kinds & _REREAD_KINDS:
            raise _SectionError(_OPTIONAL_REFUSED.format(path))
    if info.default_factory is None and not info.is_required():
        _refuse_reference_default(info.annotation, setting, info.default, path)


def _walk_items(
    cls: type[BaseModel],
    loc: tuple[str, ...],
    attrs: tuple[str, ...],
    on_path: frozenset[type],
    items: list[_Item],
    direct: set[type],
    held_in: dict[type, str],
) -> None:
    """Add an item for each of ``cls``'s fields, descending into model-typed ones.

    ``direct`` collects the models descended into. ``held_in`` collects, for each model
    a leaf's annotation reaches, the path of the first leaf that holds it.
    """
    for name, info in cls.model_fields.items():
        here = (*loc, _key(cls, name, info))
        names = (*attrs, name)
        path = ".".join(here)
        inner = _model_typed(info.annotation)
        leaf = inner is None or inner in on_path
        extra = info.json_schema_extra
        if not isinstance(extra, dict):
            extra = {}
        items.append(
            _Item(
                loc=here,
                attrs=names,
                path=path,
                leaf=leaf,
                env=extra.get("env"),
                arg=extra.get("arg"),
                sensitive=name in _sensitive_fields(cls)
                or (leaf and _holds_secret(info.annotation)),
                takes=_takes(info),
                references=extra.get("references"),
                info=info,
            )
        )
        if inner is not None and not leaf:
            direct.add(inner)
            _walk_items(inner, here, names, on_path | {inner}, items, direct, held_in)
        else:
            for model in _models_in(info.annotation):
                if issubclass(model, BaseModel):
                    held_in.setdefault(model, path)


# A flag is ``--`` and a name that doesn't start with ``-``, with no space or ``=``.
_FLAG = re.compile(r"--[^-\s=][^\s=]*")
# The names quick-mcp reads itself, for the config file.
_RESERVED = {"env": "CONFIG_FILE", "arg": "--config-file"}
_NAME_KIND = {"env": "env var", "arg": "flag"}


def _is_hooked(item: _Item, hooked: AbstractSet[str]) -> bool:
    """Whether an item sits under a hooked key, so no name of it is read."""
    return item.loc[0] in hooked


def _is_top(item: _Item) -> bool:
    """Whether an item is one of the config's own, a field of ``_Top``."""
    return len(item.loc) == 1 and item.loc[0] in _Top.model_fields


def _check_names(
    items: Iterable[_Item], hooked: AbstractSet[str] = frozenset()
) -> None:
    """Refuse a malformed name, one of quick-mcp's own, or one declared twice.

    The items under a hooked key are skipped, as their names are never read, but
    for one check: the config's own items' names, composed first, are taken whatever
    is hooked, so a hooked item declaring one is still refused. A name declared twice
    where one side is under a built-in's key says to hook that built-in, which takes
    its names out of the check. Where one side is the config's own item, which no
    hook supplies, it says to drop the other's name instead.
    """
    builtins = _builtin_keys()
    declared: dict[tuple[str, str], _Item] = {}
    for item in items:
        skipped = _is_hooked(item, hooked)
        for kind, name in (("env", item.env), ("arg", item.arg)):
            if name is None:
                continue
            if skipped:
                taken = declared.get((kind, name)) if isinstance(name, str) else None
                if taken is not None and _is_top(taken):
                    _refuse_clash(kind, name, taken, item, builtins)
                continue
            if kind == "arg" and not (isinstance(name, str) and _FLAG.fullmatch(name)):
                raise _SectionError(
                    f"{item.path}: arg={name!r} isn't a flag: a flag starts with '--', "
                    "then a name with no space or '='"
                )
            if kind == "env" and not (
                isinstance(name, str) and name and "=" not in name and "\0" not in name
            ):
                raise _SectionError(
                    f"{item.path}: env={name!r} isn't an env var name: it must be a "
                    "non-empty str with no '=' or NUL character"
                )
            if name == _RESERVED[kind]:
                raise ValueError(
                    f"{item.path}: the {_NAME_KIND[kind]} {name} is quick-mcp's own: "
                    "it reads it for the config file"
                )
            first = declared.setdefault((kind, name), item)
            if first.path != item.path:
                _refuse_clash(kind, name, first, item, builtins)


def _refuse_clash(
    kind: str, name: str, first: _Item, item: _Item, builtins: Sequence[str]
) -> typing.NoReturn:
    """Raise for a name declared by both items, with a hint at how to settle it."""
    top = next((i for i in (first, item) if _is_top(i)), None)
    built_in = next((i.loc[0] for i in (first, item) if i.loc[0] in builtins), None)
    if top is not None:
        other = item if top is first else first
        hint = (
            f"; the top-level item {top.path} takes no hook: drop "
            f"{other.path}'s {kind}={name!r}"
        )
    elif built_in is None:
        hint = ""
    else:
        hint = f"; to keep your own, hook the built-in: hooks={{{built_in!r}: ...}}"
    raise ValueError(
        f"The {_NAME_KIND[kind]} {name!r} is declared by both {first.path} "
        f"and {item.path}{hint}"
    )


def _check_held(held_in: dict[type, str], direct: set[type]) -> None:
    """Refuse a name on a field of a model reached only through a container or union.

    Such a field has no one path a value could be set at. A model also reached as a
    model-typed field keeps its names, which set it there. The models below a held
    model, at any depth, are held too.
    """
    queue = list(held_in)
    while queue:
        cls = queue.pop(0)
        for info in cls.model_fields.values():
            for model in _models_in(info.annotation):
                if issubclass(model, BaseModel) and model not in held_in:
                    held_in[model] = held_in[cls]
                    queue.append(model)
    for cls, path in held_in.items():
        if cls in direct:
            continue
        for name, info in cls.model_fields.items():
            extra = info.json_schema_extra
            if not isinstance(extra, dict):
                continue
            for kind in ("env", "arg"):
                if kind in extra:
                    raise _SectionError(
                        f"{path}: {cls.__qualname__}.{name} can't be set by name, as "
                        f"{cls.__qualname__} is reached only through a list, dict, "
                        f"tuple or union: drop its {kind}={extra[kind]!r}"
                    )


def _items(
    model: type[BaseModel],
    root: type[BaseModel] | None,
    hooked: AbstractSet[str] = frozenset(),
) -> tuple[_Item, ...]:
    """The composed model's items, depth first in declaration order, checked.

    The names of the items under a hooked key aren't checked, as they aren't read.
    """
    items: list[_Item] = []
    direct: set[type] = {model} if root is None else {model, root}
    held_in: dict[type, str] = {}
    _walk_items(model, (), (), frozenset({model}), items, direct, held_in)
    _check_names(items, hooked)
    _check_held(held_in, direct)
    return tuple(items)


_NOT_ITERABLE = "sections= takes an iterable of section classes, such as a list"


def _compose(
    sources: Iterable[Iterable[type[BaseModel]]],
    *,
    hooked: frozenset[str] = frozenset(),
) -> _Composition:
    """Register the sections of every source and compose them into one config model.

    The built-in sections come first, then each source in order. The most derived class
    wins a key. Every field reached through model fields is recorded as an item, and the
    names items declare are checked here, so ``config_schema`` refuses what a server
    refuses. The names under a ``hooked`` key aren't checked, as a hook supplies that
    section and they are never read.
    """
    held: dict[str | None, type[BaseModel]] = {}
    replaced: dict[str | None, list[type[BaseModel]]] = {}
    if not isinstance(sources, Iterable):
        raise TypeError(_NOT_ITERABLE)
    for source in (_builtin_sections(), *sources):
        if isinstance(source, BaseModel):
            raise TypeError(
                f"sections= takes classes, got an instance of "
                f"{type(source).__qualname__}: values for the config go in config="
            )
        if isinstance(source, type):
            raise TypeError(
                "sections= takes classes in a sequence: write "
                f"sections=({source.__qualname__},)"
            )
        if not isinstance(source, Iterable):
            raise TypeError(_NOT_ITERABLE)
        for cls in source:
            _register(cls, held, replaced)

    seen: set[type] = set()
    for key, cls in held.items():
        _check_strict(cls, "the root section" if key is None else key, seen)

    root = held.get(None)
    for name in _Top.model_fields:
        if root is not None and name in root.model_fields:
            raise ValueError(
                f"The key {name!r} is a field of the root section "
                f"{root.__qualname__}, and the config's own item {name}"
            )
        if root is not None and hasattr(root, name):
            raise ValueError(
                f"The key {name!r} is an attribute of the root section "
                f"{root.__qualname__}, and the config's own item {name}"
            )
        if name in held:
            raise ValueError(
                f"The key {name!r} is the config's own item {name}, and the key of "
                f"{held[name].__qualname__}"
            )
    fields: dict[str, Any] = {}
    for key, cls in held.items():
        if key is None:
            continue
        if root is not None and key in root.model_fields:
            raise ValueError(
                f"The key {key!r} is a field of the root section "
                f"{root.__qualname__}, and the key of {cls.__qualname__}"
            )
        if root is not None and hasattr(root, key):
            raise ValueError(
                f"The key {key!r} is an attribute of the root section "
                f"{root.__qualname__}, and the key of {cls.__qualname__}"
            )
        if all(not f.is_required() for f in cls.model_fields.values()):
            # Validate ``{}`` rather than call ``cls()``, so a failing default is
            # reported under the key.
            fields[key] = (
                cls,
                _PydanticField(default_factory=dict, validate_default=True),
            )
        else:
            fields[key] = (cls, ...)

    bases = (root, _Top) if root is not None else (_Top,)
    model = create_model("Config", __base__=bases, __module__=__name__, **fields)
    return _Composition(
        model,
        held,
        {key: tuple(losers) for key, losers in replaced.items()},
        _items(model, root, hooked),
    )


class Source(NamedTuple):
    """Where a config item's value came from.

    ``kind`` is an open set: ``"default"``, ``"file"``, ``"env"``, ``"arg"``,
    ``"code"`` and ``"hook"`` today. ``name`` is the file's path, the env var or the
    flag, else ``None``. As a string it is the kind, then the name when there is one:
    ``default``, ``file /etc/kb.yaml``, ``env PORT``, ``arg --port``.
    """

    kind: str
    name: str | None = None

    def __str__(self) -> str:
        return self.kind if self.name is None else f"{self.kind} {self.name}"


class _Loaded(NamedTuple):
    """What ``_load`` returns: the config, what to inject for each class, its sources
    and its boot line.

    ``sources`` maps each leaf item's path to where its value came from. ``boot_line``
    names each item not at its default, its value and its source: the server logs it
    each time serving starts. ``references`` is the record of the references the load
    resolved, with the line logged after the boot line. ``resolver`` is the load's,
    through which ``Connections`` reads ``env://``, and whose working directory a
    ``file://`` read takes (CON-8, CON-10).
    """

    config: Config
    provided: dict[type, object]
    sources: Mapping[str, Source]
    boot_line: str
    schema: Callable[[], dict[str, Any]]
    references: References
    resolver: Resolver


def _bad_values(what: str) -> TypeError:
    return TypeError(
        f"config= takes a mapping or section instances, got {what}; "
        "classes go in sections="
    )


def _spread(
    items: Iterable[Any],
    held: dict[str | None, type[BaseModel]],
    replaced: dict[str | None, tuple[type[BaseModel], ...]],
) -> dict[str, Any]:
    """Turn section instances into one mapping, each under the key it belongs to."""
    data: dict[str, Any] = {}
    seen: set[str | None] = set()
    for item in items:
        if isinstance(item, type):
            raise _bad_values(f"the class {item.__qualname__}")
        if not isinstance(item, BaseModel):
            raise _bad_values(f"an instance of {type(item).__qualname__}")
        kind = type(item)
        exact = [key for key, cls in held.items() if cls is kind]
        matches = exact or [key for key, cls in held.items() if isinstance(item, cls)]
        # The most derived winning class takes an instance several of them match.
        matches.sort(key=lambda key: len(held[key].__mro__), reverse=True)
        if not matches:
            for key, losers in replaced.items():
                if isinstance(item, losers):
                    raise TypeError(
                        f"{kind.__qualname__} lost {_where(key)} to "
                        f"{held[key].__qualname__}: give an instance of "
                        f"{held[key].__qualname__}"
                    )
            raise _bad_values(
                f"an instance of {kind.__qualname__}, which isn't registered"
            )
        key = matches[0]
        if key in seen:
            raise ValueError(f"Two instances were given for {_where(key)}")
        seen.add(key)
        if key is None:
            data.update({name: getattr(item, name) for name in kind.model_fields})
        else:
            data[key] = item
    return data


def _path(loc: tuple[int | str, ...], model: type[BaseModel]) -> str:
    """Join a pydantic ``loc``: names with ``.``, indexes as ``[i]``, up to a secret.

    The walk keeps a set of model classes that only grows, starting with ``model``. A
    ``str`` part that is a first key of a field of any class in the set (``_accepts``)
    is written. If that field is sensitive the path ends after it, so no dict key or
    index below a secret prints, at any depth. Otherwise the model classes the field's
    annotation reaches,
    through ``Optional``, ``Annotated``, unions, lists, tuples, sets and dict values,
    join the set. Any other part, an index, a dict key or a union tag, is written and
    leaves the set as it is. A dict key that is also a field's name is taken for the
    field, and the set never shrinks, so a path may stop early but never late.
    """
    if not loc:
        return "the root section"
    path = ""
    at: tuple[type[BaseModel], ...] = (model,)
    for part in loc:
        if isinstance(part, int):
            path += f"[{part}]"
            continue
        if part.startswith("["):  # pydantic's "[key]", for a bad dict key
            path += part
        else:
            path += f".{part}" if path else part
        fields = [
            (cls, name)
            for cls in at
            for name, info in cls.model_fields.items()
            if part in _accepts(cls, name, info)
        ]
        if not fields:
            continue
        if any(name in _sensitive_fields(cls) for cls, name in fields):
            break
        reached = (
            inner
            for cls, name in fields
            for inner in _models_in(cls.model_fields[name].annotation)
            if issubclass(inner, BaseModel)
        )
        at = tuple(dict.fromkeys((*at, *reached)))
    return path


class _Layer(NamedTuple):
    """One source's values, keyed as the config, and the names that set them.

    ``names`` holds a ``(loc, name)`` pair for each contribution: the file layer has
    one, at ``()``, named by its path, values in code one at ``()`` with no name, and
    the hooks one per hooked key, at ``(key,)`` with no name.
    """

    kind: str
    data: dict[str, Any]
    names: tuple[tuple[tuple[str, ...], str | None], ...]


def _holds(data: Any, loc: tuple[int | str, ...]) -> bool:
    """Whether a layer's data reaches ``loc``, or a value that isn't a mapping above it.

    A list, a scalar or a model instance holds everything below it.
    """
    node = data
    for part in loc:
        if not isinstance(node, Mapping):
            return True
        if part not in node:
            return False
        node = node[part]
    return True


def _source(loc: tuple[int | str, ...], layers: Sequence[_Layer]) -> Source:
    """Where the value at ``loc`` came from: the highest layer holding it.

    Its name is the deepest contribution whose loc is a prefix of ``loc``, else the one
    contribution below ``loc`` when there is exactly one, else ``None``. No layer
    holding ``loc`` is the default.
    """
    for layer in reversed(layers):
        if not _holds(layer.data, loc):
            continue
        above = [(at, name) for at, name in layer.names if loc[: len(at)] == at]
        if above:
            return Source(layer.kind, max(above, key=lambda c: len(c[0]))[1])
        below = [name for at, name in layer.names if at[: len(loc)] == loc]
        return Source(layer.kind, below[0] if len(below) == 1 else None)
    return Source("default")


def _blank(value: object) -> bool:
    """Whether a value means unset: ``None``, or a string of only whitespace."""
    return value is None or (isinstance(value, str) and not value.strip())


def _unblank(data: Mapping[str, Any]) -> dict[str, Any]:
    """A file's mapping without its blank entries, at every depth of nested mappings.

    A list and what it holds are left to the validators.
    """
    return {
        key: _unblank(value) if isinstance(value, Mapping) else value
        for key, value in data.items()
        if not _blank(value)
    }


def _merge(low: Any, high: Any) -> Any:
    """``high`` over ``low``: mappings key by key at every depth, else ``high`` whole.

    A model instance under a mapping counts as its fields, keyed as it validates, so
    the keys the mapping doesn't set keep the instance's values. A field the mapping
    sets under another key it accepts takes the mapping's value alone, and one that
    accepts no key a value can be written under takes its class default.
    """
    if not isinstance(high, Mapping):
        return high
    if isinstance(low, BaseModel):
        instance, cls = low, type(low)
        low = {}
        for name, info in cls.model_fields.items():
            key, accepted = _key(cls, name, info), _accepts(cls, name, info)
            if key in accepted and not any(k in high for k in accepted if k != key):
                low[key] = getattr(instance, name)
    if not isinstance(low, Mapping):
        return high
    merged = dict(low)
    for key, value in high.items():
        merged[key] = _merge(merged[key], value) if key in merged else value
    return merged


def _by_alias(cls: type[BaseModel]) -> bool:
    return cls.model_config.get("validate_by_alias", True) is not False


def _alias_key(name: str, info: FieldInfo) -> str:
    """The one top-level key a field's value is written under, to be read by alias.

    That is its ``str`` alias, else the first of its alias choices that is a ``str``
    or an ``AliasPath`` of one ``str``, else its name.
    """
    alias = info.validation_alias
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    for choice in choices:
        if isinstance(choice, str):
            return choice
        if (
            isinstance(choice, AliasPath)
            and len(choice.path) == 1
            and isinstance(choice.path[0], str)
        ):
            return choice.path[0]
    return name


def _schema_key(name: str, info: FieldInfo) -> str:
    """The property a field is under in pydantic's schema.

    Pydantic's own rule: its ``str`` alias, else the first of its ``AliasChoices`` that
    is a ``str`` or an ``AliasPath`` of one ``str``, else its name. A bare
    ``AliasPath`` gives the name, even one of a single step.
    """
    alias = info.validation_alias
    if isinstance(alias, AliasChoices):
        return _alias_key(name, info)
    return alias if isinstance(alias, str) else name


def _key(cls: type[BaseModel], name: str, info: FieldInfo) -> str:
    """The one key a field of ``cls`` is written under, which it's read back from.

    A model that doesn't validate by alias takes the field's name.
    """
    return _alias_key(name, info) if _by_alias(cls) else name


def _accepts(cls: type[BaseModel], name: str, info: FieldInfo) -> tuple[str, ...]:
    """Every first key a field of ``cls`` takes its value under.

    That is its ``str`` alias, the first element of an ``AliasPath`` and of each
    ``AliasChoices`` choice, and its name when it has no alias or ``cls`` validates by
    name (``validate_by_name`` or ``populate_by_name``). A model that doesn't validate
    by alias takes the name alone.
    """
    alias = info.validation_alias
    if alias is None or not _by_alias(cls):
        return (name,)
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    keys = [c if isinstance(c, str) else c.path[0] for c in choices]
    settings = cls.model_config
    if settings.get("validate_by_name") or settings.get("populate_by_name"):
        keys.append(name)
    return tuple(dict.fromkeys(k for k in keys if isinstance(k, str)))


def _default_instance(info: FieldInfo) -> BaseModel | None:
    """A field's default when it's a model instance, or a no-argument factory makes one.

    A ``default_factory`` that takes no argument is called, once. One that takes the
    validated data is never called.
    """
    if isinstance(info.default, BaseModel):
        return info.default
    if info.default_factory is None or info.default_factory_takes_validated_data:
        return None
    made = info.get_default(call_default_factory=True)
    return made if isinstance(made, BaseModel) else None


def _over_defaults(model: type[BaseModel], data: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` over the defaults that are model instances, at every depth.

    A model-typed field whose data is a mapping, under any key the field accepts, and
    whose default is an instance, gets the instance's values for the keys the data
    leaves out. A ``default_factory`` that takes no argument is called once, only then,
    and its result merged over the same way when it is an instance. Pydantic calls it
    itself when the field is absent, so it runs once per load either way. A factory that
    takes the validated data is never called here.
    """
    merged = dict(data)
    for name, info in model.model_fields.items():
        inner = _model_typed(info.annotation)
        if inner is None:
            continue
        key = next((k for k in _accepts(model, name, info) if k in merged), None)
        if key is None or not isinstance(merged[key], Mapping):
            continue
        value = merged[key]
        default = _default_instance(info)
        if default is not None:
            value = _merge(default, value)
        merged[key] = _over_defaults(inner, value)
    return merged


def _nest(loc: tuple[str, ...], value: Any) -> dict[str, Any]:
    """``value`` under the keys of ``loc``, as one nested mapping."""
    for part in reversed(loc[1:]):
        value = {part: value}
    return {loc[0]: value}


_JSON_KIND = {"array": list, "object": dict}


def _decode(raw: Any, takes: Literal["string", "array", "object"]) -> tuple[Any, bool]:
    """A raw env var or flag value as its item takes it, and whether it decoded.

    Text is passed as it is, to pydantic's lax validation. A list, set, tuple, dict or
    model reads JSON of its kind.
    """
    if takes == "string":
        return raw, True
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None, False
    return value, isinstance(value, _JSON_KIND[takes])


def _named_layer(
    kind: str, raws: Iterable[tuple[int, _Item, str, Any]]
) -> tuple[_Layer, list[str]]:
    """The layer of the env vars or the flags that were set, and their decode errors.

    ``raws`` is ``(index, item, name, raw)`` in item order. A blank value is dropped
    first. The contributions merge by the depth of their item, then in item order, so
    a name on a nested field beats one on the model field holding it.
    """
    decoded: list[tuple[int, _Item, str, Any]] = []
    errors: list[str] = []
    for index, item, name, raw in raws:
        if _blank(raw):
            continue
        value, ok = _decode(raw, item.takes)
        if not ok:
            errors.append(
                f"  {item.path} ({Source(kind, name)}): must be a JSON {item.takes}"
            )
            continue
        decoded.append((index, item, name, value))
    decoded.sort(key=lambda each: (len(each[1].loc), each[0]))
    data: dict[str, Any] = {}
    for _, item, _, value in decoded:
        data = _merge(data, _nest(item.loc, value))
    names = tuple((item.loc, name) for _, item, name, _ in decoded)
    return _Layer(kind, data, names), errors


# The env vars a config no longer reads, each with what replaced it (CFG-21).
_REMOVED_ENV: dict[str, str] = {
    "STORE_URL": "set store.engine (STORE_ENGINE) and the redis section (REDIS_*)",
    "TASKS_URL": "the tasks run on the store's engine (STORE_ENGINE, REDIS_*)",
    "TASKS_NAME": "Docket is named <store prefix>-tasks (STORE_PREFIX)",
    "TASKS_CONCURRENCY": "pass TasksComponent(concurrency=...) in code",
    "TASKS_CHECK_INTERVAL": "pass TasksComponent(check_interval=...) in code",
    "TASKS_EXECUTION_TTL": "pass TasksComponent(execution_ttl=...) in code",
    "TASKS_ENCRYPTION_KEY": "pass TasksComponent(encryption_key=...) in code",
    "OPENAPI_ENABLED": "set server.openapi (OPENAPI)",
    "OPENAPI_TITLE": "the document's title is the server's name",
    "OPENAPI_DESCRIPTION": "the document's description is the distribution's summary",
    "OPENAPI_SERVERS": "call mcp.openapi_servers(...) in code",
    "HEALTH_READY_TIMEOUT": "pass HealthComponent(ready_timeout=...) in components=",
    "HEALTH_READY_TTL": "pass HealthComponent(ready_ttl=...) in components=",
}


def _removed_env(items: Sequence[_Item], environ: Mapping[str, str]) -> list[str]:
    """One line for each removed env var that is set, not blank, and that no read
    item declares: it names the variable and what replaced it, never the value.

    ``items`` are the items whose names are read, so one under a hooked key, which
    is never read, keeps no removed name.
    """
    declared = {item.env for item in items}
    return [
        f"  the environment ({Source('env', name)}): no item reads it any more; "
        f"{replacement}"
        for name, replacement in _REMOVED_ENV.items()
        if not _blank(environ.get(name)) and name not in declared
    ]


def _read_env(
    items: Sequence[_Item], environ: Mapping[str, str]
) -> tuple[_Layer, list[str]]:
    """The env layer: each item's declared env var, read by its exact name."""
    return _named_layer(
        "env",
        (
            (index, item, item.env, environ.get(item.env))
            for index, item in enumerate(items)
            if item.env is not None
        ),
    )


class _ArgvError(Exception):
    """What argparse would have printed before exiting."""


class _Parser(argparse.ArgumentParser):
    """An ``ArgumentParser`` that raises where argparse would exit."""

    def error(self, message: str) -> typing.NoReturn:
        raise _ArgvError(message)


_POSITIONAL = "  the arguments (arg): no item takes a positional argument, got {}; {}"


def _flag_in(token: str) -> str | None:
    """A token's text up to any ``=`` when that has a flag's shape, else ``None``.

    A flag holds no space either, so a token argparse kept whole is cut there too.
    """
    flag = re.split(r"[=\s]", token, maxsplit=1)[0]
    return flag if _FLAG.fullmatch(flag) else None


def _read_argv(
    items: Sequence[_Item],
    argv: Sequence[str],
    commands: AbstractSet[str] = frozenset(),
) -> tuple[dict[int, str], str | None, list[str], bool]:
    """Parse ``argv`` into each item's raw flag value, by item index.

    Returns the values, the ``--config-file`` value, the argv errors and whether
    argparse itself failed. A leftover with a flag's shape up to any ``=`` is an
    unknown flag, reported by that text. Without an ``=``, the token after it is its
    value when that has no flag's shape, even one starting with ``-``, and is never
    shown. Every other leftover, a short flag or a bare ``-`` included, is counted
    with the positionals and never quoted. So is every token after a bare ``--``,
    which argparse never sees, whatever its version does with one.
    """
    argv = list(argv)
    end = argv.index("--") if "--" in argv else len(argv)
    argv, after = argv[:end], argv[end + 1 :]
    parser = _Parser(
        prog="server",  # never read from sys.argv
        add_help=False,
        allow_abbrev=False,
        argument_default=argparse.SUPPRESS,
    )
    for index, item in enumerate(items):
        if item.arg is not None:
            parser.add_argument(item.arg, dest=f"item{index}")
    parser.add_argument(_RESERVED["arg"], dest="config_file")
    try:
        parsed, extras = parser.parse_known_args(argv)
    except _ArgvError as exc:
        return {}, None, [f"  the arguments ({Source('arg')}): {exc}"], True

    found = vars(parsed)
    values = {
        index: found[f"item{index}"]
        for index in range(len(items))
        if f"item{index}" in found
    }
    errors: list[str] = []
    positionals = len(after)
    hint = "a server passes argv=sys.argv[1:]"
    at = 0
    while at < len(extras):
        token = extras[at]
        at += 1
        flag = _flag_in(token)
        if flag is None:
            positionals += 1
            # Only registered command names can be shown, never a flag's value or
            # anything after --. Both have already been set aside.
            if token in commands:
                hint = f"{token} is a command: put it first"
            continue
        errors.append(
            f"  the arguments ({Source('arg', flag)}): no item takes this flag"
        )
        if "=" not in token and at < len(extras) and _flag_in(extras[at]) is None:
            at += 1  # its value, never shown
    if positionals:
        errors.append(_POSITIONAL.format(positionals, hint))
    return values, found.get("config_file"), errors, False


def _read_file(path: str) -> tuple[_Layer | None, str | None]:
    """The file layer read from ``path``, or the one line saying why it can't be.

    The path is used as given. The line names the path and the trouble, never the
    file's text nor the parser's message, which quotes it.
    """
    file = Path(path)
    data: Any = None
    text: str | None = None
    trouble: str | None = None
    try:
        if not file.exists():
            trouble = "does not exist"
        elif not file.is_file():
            trouble = "is not a file"
        else:
            text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        trouble = f"cannot be read: {type(exc).__name__}"
    if text is not None:
        try:
            data = yaml.safe_load(text)
        # Whatever the loader raises: a constructor's ValueError, such as a bad date,
        # quotes the value, and a bad tag's value can end in an AttributeError.
        except Exception as exc:  # noqa: BLE001  # CFG-9: never the exception's text
            mark = getattr(exc, "problem_mark", None)
            trouble = "is not valid YAML"
            if mark is not None:
                trouble += f" at line {mark.line + 1}, column {mark.column + 1}"
    if trouble is None:
        if data is None:
            data = {}
        if not isinstance(data, dict):
            trouble = f"must be a mapping, not a {type(data).__name__}"
        else:
            try:
                data = _unblank(data)
            except RecursionError:  # an anchor whose mapping holds itself
                trouble = "is not valid YAML"
            else:
                # OAS-13: a file names its schema for an editor; the loader skips it.
                data.pop("$schema", None)
    if trouble is not None:
        return None, f"  config file {path} {trouble}"
    return _Layer("file", data, (((), path),)), None


# Error types whose pydantic text can carry the input, and the fixed text said instead.
_FIXED_MESSAGES = {
    "union_tag_invalid": "the tag isn't one of the expected values",
    "zoneinfo_str": "invalid timezone",
    "byte_size_unit": "could not interpret the byte unit",
    "timezone_offset": "the timezone offset isn't the expected one",
    "bytes_invalid_encoding": "the data isn't valid in the expected encoding",
}
# A server's own validator raises these with its exception in ``ctx["error"]``.
# Pydantic's own checks use ``value_error`` too, with a string detail, so the context
# decides.
_OWN_WORDS = frozenset({"value_error", "assertion_error"})


def _message(error: Mapping[str, Any]) -> str:
    """The text for one validation error, never carrying the input.

    Pydantic's text is kept when it comes from the schema alone. The ones that append
    what went wrong with the input (``*_parsing``, ``json_invalid``, ``import_error``)
    are cut at their first ``, `` or ``: ``, which always comes before the detail, and a
    few others are replaced by a fixed text.
    """
    kind = error["type"]
    ctx = error.get("ctx") or {}
    if kind in _OWN_WORDS and isinstance(ctx.get("error"), Exception):
        return error["msg"]
    if kind in _FIXED_MESSAGES:
        return _FIXED_MESSAGES[kind]
    msg = error["msg"]
    if "error" in ctx or "reason" in ctx:
        cuts = [i for i in (msg.find(", "), msg.find(": ")) if i >= 0]
        return msg[: min(cuts)] if cuts else msg
    return msg


_BOTH = (
    "config= reads no flags or env vars: pass config=, or argv= and environ=, not both"
)
_BAD_ARGV = "argv= takes a list of strings, such as sys.argv[1:]"
_BAD_ENVIRON = "environ= takes a mapping of env var names to values, such as os.environ"


def _given(
    composition: _Composition,
    values: Mapping[str, Any] | BaseModel | Iterable[BaseModel],
) -> dict[str, Any]:
    """Values given in code as one mapping: as given, or section instances spread."""
    if isinstance(values, BaseModel):
        return _spread([values], composition.held, composition.replaced)
    if isinstance(values, Mapping):
        return dict(values)
    if isinstance(values, type):
        raise _bad_values(f"the class {values.__qualname__}")
    if isinstance(values, (str, bytes)):
        raise _bad_values(f"an instance of {type(values).__qualname__}")
    if isinstance(values, Iterable):
        return _spread(values, composition.held, composition.replaced)
    raise _bad_values(f"an instance of {type(values).__qualname__}")


_ANY = TypeAdapter(Any)


def _type_name(value: object) -> str:
    return f"<{type(value).__qualname__}>"


def _json(value: object) -> str:
    """A loaded value as JSON for the boot line, or its type's name where it has none.

    A field typed ``Any`` may hold an object pydantic can't write, and a load that
    validated must not fail on its log line, so such a value is named by its type and
    never shown.
    """
    try:
        return _ANY.dump_json(value, fallback=_type_name).decode()
    except ValueError:  # pydantic's serialization error, such as bytes not UTF-8
        return json.dumps(_type_name(value))


_MASK = "**********"


# A URL inside a string: its scheme and what follows to whitespace or the next scheme.
# Everything from "://" to the segment's last "@" is userinfo, so a "/", "?" or "#" in a
# password can't end it early, and an "@" in a path masks the host too: over-masked is
# safe, leaked is not. The "@" may be spelt "%40", matched as text and never decoded,
# so a password holding "%2540" is cut whole at the real separator after it. The scan
# walks the "://" marks with str.find, so it is linear in the string; a regex over a
# long run of scheme characters is quadratic.
_SCHEME_CHARS = frozenset(string.ascii_letters + string.digits + "+.-")
# Where userinfo may end: an "@", however it is spelt.
_SEPARATOR = re.compile(r"@|%40")
_SPACE = re.compile(r"\s")
# A query value named username, token, or ending in password: the store's rule, and
# the common names of a key, a bearer token and a signed URL's signature (CFG-22).
_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:[^&=#]*password|token|username|access_token|api_key|key|sig)=)[^&#]*"
)
# A path segment after a /token/ or /key/ segment, run to the next "/", "?", "#",
# quote or bracket; it is masked when it is long and holds a letter and a digit.
_PATH_TOKEN = re.compile(r"(?i)(?<=/)((?:token|key)/)([^/?#\s'\"<>()\[\]{}]{16,})")
_LETTER = re.compile(r"[A-Za-z]")
_DIGIT = re.compile(r"\d")
# A Telegram-style bot token as a whole path segment: bot<digits>:<secret>.
_BOT_TOKEN = re.compile(r"(?<=/)bot\d+:[\w-]{20,}(?=[/?#\s'\"<>()\[\]{}]|$)")
# user:password@host with no scheme: the user starts a word, the host ends one, an
# optional port and a sentence's "." or ":" after it.
_BARE_USERINFO = re.compile(
    r"(?<![\w.~%+:@/-])([\w.~%+-]+):[^\s/@'\"]+@"
    r"(?=[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*(?::\d{1,5})?[.:]?(?:[\s/,;)\]}>'\"]|$))"
)
# Schemes whose address is local@host, so "mailto:bob@example.com" is no credential.
_MAIL_SCHEMES = frozenset({"mailto", "sip", "sips", "xmpp"})
# A bearer token anywhere: the word Bearer, whitespace and a long token68 credential.
_BEARER = re.compile(r"(?i)\b(bearer\s+)[\w.~+/-]{16,}=*")


def _schemes(text: str) -> list[tuple[int, int]]:
    """Where each ``scheme://`` starts and where its ``://`` sits, in one pass."""
    found, sep = [], text.find("://")
    while sep != -1:
        start = sep
        while start and text[start - 1] in _SCHEME_CHARS:
            start -= 1
        while start < sep and text[start] not in string.ascii_letters:
            start += 1
        if start < sep:
            found.append((start, sep))
        sep = text.find("://", sep + 3)
    return found


def _last_separator(text: str) -> re.Match[str] | None:
    """Where userinfo in ``text`` would end: its last ``@`` or ``%40``, or ``None``."""
    found = list(_SEPARATOR.finditer(text))
    return found[-1] if found else None


def _path_token(match: re.Match[str]) -> str:
    """A ``/token/`` or ``/key/`` segment's value as ``***``, when it looks like one."""
    value = match[2]
    if _LETTER.search(value) and _DIGIT.search(value):
        return match[1] + "***"
    return match[0]


def _bare_userinfo(match: re.Match[str]) -> str:
    """A schemeless ``user:password@`` as ``***@``, but a ``mailto:local@`` as it is."""
    return match[0] if match[1].lower() in _MAIL_SCHEMES else "***@"


def _bare_masked(text: str) -> str:
    """Text outside every ``scheme://`` segment, its ``user:password@host`` masked."""
    return _BARE_USERINFO.sub(_bare_userinfo, text) if "@" in text else text


def _userinfo_masked(text: str) -> str:
    """``text`` with every credential CFG-19 and CFG-22 name written as ``***``, and
    nothing else changed.

    Each string is searched on its own: a URL may sit anywhere in it, as in
    ``--proxy-server=http://u:p@proxy:3128``. Userinfo ends at the last ``@`` or
    ``%40``, matched as text with no escape decoded, and is written ``***@``. In a URL,
    a secret query value and a token in its path are masked too; outside every URL, a
    schemeless ``user:password@host``; and anywhere, a ``Bearer`` token.
    """
    schemes = _schemes(text)
    out, at = [], 0
    for i, (start, sep) in enumerate(schemes):
        limit = schemes[i + 1][0] if i + 1 < len(schemes) else len(text)
        space = _SPACE.search(text, sep + 3, limit)
        end = space.start() if space else limit
        rest = text[sep + 3 : end]
        last = _last_separator(rest)
        if last is not None:
            rest = "***@" + rest[last.end() :]
        rest = _SECRET_QUERY.sub(r"\1***", rest)
        rest = _PATH_TOKEN.sub(_path_token, rest)
        rest = _BOT_TOKEN.sub("bot***", rest)
        out += [_bare_masked(text[at:start]), text[start : sep + 3], rest]
        at = end
    return _BEARER.sub(r"\1***", "".join([*out, _bare_masked(text[at:])]))


def _url_like(value: object) -> bool:
    """A value of pydantic's URL types, whichever module defines them."""
    module = type(value).__module__
    return module.startswith(("pydantic.networks", "pydantic_core"))


def _mask(value: object) -> object:
    if isinstance(value, (SecretStr, SecretBytes, Secret)):
        return _MASK
    if isinstance(value, RootModel):
        return _mask(value.root)
    if isinstance(value, BaseModel):
        fields = {name: getattr(value, name) for name in type(value).model_fields}
        return {k: _mask(v) for k, v in {**fields, **(value.model_extra or {})}.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _mask(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {
            (_userinfo_masked(k) if isinstance(k, str) else k): _mask(v)
            for k, v in value.items()
        }
    if isinstance(value, (bytes, bytearray)):
        try:
            return _userinfo_masked(bytes(value).decode())
        except UnicodeDecodeError:
            return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_mask(v) for v in value]
    if isinstance(value, str) or _url_like(value):
        return _userinfo_masked(str(value))
    return value


def _masked(value: object) -> object:
    """``value`` with every secret in it written as ``**********``, wherever it sits.

    A model and a dataclass become a dict of its fields by attribute name, so its own
    serializers never run. A mapping's values and a list's, tuple's or set's items are
    masked in turn. A value nested too deep to walk is named by its type.
    """
    try:
        return _mask(value)
    except RecursionError:
        return _type_name(value)


def _boot_line(
    leaves: Iterable[_Item], loaded: Config, sources: Mapping[str, Source]
) -> str:
    """The one line a load logs: each leaf not at its default, its value and source.

    A sensitive item's value is ``***``. Every other value is the loaded one, as JSON,
    masked at runtime before it is written, so no serializer of the server's can print
    a secret.
    """
    shown: list[str] = []
    for item in leaves:
        source = sources[item.path]
        if source.kind == "default":
            continue
        if item.sensitive:
            value = "***"
        else:
            node: Any = loaded
            for attr in item.attrs:
                node = getattr(node, attr, None)
            value = _json(_masked(node))
        shown.append(f"{item.path}={value} ({source})")
    return "config: " + (", ".join(shown) if shown else "all defaults")


def _references(refs: Sequence[_Ref]) -> References:
    """The record of ``refs``, with its line, each reference masked as the boot line
    masks a string (CFG-29), and the line for a command that never serves, where one
    held until the start is ``***``: until a connection answers it, it may be a
    password that starts with a scheme (CON-6)."""
    if not refs:
        return References(refs, None, None)
    shown = [f"{ref.path}={_mask(ref.reference)}" for ref in refs]
    unchecked = [
        f"{ref.path}=***" if ref.held_until_start else each
        for ref, each in zip(refs, shown, strict=True)
    ]
    return References(
        refs, "references: " + ", ".join(shown), "references: " + ", ".join(unchecked)
    )


def _drop(data: Mapping[str, Any], loc: tuple[str, ...]) -> dict[str, Any]:
    """``data`` without the value at ``loc``, copying the mappings on the way down."""
    head, rest = loc[0], loc[1:]
    out = dict(data)
    if rest:
        out[head] = _drop(out[head], rest)
    else:
        del out[head]
    return out


def _check_shapes(
    items: Sequence[_Item], layers: Sequence[_Layer]
) -> tuple[list[_Layer], list[str]]:
    """The layers without a non-mapping where a model belongs, and an error line each.

    Each non-leaf item's ``loc`` is checked in every layer: a ``BaseModel`` instance
    or a mapping there is fine, and ``None`` is left to the validators. Anything else
    is dropped from that layer, so the validators don't report the path again, and
    named by its type and its layer's source. Items go depth-first, so a parent's
    error removes what its children would see.
    """
    errors: list[str] = []
    checked = list(layers)
    for item in items:
        if item.leaf or not item.loc:
            continue
        for index, layer in enumerate(checked):
            node: Any = layer.data
            for part in item.loc:
                if not isinstance(node, Mapping) or part not in node:
                    node = None
                    break
                node = node[part]
            else:
                if node is None or isinstance(node, (Mapping, BaseModel)):
                    continue
                errors.append(
                    f"  {item.path} ({_source(item.loc, [layer])}): "
                    f"must be a mapping, not a {type(node).__name__}"
                )
                checked[index] = layer._replace(data=_drop(layer.data, item.loc))
    return checked, errors


_BAD_HOOKS = "hooks= takes a mapping of built-in keys to callables"


def _check_hook_mapping(
    hooks: Mapping[str, Callable[[Config], BaseModel]] | None,
) -> dict[str, Callable[[Config], BaseModel]]:
    """``hooks=`` as a dict, each key a built-in's and each value callable."""
    if hooks is None:
        return {}
    if not isinstance(hooks, Mapping):
        raise TypeError(_BAD_HOOKS)
    _check_hooks(hooks.keys(), "hooks=")
    for key, hook in hooks.items():
        if not callable(hook):
            raise TypeError(f"hooks[{key!r}] must be callable")
    return dict(hooks)


def _without(layer: _Layer, hooked: AbstractSet[str]) -> _Layer:
    """A layer without its entries under the hooked keys."""
    if not hooked:
        return layer
    return layer._replace(data={k: v for k, v in layer.data.items() if k not in hooked})


def _run_hooks(
    composition: _Composition,
    hooks: Mapping[str, Callable[[Config], BaseModel]],
    loaded: Config,
) -> tuple[dict[str, BaseModel], list[str]]:
    """Each hook's section, validated as its own class, and the errors of those that
    don't validate.

    The hooks run in built-in order, each given ``loaded``. A hook that raises
    propagates as it is. A field a result doesn't hold, as ``model_construct`` can
    leave one, is ``Field required``, whatever its default.
    """
    validated: dict[str, BaseModel] = {}
    lines: list[str] = []
    for key in (k for k in _builtin_keys() if k in hooks):
        holder = composition.held[key]
        result = hooks[key](loaded)
        if not isinstance(result, holder):
            raise TypeError(
                f"hooks[{key!r}] returned a {type(result).__qualname__}, "
                f"not an instance of {holder.__qualname__}"
            )
        cls = type(result)
        missing = [
            f"  {key}.{_path((_key(cls, name, info),), cls)} ({Source('hook')}): "
            "Field required"
            for name, info in cls.model_fields.items()
            if name not in vars(result)
        ]
        if missing:
            lines += missing
            continue
        try:
            validated[key] = cls.model_validate(_merge(result, {}))
        except ValidationError as exc:
            lines += [
                f"  {key}"
                + (f".{_path(error['loc'], cls)}" if error["loc"] else "")
                + f" ({Source('hook')}): {_message(error)}"
                for error in exc.errors(include_input=False, include_url=False)
            ]
    return validated, lines


class _Marker(NamedTuple):
    """A reference a text source wrote at a position that follows them, and that
    source, until the merge has settled which value stands (CFG-24)."""

    reference: str
    source: Source


class _Position(NamedTuple):
    """A position a text source's data reaches in the composed model: its loc in the
    data, its loc by each field's key, as the items and paths have it (CFG-13), the
    pattern of pydantic's error locs at it, the length of its field's loc, its node,
    its kind, its field and its value. ``mixed`` says the models of a union reach it by
    different rules (CFG-23)."""

    loc: tuple[int | str, ...]
    keyed: tuple[int | str, ...]
    pattern: tuple[Any, ...]
    depth: int
    node: object
    kind: _RefKind
    info: FieldInfo
    value: Any
    mixed: bool = False


def _reach(
    node: object,
    data: Any,
    loc: tuple[int | str, ...],
    keyed: tuple[int | str, ...],
    pattern: tuple[Any, ...],
) -> Iterable[_Position]:
    """Each position the mappings in ``data`` reach in a model, or in each model of a
    union, at any depth."""
    if not isinstance(data, Mapping):
        return
    for member in _members(node) or (node,):
        model = typing.get_origin(member) or member
        for name, info in model.model_fields.items():
            for key in _accepts(model, name, info):
                if key not in data:
                    continue
                field, at = (*loc, key), (*keyed, _key(model, name, info))
                for below, inner, value in _positions(info.annotation, data[key]):
                    here, there = (*field, *below), (*at, *below)
                    kind = _ref_kind(inner)
                    shown = (
                        *pattern,
                        key,
                        *_tagged(info.annotation, below, last=kind is None),
                    )
                    if kind is None:
                        yield from _reach(inner, value, here, there, shown)
                    else:
                        yield _Position(
                            here, there, shown, len(field), inner, kind, info, value
                        )


# Where pydantic's error loc names a union's member, in a position's pattern.
_TAG: Any = object()


def _tagged(
    annotation: object, below: tuple[int | str, ...], *, last: bool
) -> tuple[Any, ...]:
    """``below``, a loc under a field of ``annotation``, as a pattern of pydantic's
    error locs: with ``_TAG`` after each union of several members it goes through, and
    at its end when ``last`` and the node there is one."""
    pattern: list[Any] = []
    node = _strip(annotation)
    for part in below:
        members = _members(node)
        if members is not None:
            if len(members) > 1:
                pattern.append(_TAG)
            shape = "array" if isinstance(part, int) else "object"
            node = next(
                (
                    _strip(m)
                    for m in members
                    if _container(typing.get_origin(_strip(m)) or _strip(m)) == shape
                ),
                Any,
            )
        pattern.append(part)
        args = typing.get_args(node)
        fixed = typing.get_origin(node) is tuple and args and args[-1] is not Ellipsis
        if _container(typing.get_origin(node) or node) == "object":
            node = _strip(args[1]) if len(args) == 2 else Any
        elif fixed and isinstance(part, int):
            node = _strip(args[part]) if part < len(args) else Any
        else:
            node = _strip(args[0]) if args else Any
    members = _members(node)
    if last and members is not None and len(members) > 1:
        pattern.append(_TAG)
    return tuple(pattern)


def _under(loc: tuple[int | str, ...], pattern: tuple[Any, ...]) -> bool:
    """Whether a pydantic error loc is at or below a position's pattern."""
    return len(loc) >= len(pattern) and all(
        p is _TAG or p == part for p, part in zip(pattern, loc, strict=False)
    )


def _model_positions(model: type[BaseModel], data: Any) -> Iterable[_Position]:
    """Each position the mappings in ``data`` reach in ``model``'s fields, at any
    depth, once. Where the models of a union reach one by rules that differ in its
    kind or whether it follows, it is the first that follows, ``mixed``."""
    found: dict[tuple[int | str, ...], list[_Position]] = {}
    for position in _reach(model, data, (), (), ()):
        found.setdefault(position.loc, []).append(position)
    for each in found.values():
        rules = {(p.kind, _follows(_setting(p.info), p.kind)) for p in each}
        following = [p for p in each if _follows(_setting(p.info), p.kind)]
        if len(rules) > 1 and following:
            yield following[0]._replace(mixed=True)
        else:
            yield each[0]


def _with(data: Any, loc: tuple[int | str, ...], value: Any) -> Any:
    """``data`` with ``value`` at ``loc``, copying each mapping and list on the way."""
    if not loc:
        return value
    head, rest = loc[0], loc[1:]
    if isinstance(data, Mapping):
        return {**data, head: _with(data[head], rest, value)}
    items = list(data)
    items[typing.cast(int, head)] = _with(items[typing.cast(int, head)], rest, value)
    return items


def _spot(model: type[BaseModel], layer: _Layer) -> _Layer:
    """A text source's layer with each reference at a following position replaced by
    a marker. On a position that holds only secrets, any scheme is one, to be refused
    unless a connection answers it (CFG-25)."""
    data: Any = layer.data
    for at in _model_positions(model, layer.data):
        if (
            isinstance(at.value, str)
            and _follows(_setting(at.info), at.kind)
            and _is_reference(at.value, at.kind)
        ):
            data = _with(data, at.loc, _Marker(at.value, _source(at.loc, [layer])))
    return layer._replace(data=data)


def _ref_path(loc: tuple[int | str, ...]) -> str:
    """A reference's path, to the index or key below its item (CFG-13)."""
    return f"{loc[0]}{_below(loc[1:])}"


def _secret_type(member: object, secret: type) -> bool:
    stripped = _strip(member)
    return isinstance(stripped, type) and issubclass(stripped, secret)


def _secret_check(
    node: object, metadata: Sequence[Any]
) -> tuple[bool, Callable[[str], None]]:
    """Whether a secret position holds bytes, and the check of the text each read
    gives: its secret member's type, with ``metadata``, refusing as pydantic does but
    never with the text (CFG-28)."""
    # Each member as written, so its own Annotated metadata is kept.
    members = _members(node) or (node,)
    strs = [m for m in members if _secret_type(m, SecretStr)]
    as_bytes = not strs
    member = (
        strs[0] if strs else next(m for m in members if _secret_type(m, SecretBytes))
    )
    annotation = Annotated[member, *metadata] if metadata else member
    adapter = TypeAdapter(annotation)

    def check(text: str) -> None:
        try:
            adapter.validate_python(text.encode() if as_bytes else text)
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_url=False)
            raise ValueError(_message(errors[0])) from None

    return as_bytes, check


class _Resolved(NamedTuple):
    """What resolving a load's markers gives: the data with values in their place,
    each reference resolved, the error lines, the positions a value read once filled
    with their path, reference and source, and the positions that failed, each by its
    pattern of pydantic's error locs, and the positions a value read once filled by
    their keys."""

    data: dict[str, Any]
    refs: tuple[_Ref, ...]
    lines: list[str]
    filled: dict[tuple[Any, ...], tuple[str, str, Source]]
    failed: frozenset[tuple[Any, ...]]
    read: frozenset[tuple[int | str, ...]]


_NO_CONNECTION = "no connection answers this value's prefix; the prefixes are {}"
_MIXED = "the members of its union don't agree whether it follows references"
_COLLECTION_SECRET = "a Secret of a list, tuple, set or dict takes no reference"
_READ_ONCE_KINDS = frozenset({"read-once secret", "read-once union"})


def _strings(
    value: Any, below: tuple[int | str, ...] = ()
) -> Iterable[tuple[tuple[int | str, ...], str]]:
    """Each string inside a collection, at any depth, with its loc below it: a
    mapping's values and a list's, tuple's or set's items."""
    if isinstance(value, Mapping):
        items: Iterable[tuple[int | str, Any]] = value.items()
    elif isinstance(value, (list, tuple, AbstractSet)) and not isinstance(
        value, _Marker
    ):
        items = enumerate(value)
    else:
        return
    for key, item in items:
        if isinstance(item, str):
            yield (*below, key), item
        else:
            yield from _strings(item, (*below, key))


def _secret_of_collection(node: object) -> bool:
    """Whether ``node``, past a ``None``, is a ``Secret[T]`` whose ``T`` is a list,
    tuple, set or dict, which takes no reference (CFG-23)."""
    node = _strip(node)
    for member in _members(node) or (node,):
        member = _strip(member)
        args = typing.get_args(member)
        if typing.get_origin(member) is Secret and args:
            inner = _strip(args[0])
            if _container(typing.get_origin(inner) or inner) is not None:
                return True
    return False


def _least_length(node: object, metadata: Sequence[Any]) -> int:
    """The least length a secret position's constraints admit: the largest
    ``min_length`` in ``metadata`` and its members' own, or 0."""
    pending = list(metadata)
    for member in _members(node) or (node,):
        if typing.get_origin(member) is Annotated:
            pending += typing.get_args(member)[1:]
    least = 0
    while pending:
        meta = pending.pop()
        if isinstance(meta, FieldInfo):
            pending += meta.metadata
        found = getattr(meta, "min_length", None)
        if isinstance(found, int):
            least = max(least, found)
    return least


def _resolve(
    composition: _Composition,
    data: dict[str, Any],
    resolver: Resolver,
    layers: Sequence[_Layer],
) -> _Resolved:
    """Read each marker the merge left (CFG-26, CFG-27). A secret that reads again
    holds a ``_Referenced*``, and one whose prefix isn't ``env://`` or ``file://``
    holds it unread until the server starts (CON-6); any other position takes the
    text, to be validated as if written there. A reference that fails is an error
    line, and its position holds ``None``, whose own errors aren't reported. So does a
    ``Secret[T]`` of a collection holding a reference, whole or inside it (CFG-23),
    with an error line at each one."""
    items = {item.loc: item.path for item in composition.items}
    refs: list[_Ref] = []
    lines: list[str] = []
    filled: dict[tuple[Any, ...], tuple[str, str, Source]] = {}
    failed: set[tuple[Any, ...]] = set()
    read: set[tuple[int | str, ...]] = set()
    for at in list(_model_positions(composition.model, data)):
        if not isinstance(at.value, _Marker):
            if at.kind in _READ_ONCE_KINDS and _follows(_setting(at.info), at.kind):
                inside = [
                    f"  {_ref_path((*at.keyed, *below))} "
                    f"({_source((*at.loc, *below), layers)}): {_COLLECTION_SECRET}"
                    for below, text in _strings(at.value)
                    if text.startswith(PREFIXES)
                ]
                if inside:
                    lines += inside
                    failed.add(at.pattern)
                    data = _with(data, at.loc, None)
            continue
        loc, info = at.loc, at.info
        path, (reference, source) = _ref_path(at.keyed), at.value
        item = next(
            items[at.keyed[:n]]
            for n in range(len(at.keyed), 0, -1)
            if at.keyed[:n] in items
        )
        value: Any = None
        until_start = resolver.prefix_of(reference) is None
        if at.mixed:
            lines.append(f"  {path} ({source}): {_MIXED}")
        elif (
            not until_start
            and at.kind == "read-once secret"
            and _secret_of_collection(at.node)
        ):
            lines.append(f"  {path} ({source}): {_COLLECTION_SECRET}")
        elif until_start and at.kind != "secret":
            # A Secret[T] is read while the config validates (CON-6).
            reason = _NO_CONNECTION.format(
                ", ".join(_userinfo_masked(p) for p in resolver.prefixes)
            )
            lines.append(f"  {path} ({source}): {reason}")
        elif at.kind in _REREAD_KINDS:
            metadata = info.metadata if at.depth == len(loc) else ()
            as_bytes, check = _secret_check(at.node, metadata)
            held = Held(
                reference, path, item, source, resolver.reader(reference), check
            )
            held.optional = _setting(info) == "optional"
            if until_start:
                # Read when the server starts (CON-6); while the load validates,
                # len() gives the least length the type admits, reading nothing.
                held.while_loading = _least_length(at.node, metadata)
            else:
                try:
                    held.read()
                except ConfigError as exc:
                    # One that may be missing holds its reference, to read later
                    # (CFG-28).
                    if not (held.missing and held.optional):
                        lines.append(f"  {exc}")
                        held = None
            if held is not None:
                value = (_ReferencedBytes if as_bytes else _ReferencedStr)(held)
                refs.append(_Ref(path, item, reference, held, until_start))
        else:
            try:
                value = resolver.reader(reference)()
            except _ReadFailed as exc:
                lines.append(f"  {path} ({source}): {_userinfo_masked(exc.args[0])}")
            else:
                filled[at.pattern] = (path, reference, source)
                read.add(at.keyed)
                refs.append(_Ref(path, item, reference, None))
        if value is None:
            failed.add(at.pattern)
        data = _with(data, loc, value)
    return _Resolved(
        data, tuple(refs), lines, filled, frozenset(failed), frozenset(read)
    )


def _held_positions(
    instance: BaseModel, loc: tuple[int | str, ...] = ()
) -> Iterable[tuple[tuple[int | str, ...], object, FieldInfo, Any]]:
    """Each position a validated model holds, at any depth: its loc, its node, its
    field and its value."""
    cls = type(instance)
    for name, info in cls.model_fields.items():
        field = (*loc, _key(cls, name, info))
        value = getattr(instance, name, None)
        for below, node, held in _positions(info.annotation, value, field):
            if _ref_kind(node) is not None:
                yield below, node, info, held
            elif isinstance(held, BaseModel):
                yield from _held_positions(held, below)


_IN_CODE = (
    "a value given in code can't be a reference; write it in the config file, an env "
    "var or a flag"
)


def _references_in_code(
    loaded: Config, layers: Sequence[_Layer], resolved: _Resolved | None
) -> list[str]:
    """A line for each value given in code, made by a ``default_factory`` or held by a
    hook's section that is a reference (CFG-24). The text sources' references are
    resolved by now, and what one read is the value, never a reference again."""
    read = frozenset() if resolved is None else resolved.read
    lines: list[str] = []
    for loc, node, info, value in _held_positions(loaded):
        kind = typing.cast(_RefKind, _ref_kind(node))
        if loc in read or not _follows(_setting(info), kind):
            continue
        text = _text(value)
        if text is not None and _is_reference(text, kind):
            lines.append(f"  {_ref_path(loc)} ({_source(loc, layers)}): {_IN_CODE}")
    return lines


def _validate(
    composition: _Composition,
    data: Mapping[str, Any],
    layers: Sequence[_Layer],
    resolved: _Resolved | None = None,
) -> tuple[Config | None, list[str]]:
    """The composed model validated from ``data``, or the error line of each failure.

    An error at a position a reference filled names the reference's path and the
    reference (CFG-28); one at a position whose reference failed was already said.
    """
    try:
        return composition.model.model_validate(data), []
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
    lines: list[str] = []
    for error in errors:
        loc = tuple(error["loc"])
        if resolved is not None:
            if any(_under(loc, at) for at in resolved.failed):
                continue
            at = next((at for at in resolved.filled if _under(loc, at)), None)
            if at is not None:
                path, reference, source = resolved.filled[at]
                lines.append(
                    f"  {path} ({source}): {_userinfo_masked(reference)}: "
                    f"{_message(error)}"
                )
                continue
        lines.append(
            f"  {_path(loc, composition.model)} ({_source(loc, layers)}): "
            f"{_message(error)}"
        )
    return None, lines


def _load(
    sources: Iterable[Iterable[type[BaseModel]]],
    values: Mapping[str, Any] | BaseModel | Iterable[BaseModel] | None,
    *,
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    hooks: Mapping[str, Callable[[Config], BaseModel]] | None = None,
    commands: AbstractSet[str] = frozenset(),
) -> _Loaded:
    """Compose the sections and load one config.

    Without ``values``, each source goes over the one below: the defaults, then the
    YAML file named by ``--config-file`` or ``CONFIG_FILE``, then each item's env var,
    then each item's flag. Mappings merge key by key at every depth, and anything else
    replaces what is below it whole. A blank value is unset. ``argv=None`` reads no
    flags, as nothing reads ``sys.argv``, and ``environ=None`` reads ``os.environ``.

    ``values`` is a mapping, one section instance, or an iterable of them, given in
    code: it goes over the defaults, and no file, env var or flag is read. Instances
    given are kept as given.

    Each leaf item's path maps, in item order and read-only, to the source its value
    came from. A load that validates builds its boot line, which names each item not at
    its default, its value and its source, with a sensitive item's value as ``***``.
    The load logs nothing: the server logs the line each time serving starts.

    A load error names each path and its source, and a path stops at a sensitive
    field. Pydantic's own texts never carry the input, but a server's own validator
    text is kept as written, so a validator should not put the value in it. The argv
    errors, the decode errors and every validation error are reported together. A
    named file that can't be used stops the load at once, alone.

    A root instance's fields are spread into the mapping and validated again with the
    rest, as are the values of a default model instance a source merges over, so a
    validator that isn't idempotent runs twice on them.

    ``hooks`` maps a built-in's key, ``server``, ``telemetry``, ``delivery``,
    ``logging``, ``redis`` or ``store``, to a callable that
    supplies that section from the server's own config. ``transport`` is the config's
    own item, which no hook supplies. An env var the config no longer reads, which no
    item declares, is a load error naming what replaced it. A hooked key is left out of
    every source: its env vars aren't read, its flags aren't parsed, so passing one is
    an unknown flag, and the entries under it in the file or in ``values`` are dropped.
    It loads at its defaults, so a hooked section's every field needs a default, since
    its own sources aren't read, and its names aren't checked against the server's. Once
    the config validates, the hooks run in built-in order, each given that config, and
    each must return an instance of the class holding the key. Each result is validated
    again as its own class, its errors reported together under ``<key>.<path> (hook)``,
    and then the whole config is validated again with each validated section in place,
    so a root validator sees the hooked values and runs twice. Every leaf under a hooked
    key has the source ``hook``. A hook that raises propagates as it is.

    Raises:
        TypeError: ``values`` isn't a mapping or section instances, ``values`` is
            given with ``argv`` or ``environ``, ``argv`` isn't a sequence of ``str``,
            ``environ`` isn't a mapping, ``hooks`` isn't a mapping of callables, or a
            hook returns something other than an instance of its key's class.
        ValueError: Two instances for one key, a key of ``hooks`` isn't a built-in's,
            or the config doesn't load.
    """
    if values is not None and (argv is not None or environ is not None):
        raise TypeError(_BOTH)
    if argv is not None and (
        isinstance(argv, (str, bytes, bytearray))
        or not isinstance(argv, Sequence)
        or not all(isinstance(token, str) for token in argv)
    ):
        raise TypeError(_BAD_ARGV)
    if environ is not None and not isinstance(environ, Mapping):
        raise TypeError(_BAD_ENVIRON)
    hooks = _check_hook_mapping(hooks)
    hooked = frozenset(hooks)

    composition = _compose(sources, hooked=hooked)
    items = composition.items
    # The items whose names are read: one list for the env vars and the flags, so the
    # flags' indexes are into it.
    read = tuple(item for item in items if not _is_hooked(item, hooked))
    lines: list[str] = []
    layers: list[_Layer] = []
    if values is not None:
        code = _Layer("code", _given(composition, values), (((), None),))
        layers.append(_without(code, hooked))
    else:
        environ = os.environ if environ is None else environ
        flags: dict[int, str] = {}
        path: str | None = None
        failed = False
        if argv is not None:
            flags, path, lines, failed = _read_argv(read, argv, commands)
        if not failed:
            if _blank(path):
                path = environ.get(_RESERVED["env"])
            if not _blank(path):
                file, trouble = _read_file(path)
                if trouble is not None:
                    raise ConfigError("the config did not load:\n" + trouble)
                layers.append(_without(file, hooked))
        env, env_errors = _read_env(read, environ)
        arg, arg_errors = _named_layer(
            "arg",
            (
                (index, read[index], read[index].arg, raw)
                for index, raw in sorted(flags.items())
            ),
        )
        lines += env_errors + _removed_env(read, environ) + arg_errors
        layers += [layer for layer in (env, arg) if layer.names]
        layers = [_spot(composition.model, layer) for layer in layers]

    layers, shape_errors = _check_shapes(items, layers)
    lines += shape_errors
    data: dict[str, Any] = {}
    for layer in layers:
        data = _merge(data, layer.data)
    data = _over_defaults(composition.model, data)
    resolver = Resolver(os.environ if environ is None else environ, Path.cwd())
    resolved: _Resolved | None = None
    if values is None:
        resolved = _resolve(composition, data, resolver, layers)
        data = resolved.data
        lines += resolved.lines
    # Built outside an ``except``, so no original error is on a chain.
    loaded, errors = _validate(composition, data, layers, resolved)
    lines += errors
    if not lines and hooks:
        assert loaded is not None
        validated, lines = _run_hooks(composition, hooks, loaded)
        if not lines:
            layers.append(
                _Layer("hook", validated, tuple(((key,), None) for key in validated))
            )
            loaded, lines = _validate(
                composition, {**data, **validated}, layers, resolved
            )
    if not lines:
        assert loaded is not None
        lines = _references_in_code(loaded, layers, resolved)
    if resolved is not None:
        # The load has validated: from here on len() reads (CFG-27).
        for ref in resolved.refs:
            if ref.held is not None:
                ref.held.while_loading = None
    if lines:
        raise ConfigError("the config did not load:\n" + "\n".join(lines))
    assert loaded is not None

    provided: dict[type, object] = {Config: loaded}
    for key, cls in composition.held.items():
        value = loaded if key is None else getattr(loaded, key)
        for each in (cls, *composition.replaced.get(key, ())):
            provided[each] = value
    leaves = [item for item in items if item.leaf]
    record = types.MappingProxyType(
        {item.path: _source(item.loc, layers) for item in leaves}
    )
    return _Loaded(
        loaded,
        provided,
        record,
        _boot_line(leaves, loaded, record),
        lambda: _schema_of(composition, hooked),
        _references(() if resolved is None else resolved.refs),
        resolver,
    )


class LoadedConfig:
    """A server's loaded config, as ``load_config()`` returns it.

    Made by ``load_config()`` or ``Cli``, never by a server, and passed to
    ``QuickMCP(name, loaded=...)``. ``config`` is the validated config and ``sources``
    says where each of its values came from, by dotted path. Both are read-only. It
    builds one server: a second ``QuickMCP(loaded=...)`` given the same one raises
    ``TypeError``, as the two would share its component instances.
    """

    __slots__ = ("_built", "_components", "_loaded")

    def __init__(self, loaded: _Loaded, components: tuple[Component, ...]) -> None:
        self._loaded = loaded
        self._components = components
        self._built = False

    def _claim(self) -> None:
        """Marks this load as building a server, or raises if it already built one."""
        if self._built:
            raise TypeError(
                "loaded= builds one server, and this one already built a server: "
                "call load_config() again for another"
            )
        self._built = True

    @property
    def config(self) -> Config:
        """The loaded config: the root, with each section under its key."""
        return self._loaded.config

    @property
    def sources(self) -> Mapping[str, Source]:
        """Where each value came from, by dotted path. Read-only."""
        return self._loaded.sources

    @property
    def references(self) -> Mapping[str, str]:
        """Each reference as written, by its path below its item, in item order:
        read-only, and empty when the config holds none (CFG-29)."""
        return self._loaded.references.record


def load_config(
    *,
    sections: Iterable[type[BaseModel]] = (),
    components: Iterable[Component] = (),
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | BaseModel | Iterable[BaseModel] | None = None,
    hooks: Mapping[str, Callable[[Config], BaseModel]] | None = None,
) -> LoadedConfig:
    """Loads a server's config before the server is built.

    Loads as ``QuickMCP(...)`` does with the same arguments, the built-in sections
    included, and raises what it raises, with the same text. It logs nothing and
    imports no FastMCP. Its result goes to ``QuickMCP(name, loaded=...)``, which
    reads no source again. Two ``HealthComponent`` instances in ``components=`` are a
    ``ValueError``.
    """
    checked = _checked_components(components)
    loaded = _load(
        [[c.section for c in checked if c.section is not None], sections],
        config,
        argv=argv,
        environ=environ,
        hooks=hooks,
    )
    return LoadedConfig(loaded, checked)


def _checked_components(components: Iterable[Component]) -> tuple[Component, ...]:
    """The components, checked, with at most one ``HealthComponent`` among them."""
    checked = _components(components)
    if checked:
        # Imported only here: the probes need anyio, which a bare load must not load.
        from .health import HealthComponent

        held = sum(isinstance(c, HealthComponent) for c in checked)
        if held > 1:
            raise ValueError(
                f"components= holds {held} HealthComponent instances: pass one, "
                "which takes the health built-in's place"
            )
    return checked


# Schema keywords whose value maps a name to a schema, so a name there is data.
_NAME_MAPS = frozenset({"properties", "$defs", "definitions", "patternProperties"})
# Keywords whose value is data, not a schema: nothing in it is a keyword.
_DATA = frozenset({"default", "examples", "enum", "const"})


def _holds_object(value: object) -> bool:
    """Whether a JSON value is, or holds anywhere inside it, an object."""
    if isinstance(value, dict):
        return True
    return isinstance(value, list) and any(_holds_object(item) for item in value)


def _reaches_model(node: object, *, names: bool = False) -> bool:
    """Whether a schema, below its data, refers to another schema through a ``$ref``."""
    if isinstance(node, list):
        return any(_reaches_model(item) for item in node)
    if not isinstance(node, dict):
        return False
    if not names and "$ref" in node:
        return True
    return any(
        _reaches_model(value, names=not names and key in _NAME_MAPS)
        for key, value in node.items()
        if names or key not in _DATA
    )


def _scrub(node: object, *, names: bool = False) -> None:
    """Remove, in place, every default that could print a secret.

    That is the default of a sensitive field, with its examples, and any default that
    holds a JSON object or sits on a field whose type is a model, since a model instance
    written as a default may carry a sensitive item, and a serializer may write it as
    anything. ``names`` marks a map from names to schemas, whose keys aren't keywords.
    """
    if isinstance(node, list):
        for item in node:
            _scrub(item)
    elif isinstance(node, dict):
        if not names:
            if node.get("sensitive") is True:
                node.pop("default", None)
                node.pop("examples", None)
            elif "default" in node and (
                _holds_object(node["default"]) or _reaches_model(node)
            ):
                del node["default"]
        for key, value in node.items():
            if names or key not in _DATA:
                _scrub(value, names=not names and key in _NAME_MAPS)


class _Schema(GenerateJsonSchema):
    """Pydantic's schema, with ``"sensitive": true`` on every field of a secret type.

    Pydantic marks ``SecretStr`` and ``SecretBytes`` as ``writeOnly``, but not
    ``Secret[T]``, so the mark is written from each model's fields rather than read from
    pydantic's output. ``references`` is written the same way, on each field with a
    position that follows them (CFG-15). ``_scrub`` then drops every marked property's
    default and examples. The properties of each class in ``unread`` lose their
    ``env`` and ``arg``, which a hooked section's items don't read.
    """

    unread: typing.ClassVar[frozenset[type]] = frozenset()

    def model_schema(self, schema: Any) -> Any:
        json_schema = super().model_schema(schema)
        cls = schema["cls"]
        properties = json_schema.get("properties")
        if not isinstance(properties, dict):
            return json_schema
        for name in _sensitive_fields(cls):
            prop = properties.get(_schema_key(name, cls.model_fields[name]))
            if isinstance(prop, dict):
                prop["sensitive"] = True
        for name, info in cls.model_fields.items():
            prop = properties.get(_schema_key(name, info))
            if isinstance(prop, dict):
                prop.pop("references", None)
                follows = _field_follows(info)
                if follows:
                    prop["references"] = follows
        if cls in self.unread:
            for prop in properties.values():
                if isinstance(prop, dict):
                    prop.pop("env", None)
                    prop.pop("arg", None)
        return json_schema


def _reached(classes: Iterable[type[BaseModel]]) -> set[type[BaseModel]]:
    """The classes and every model their fields reach, at any depth."""
    queue = list(classes)
    seen = set(queue)
    while queue:
        cls = queue.pop()
        for info in cls.model_fields.values():
            for model in _models_in(info.annotation):
                if issubclass(model, BaseModel) and model not in seen:
                    seen.add(model)
                    queue.append(model)
    return seen


def _unread(composition: _Composition, hooked: AbstractSet[str]) -> frozenset[type]:
    """The models reached only through the hooked sections, whose names aren't read.

    A model a section that isn't hooked reaches too keeps its names, which are read
    there: the schema has one definition per class.
    """
    held = composition.held
    under = _reached(held[key] for key in hooked)
    read = _reached(cls for key, cls in held.items() if key not in hooked)
    return frozenset(under - read)


_BAD_HOOKED = "hooked= takes an iterable of built-in keys, such as ['server']"


def config_schema(
    *sections: type[BaseModel], hooked: Iterable[str] = ()
) -> dict[str, Any]:
    """The JSON Schema of the config that ``sections`` compose, without a server.

    The built-in sections are composed first and every registration rule applies, so a
    bad section raises what ``QuickMCP(sections=...)`` would. ``Field(doc=)`` appears as
    ``description``, ``env`` and ``arg`` as written, every field of a secret type as
    ``sensitive: true``, and a section that forbids unknown keys as
    ``additionalProperties: false``. The default of a sensitive field is left out, and
    so is any default that is a JSON object or sits on a model-typed field, which could
    hold one.

    ``hooked`` names the built-ins a server supplies through ``hooks=``, and composes as
    that server does: those sections stay in the schema, but their properties, at any
    depth, have no ``env`` or ``arg``, which aren't read, and their names aren't checked
    against the others. A model that a section not hooked reaches too keeps its names.

    Raises:
        TypeError: A section isn't a marked, strict pydantic model, an item's name or
            ``sensitive=True`` can't be used, or ``hooked`` isn't an iterable of keys.
        ValueError: Two sections claim one key, a key clashes with the root, two items
            declare one name, or a key of ``hooked`` isn't a built-in's.
    """
    if isinstance(hooked, (str, bytes)) or not isinstance(hooked, Iterable):
        raise TypeError(_BAD_HOOKED)
    keys = _check_hooks(hooked, "hooked=")
    return _schema_of(_compose([sections], hooked=keys), keys)


_SCHEMA_LINE = {
    "type": "string",
    "description": "The URL of this schema, for an editor.",
}


def _schema_of(composition: _Composition, hooked: AbstractSet[str]) -> dict[str, Any]:
    """The JSON Schema of ``composition``, a new dict each call."""
    generator = type(
        "_HookedSchema", (_Schema,), {"unread": _unread(composition, hooked)}
    )
    with warnings.catch_warnings():
        # Pydantic's warning about a default it can't write prints the default, and
        # the scrub leaves every such default out of the schema anyway.
        warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
        schema = composition.model.model_json_schema(schema_generator=generator)
    _scrub(schema)
    # OAS-13: a file may carry the URL of this schema, so the root declares it, first.
    props = schema.get("properties", {})
    schema["properties"] = {"$schema": dict(_SCHEMA_LINE), **props}
    return schema
