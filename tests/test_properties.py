"""Tests de propriétés (Hypothesis) pour les couches critiques de gaea-mcp."""

from __future__ import annotations

import math
import uuid

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.params import ParamInfo, coerce
from gaea_mcp.core.sandbox import BAD_NAME, clean_name, clean_run_name, split_version
from gaea_mcp.core.serializer import loads_raw


@settings(max_examples=200)
@given(st.text(max_size=120))
def test_clean_name_invariants(raw: str) -> None:
    try:
        cleaned = clean_name(raw)
    except GaeaError as err:
        assert err.code == "bad_name"
        return
    assert 1 <= len(cleaned) <= 80
    assert not (BAD_NAME & set(cleaned))
    assert cleaned.strip(". ") != ""


@settings(max_examples=200)
@given(st.text(max_size=120))
def test_clean_run_name_never_fails_and_is_safe(raw: str) -> None:
    cleaned = clean_run_name(raw)
    assert 1 <= len(cleaned) <= 80
    assert not (BAD_NAME & set(cleaned))


@settings(max_examples=200)
@given(
    st.from_regex(r"[A-Za-z][A-Za-z0-9_-]{0,20}", fullmatch=True).filter(
        lambda s: split_version(s)[1] == 0
    ),
    st.integers(min_value=1, max_value=9999),
)
def test_split_version_roundtrip(base: str, ver: int) -> None:
    stem = f"{base}_v{ver:03d}"
    got_base, got_ver = split_version(stem)
    assert got_base == base
    assert got_ver == ver


@settings(max_examples=200)
@given(st.integers(min_value=-(2**31), max_value=2**31 - 1))
def test_coerce_int_valid(val: int) -> None:
    info = ParamInfo("Seed", True, "int")
    assert coerce(info, val, "Test") == val


@settings(max_examples=100)
@given(
    st.one_of(
        st.integers(max_value=-(2**31) - 1),
        st.integers(min_value=2**31),
        st.booleans(),
        st.text(),
    )
)
def test_coerce_int_rejects_invalid(val: object) -> None:
    info = ParamInfo("Seed", True, "int")
    with pytest.raises(GaeaError) as exc:
        coerce(info, val, "Test")
    assert exc.value.code == "bad_value"


@settings(max_examples=200)
@given(
    st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_coerce_color_valid(r: float, g: float, b: float) -> None:
    info = ParamInfo("Tint", True, "color")
    res = coerce(info, [r, g, b], "Test")
    assert set(res.keys()) == {"R", "G", "B"}
    assert all(0.0 <= v <= 1.0 and math.isfinite(v) for v in res.values())


@settings(max_examples=100)
@given(st.uuids())
def test_coerce_guid_lowercases(uid: uuid.UUID) -> None:
    info = ParamInfo("LibraryItem", True, "guid")
    assert coerce(info, str(uid).upper(), "Colorize") == str(uid).lower()


@settings(max_examples=200)
@given(st.text(max_size=200))
def test_loads_raw_fuzz_only_raises_gaea_error(raw: str) -> None:
    try:
        doc = loads_raw(raw)
    except GaeaError:
        return
    assert isinstance(doc, dict)
