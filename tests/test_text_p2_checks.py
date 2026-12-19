# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Checking the format of columns, and saved text tool settings."""

import pytest

from dirhive.textmerge import format_check

import test_texttools
from test_texttools import _job

box = test_texttools.box  # the same fixtures
client = test_texttools.client


@pytest.mark.parametrize("fmt, good, bad", [
    ("email", ["a.b+c@x-y.com", "Z@sub.domain.cn"], ["a@b", "a b@x.com", "@x.com", "a@x.c0m"]),
    ("phone", ["+86 138 0013 8000", "(010) 1234-5678", "1234567"], ["123456", "12345678901234567", "abc1234567"]),
    ("mobile_cn", ["13800138000", "+86 13800138000"], ["12800138000", "1380013800"]),
    ("integer", ["42", "-7", "+0"], ["4.2", "1e3", ""]),
    ("number", ["4.2", "-.5", "1e3"], ["1,000", "x"]),
    ("url", ["https://a.com/x?y=1", "http://b.cn"], ["ftp://a.com", "https://localhost", "a.com"]),
    ("ipv4", ["10.0.0.1", "255.255.255.255"], ["256.1.1.1", "1.2.3", "01.2.3.4.5"]),
    ("date", ["2026-12-19", "2024/2/29"], ["2026-02-30", "2025-02-29", "19-12-2026"]),
    ("hex", ["0xDEADbeef", "00ff"], ["0xg1"]),
    ("letters_digits", ["abc123"], ["abc-123", "密码"]),
])
def test_formats(fmt, good, bad):
    passes = format_check({"format": fmt})
    assert all(passes(v) for v in good), [v for v in good if not passes(v)]
    assert not any(passes(v) for v in bad), [v for v in bad if passes(v)]


def test_columns_and_keeping_the_invalid():
    passes = format_check({"format": "email", "separator": ":", "fields": "1"})
    assert passes("a@x.com:pw") and passes(" a@x.com :pw") and not passes("nope:pw") and not passes("::")
    both = format_check({"format": "integer", "separator": ",", "fields": "2-3"})
    assert both("x,1,2") and not both("x,1,y") and not both("x,1")
    bad = format_check({"format": "email", "separator": ":", "fields": "1", "keep": "invalid"})
    assert bad("nope:pw") and not bad("a@x.com:pw")
    rx = format_check({"format": "regex", "pattern": r"[a-z]{3}\d+"})
    assert rx("abc12") and not rx("abc12x")


def test_merge_with_a_check(client, db, settings, box):
    c, loc = client
    (box / "mixed.txt").write_text("a@x.com:1\nbroken:2\nb@y.cn:3\n:4\n")
    spec = {"format": "email", "separator": ":", "fields": "1"}
    job = _job(c, db, settings, loc, "merge", paths=["mixed.txt"], name="good.txt", check=spec)
    assert job["state"] == "succeeded", job
    assert (box / "good.txt").read_text().splitlines() == ["a@x.com:1", "b@y.cn:3"]
    assert job["result"]["invalid"] == 2
    job = _job(c, db, settings, loc, "merge", paths=["mixed.txt"], name="bad.txt", check={**spec, "keep": "invalid"})
    assert (box / "bad.txt").read_text().splitlines() == ["broken:2", ":4"]
    r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["mixed.txt"], "name": "x.txt",
                                                         "check": {"format": "regex", "pattern": "("}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_steps"
    r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["mixed.txt"], "name": "x.txt",
                                                         "check": {"format": "zip"}})
    assert r.status_code == 422


def test_saved_settings(client, db):
    c, _loc = client
    r = c.put("/api/text-presets", json={"tool": "merge", "name": " 邮箱去重 ", "values": {"dedupe": True}})
    assert r.status_code == 201 and r.json()["name"] == "邮箱去重"
    first = r.json()["id"]
    r = c.put("/api/text-presets", json={"tool": "merge", "name": "邮箱去重", "values": {"dedupe": False}})
    assert r.status_code == 200 and r.json()["id"] == first and r.json()["values"] == {"dedupe": False}
    c.put("/api/text-presets", json={"tool": "stats", "name": "域名", "values": {"group": "domain"}})
    items = c.get("/api/text-presets", params={"tool": "merge"}).json()["items"]
    assert [i["name"] for i in items] == ["邮箱去重"]
    assert len(c.get("/api/text-presets").json()["items"]) == 2
    assert c.put("/api/text-presets", json={"tool": "merge", "name": "big",
                                            "values": {"x": "a" * 30_000}}).status_code == 413
    assert c.put("/api/text-presets", json={"tool": "merge", "name": "  "}).status_code == 400
    assert c.delete(f"/api/text-presets/{first}").status_code == 204
    assert c.delete(f"/api/text-presets/{first}").status_code == 404
    # Another user's settings are not seen, nor can they be removed.
    from conftest import add_user

    from dirhive.models import TextPreset

    other = add_user(db, "other")
    with db.sessions() as s:
        row = TextPreset(user_id=other, tool="merge", name="theirs", values={})
        s.add(row)
        s.commit()
        theirs = row.id
    assert c.delete(f"/api/text-presets/{theirs}").status_code == 404
    assert all(i["name"] != "theirs" for i in c.get("/api/text-presets").json()["items"])
