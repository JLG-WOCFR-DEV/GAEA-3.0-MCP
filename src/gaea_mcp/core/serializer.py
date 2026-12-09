"""Read and write Gaea ``.terrain`` files (Newtonsoft-style JSON with ``$id`` / ``$ref``).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Facts this module relies on, checked on all 59 examples and the author's captures:
- UTF-8 without BOM, CRLF line ends, 2-space indent, no newline after the final ``}``.
- Every JSON object starts with ``"$id"``; ids are the strings "1", "2", … in document order.
- ``"$type"``, when present, is the second key. A reference is exactly ``{"$ref": "<id>"}`` and
  always points back to an object that started earlier in the document.
- Every JSON array is the ``$values`` of an object; there are no bare arrays.
- One shipped example has a trailing comma, so the reader tolerates those.

In memory a document is plain ``dict`` / ``list`` data: ``$id`` is dropped, each ``$ref`` is replaced
by the object it names (so the graph has shared objects and cycles, e.g. port ``Parent`` → node), and
``$type``, ``$values`` and every other key stay verbatim and in order. Floats keep their source text.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import struct
import uuid
from pathlib import Path
from typing import Any

from ..config import Config, get_config
from .errors import GaeaError

log = logging.getLogger("gaea_mcp.serializer")

NEWLINE = "\r\n"
INDENT = "  "
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")
_VERSION_SUFFIX = re.compile(r"_v(\d{3,})$")
# Newtonsoft escapes these three in addition to what json.dumps(ensure_ascii=False) escapes.
_EXTRA_ESCAPES = {"\u0085": "\\u0085", " ": "\\u2028", " ": "\\u2029"}


class RawFloat(float):
    """A float that remembers the exact text it was read from, so it is written back unchanged."""

    __slots__ = ("raw",)

    def __new__(cls, raw: str) -> RawFloat:
        self = super().__new__(cls, raw)
        self.raw = raw
        return self

    def __copy__(self) -> RawFloat:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> RawFloat:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (RawFloat, (self.raw,))


# -- reading ---------------------------------------------------------------------------------------


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        keys = [k for k, _ in pairs]
        dup = sorted({k for k in keys if keys.count(k) > 1})
        raise GaeaError(
            "duplicate_key", f"Duplicate JSON key(s) {dup}", "the file is damaged; restore a version"
        )
    return obj


def loads_raw(text: str, source: str = "<text>") -> dict[str, Any]:
    """Parse terrain text into raw JSON data (``$id`` / ``$ref`` still in place)."""
    text = text.removeprefix("﻿")
    try:
        doc = json.loads(text, object_pairs_hook=_pairs, parse_float=RawFloat)
    except json.JSONDecodeError as first:
        try:
            doc = json.loads(_TRAILING_COMMA.sub(r"\1", text), object_pairs_hook=_pairs, parse_float=RawFloat)
        except json.JSONDecodeError:
            raise GaeaError(
                "bad_json", f"{source}: {first.msg} at line {first.lineno}", "restore an earlier version"
            ) from first
        log.warning("%s: trailing comma(s) removed while reading", source)
    if not isinstance(doc, dict):
        raise GaeaError("bad_terrain", f"{source}: top level is not an object", "not a .terrain file")
    return doc


def resolve(raw: dict[str, Any], source: str = "<text>") -> dict[str, Any]:
    """Turn raw JSON into a shared-object graph, in place: drop ``$id``, replace ``$ref``."""
    by_id: dict[str, dict[str, Any]] = {}

    def collect(obj: Any) -> None:
        if isinstance(obj, dict):
            if "$id" in obj:
                ident = obj.pop("$id")
                if ident in by_id:
                    raise GaeaError(
                        "duplicate_id", f"{source}: $id {ident!r} is used twice", "file is damaged"
                    )
                by_id[ident] = obj
            for value in obj.values():
                collect(value)
        elif isinstance(obj, list):
            for value in obj:
                collect(value)

    def target(obj: Any) -> Any:
        if isinstance(obj, dict) and "$ref" in obj:
            if len(obj) != 1 or obj["$ref"] not in by_id:
                raise GaeaError(
                    "dangling_ref", f"{source}: $ref {obj['$ref']!r} has no target", "file is damaged"
                )
            return by_id[obj["$ref"]]
        return None

    def link(obj: Any) -> None:
        items = obj.items() if isinstance(obj, dict) else enumerate(obj)
        for key, value in list(items):
            if not isinstance(value, dict | list):
                continue
            found = target(value)
            if found is not None:
                obj[key] = found
            else:
                link(value)

    collect(raw)
    link(raw)
    return raw


def read_terrain(path: str | Path) -> dict[str, Any]:
    """Read a ``.terrain`` file into a shared-object graph (see module docstring)."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise GaeaError(
            "read_failed", f"Cannot read {path}: {exc.strerror or exc}", "check the path"
        ) from exc
    return resolve(loads_raw(text, path.name), path.name)


# -- writing ---------------------------------------------------------------------------------------


def format_float(value: float) -> str:
    """A float as Newtonsoft writes it: always a decimal point or an exponent (``1.0``, ``1E-05``)."""
    if isinstance(value, RawFloat):
        return value.raw
    if not math.isfinite(value):
        raise GaeaError("bad_number", f"{value!r} cannot be stored in a .terrain file", "use a finite number")
    text = repr(float(value))
    if "e" in text:
        mantissa, exponent = text.split("e")
        sign, digits = exponent[0], exponent[1:]
        return f"{mantissa.removesuffix('.0')}E{sign}{digits.zfill(2)}"
    return text


def f32(value: float) -> float:
    """``value`` as Gaea stores numbers: a 32-bit float, written with the fewest digits that give it back.

    Gaea's floats are single precision (``26230.334``, ``0.79740614``: never more than 9 digits), so a
    computed double such as ``26182.832000000002`` has to be shortened before it is written.
    """
    single = struct.unpack("f", struct.pack("f", value))[0]
    for digits in range(1, 10):
        short = float(f"{single:.{digits}g}")
        if struct.unpack("f", struct.pack("f", short))[0] == single:
            return short
    return single


def _string(value: str) -> str:
    text = json.dumps(value, ensure_ascii=False)
    for char, escape in _EXTRA_ESCAPES.items():
        if char in text:
            text = text.replace(char, escape)
    return text


def dumps(doc: dict[str, Any]) -> str:
    """Serialise a document graph to terrain text: ``$id`` first, ``$type`` second, repeats as ``$ref``."""
    ids: dict[int, int] = {}
    out: list[str] = []

    def scalar(value: Any, where: str) -> str:
        if value is None:
            return "null"
        if value is True:
            return "true"
        if value is False:
            return "false"
        if isinstance(value, float):
            return format_float(value)
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return _string(value)
        raise GaeaError("bad_value", f"{type(value).__name__} at {where} cannot be written", "use JSON types")

    def emit(value: Any, depth: int, where: str) -> None:
        pad = INDENT * (depth + 1)
        if isinstance(value, dict):
            seen = ids.get(id(value))
            if seen is not None:
                out.append(f'{{{NEWLINE}{pad}"$ref": "{seen}"{NEWLINE}{INDENT * depth}}}')
                return
            ids[id(value)] = number = len(ids) + 1
            out.append(f'{{{NEWLINE}{pad}"$id": "{number}"')
            keys = list(value)
            if "$type" in value:
                keys.remove("$type")
                keys.insert(0, "$type")
            for key in keys:
                if not isinstance(key, str) or key in ("$id", "$ref"):
                    raise GaeaError("bad_key", f"Key {key!r} at {where} cannot be written", "internal error")
                out.append(f",{NEWLINE}{pad}{_string(key)}: ")
                emit(value[key], depth + 1, f"{where}/{key}")
            out.append(f"{NEWLINE}{INDENT * depth}}}")
        elif isinstance(value, list | tuple):
            if not value:
                out.append("[]")
                return
            out.append("[")
            for index, item in enumerate(value):
                out.append(f"{',' if index else ''}{NEWLINE}{pad}")
                emit(item, depth + 1, f"{where}[{index}]")
            out.append(f"{NEWLINE}{INDENT * depth}]")
        else:
            out.append(scalar(value, where))

    if not isinstance(doc, dict):
        raise GaeaError("bad_terrain", "A terrain document must be an object", "internal error")
    emit(doc, 0, "")
    return "".join(out)


def check_text(text: str) -> int:
    """Check terrain text the way a strict reader sees it; returns the number of objects.

    Strict JSON, ``$id`` values exactly "1"…"N" in document order, every ``$ref`` pointing backwards.
    """
    count = 0

    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        return dict(pairs)

    raw = json.loads(text, object_pairs_hook=hook)

    def walk(obj: Any) -> None:
        nonlocal count
        if isinstance(obj, dict):
            if "$ref" in obj:
                ref = obj["$ref"]
                if len(obj) != 1 or not (isinstance(ref, str) and ref.isdigit() and 1 <= int(ref) <= count):
                    raise GaeaError("dangling_ref", f"$ref {ref!r} has no earlier target", "internal error")
                return
            count += 1
            if next(iter(obj), None) != "$id" or obj["$id"] != str(count):
                raise GaeaError("bad_id", f"Object {count} has no matching $id", "internal error")
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(raw)
    return count


def versioned_path(folder: str | Path, name: str) -> Path:
    """Next free ``<name>_vNNN.terrain`` in ``folder`` (``name_v001.terrain`` for a new name)."""
    folder = Path(folder)
    stem = _VERSION_SUFFIX.sub("", name.strip().removesuffix(".terrain"))
    if not stem.strip(". ") or any(c in stem for c in '<>:"/\\|?*'):
        raise GaeaError("bad_name", f"{name!r} is not a usable file name", "use letters, digits, - and _")
    used = [
        int(m.group(1))
        for p in folder.glob(f"{glob_escape(stem)}_v*.terrain")
        if (m := _VERSION_SUFFIX.search(p.stem)) and p.stem[: m.start()].lower() == stem.lower()
    ]
    return folder / f"{stem}_v{max(used, default=0) + 1:03d}.terrain"


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def _check_target(path: Path, cfg: Config) -> None:
    if path.suffix.lower() != ".terrain":
        raise GaeaError("bad_path", f"{path.name} does not end in .terrain", "use a .terrain file name")
    if not path.is_absolute():
        raise GaeaError("bad_path", f"{path} is not a full path", "pass a full path")
    if cfg.is_protected(path):
        raise GaeaError(
            "path_read_only",
            f"{path.parent} is never written (the Gaea install and the gaea-mcp code folder are read-only)",
            "save into the sandbox (omit save_to) or another folder",
        )


def write_terrain(
    doc: dict[str, Any], path: str | Path, overwrite: bool = False, cfg: Config | None = None
) -> Path:
    """Write ``doc`` to ``path``. Refuses an existing file unless ``overwrite`` is true.

    The text is checked before anything touches the disk, then written to a temp file in the same
    folder and moved into place, so a failed save never leaves a half-written terrain.
    """
    cfg = cfg or get_config()
    path = Path(path)
    _check_target(path, cfg)
    if path.exists() and not overwrite:
        raise GaeaError(
            "file_exists", f"{path.name} already exists", "save a new version, or pass overwrite=true"
        )
    text = dumps(doc)
    check_text(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_bytes(text.encode("utf-8"))
        if overwrite:
            os.replace(temp, path)
        else:
            os.rename(temp, path)  # on Windows this fails if the target appeared meanwhile
    except FileExistsError as exc:
        raise GaeaError("file_exists", f"{path.name} already exists", "save a new version") from exc
    except OSError as exc:
        raise GaeaError(
            "write_failed", f"Cannot write {path}: {exc.strerror or exc}", "check the folder"
        ) from exc
    finally:
        temp.unlink(missing_ok=True)
    log.info("wrote %s (%d bytes)", path, len(text.encode("utf-8")))
    return path


def write_version(doc: dict[str, Any], folder: str | Path, name: str, cfg: Config | None = None) -> Path:
    """Write ``doc`` as the next ``<name>_vNNN.terrain`` in ``folder``; never overwrites."""
    return write_terrain(doc, versioned_path(folder, name), overwrite=False, cfg=cfg)
