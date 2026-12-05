"""Content reuse must preserve parser behavior and independent returned graphs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Iterator

import pytest
import yaml

from aiflow import document_parsing as parsing


@pytest.fixture(autouse=True)
def empty_cache() -> Iterator[None]:
    with parsing._LOCK:
        parsing._CACHE.clear()
    yield
    with parsing._LOCK:
        parsing._CACHE.clear()


def test_independence_cycles_types_and_cache_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "first: &value {items: [original]}\nsecond: *value\n"
    f, s = parsing.load_yaml_text(text), parsing.load_yaml_text(text)
    assert f["first"] is f["second"] and s["first"] is s["second"] and f["first"] is not s["first"]
    f["first"]["items"].append("changed")
    s["second"]["items"].clear()
    assert parsing.load_yaml_text(text)["first"]["items"] == ["original"]

    parsing.load_yaml_text("key: [original]")["key"].append("changed")
    assert "key: [original]" in parsing._CACHE and parsing.load_yaml_text("key: [original]") == {
        "key": ["original"]
    }

    dt_text = "date: 2026-09-30\ntime: 2026-09-30T10:00:00Z\n"
    for _ in range(2):
        val = parsing.load_yaml_text(dt_text)
        assert (
            type(val["date"]) is date
            and type(val["time"]) is datetime
            and val == yaml.safe_load(dt_text)
        )

    l1, l2 = parsing.load_yaml_text("&loop [*loop]"), parsing.load_yaml_text("&loop [*loop]")
    assert l1[0] is l1 and l2[0] is l2 and l1 is not l2

    errs = []
    for _ in range(2):
        with pytest.raises(yaml.YAMLError) as c:
            parsing.load_yaml_text("items: [")
        errs.append(str(c.value))
    assert errs[0] == errs[1] and "items: [" not in parsing._CACHE

    limit = parsing._MAX_TEXT_CHARACTERS
    assert parsing.load_yaml_text("x" * limit) == "x" * limit and ("x" * limit) in parsing._CACHE
    assert (
        parsing.load_yaml_text("x" * (limit + 1)) == "x" * (limit + 1)
        and ("x" * (limit + 1)) not in parsing._CACHE
    )
    parsing._CACHE.clear()
    for i in range(parsing._MAX_ENTRIES):
        parsing.load_yaml_text(f"value: {i}")
    parsing.load_yaml_text("value: 0")
    parsing.load_yaml_text("value: 64")
    assert (
        len(parsing._CACHE) == parsing._MAX_ENTRIES
        and "value: 0" in parsing._CACHE
        and "value: 1" not in parsing._CACHE
    )

    parsing.load_yaml_text("hit: [original]")
    with monkeypatch.context() as mp:
        mp.setattr(
            yaml, "safe_load", lambda _t: (_ for _ in ()).throw(AssertionError("cache miss"))
        )
        assert parsing.load_yaml_text("hit: [original]") == {"hit": ["original"]}

    with ThreadPoolExecutor(max_workers=4) as pool:
        vals = list(pool.map(parsing.load_yaml_text, ["p: [original]"] * 24))
    for i, v in enumerate(vals):
        v["p"].append(i)
    assert [v["p"] for v in vals] == [
        ["original", i] for i in range(24)
    ] and parsing.load_yaml_text("p: [original]") == {"p": ["original"]}


@pytest.mark.parametrize(
    "text",
    [
        "null",
        "false",
        "42",
        "3.5",
        "!!binary aGVsbG8=",
        "!!set {a: null}",
        "[" * 66 + "0" + "]" * 66,
        "x: &a []\ny: [" + ",".join(["*a"] * 4100) + "]",
    ],
)
def test_scalars_and_deep_wide_graphs_match_fresh_parsing(text: str) -> None:
    first, second = parsing.load_yaml_text(text), parsing.load_yaml_text(text)
    assert first == second == yaml.safe_load(text)
    if isinstance(first, (dict, list, set)):
        assert first is not second
