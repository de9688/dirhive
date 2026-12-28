# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Large merges, comparisons, joins, additions to a master file and counts with helper
processes give the same files and results as one process does."""

import codecs
import dataclasses
import errno
import os
import random
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from dirhive import textmerge, textparallel
from dirhive.api import create_app
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user


def _lines(rng: random.Random, n: int) -> list[str]:
    words = ["apple", "Apple", " apple ", "banana", "香蕉", "cherry", "", "a@b.com", "x@y.org", "12", "3.5",
             "-7", "10", "a|b|c", "a|B|c", "q|b|z", "1|2", "date 2026-12-19", "http://x.com/a", "zz"]
    out = []
    for _ in range(n):
        w = rng.choice(words)
        if rng.random() < 0.3:
            w = f"{w}{rng.randrange(50)}"
        if rng.random() < 0.1:
            w = f"{rng.randrange(40)}|{w}|{rng.randrange(5)}"
        out.append(w)
    return out


@pytest.fixture
def box(tmp_path):
    rng = random.Random(7)
    root = tmp_path / "box"
    (root / "d" / "sub").mkdir(parents=True)
    (root / "d" / "u8.txt").write_bytes("\n".join(_lines(rng, 900)).encode() + b"\n")
    (root / "d" / "crlf.txt").write_bytes("\r\n".join(_lines(rng, 700)).encode() + b"\r\n")
    (root / "d" / "cr.txt").write_bytes("\r".join(_lines(rng, 300)).encode())  # no line end at the end
    (root / "d" / "gb.txt").write_bytes(("\n".join(_lines(rng, 600)) + "\n").encode("gb18030"))
    (root / "d" / "sub" / "le.txt").write_bytes(codecs.BOM_UTF16_LE
                                                + "\r\n".join(_lines(rng, 500)).encode("utf-16-le"))
    (root / "d" / "sub" / "be.txt").write_bytes(codecs.BOM_UTF16_BE
                                                + ("\n".join(_lines(rng, 500)) + "\n").encode("utf-16-be"))
    (root / "d" / "sub" / "sig.txt").write_bytes(codecs.BOM_UTF8 + "\n".join(_lines(rng, 400)).encode())
    (root / "d" / "sub" / "empty.txt").write_bytes(b"")
    (root / "d" / "sub" / "nl.txt").write_bytes(b"\n")
    (root / "d" / "sub" / "img.txt").write_bytes(b"\x89PNG\x00\x00\x00binary")
    (root / "d" / "sub" / "long.txt").write_bytes(b"x" * 5000 + b"\napple\n" + b"y" * 3000)
    for i in range(30):  # many small files, sharing pieces
        (root / "d" / "sub" / f"s{i:02}.txt").write_bytes("\n".join(_lines(rng, 5)).encode() + b"\n")
    return root


@pytest.fixture
def client(db, settings, box, monkeypatch):
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 700)
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _run(c, db, settings, loc, workers: int, body: dict, kind: str = "merge") -> dict:
    r = c.post(f"/api/locations/{loc}/text/{kind}", json=body)
    assert r.status_code == 202, r.text
    Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "succeeded", job
    return job["result"]


CASES = [
    {},
    {"keep": "last"},
    {"dedupe": False},
    {"dedupe": False, "headers": True},
    {"headers": True, "keep": "last"},
    {"trim": True, "drop_empty": True, "ignore_case": True, "newline": "crlf", "prefix": "<", "suffix": ">"},
    {"column": {"separator": "|", "fields": "2-3"}, "case": "upper"},
    {"replace": [{"find": "a(p+)", "to": "A\\1", "regex": True}], "filter": {"mode": "drop", "words": ["zz"]}},
    {"min_length": 3, "max_length": 12, "filter": {"mode": "keep", "words": ["[a-z]"], "regex": True}},
    {"filter": {"mode": "keep", "words": ["(?i)APPLE", "zz", r"(\d)\1"], "regex": True}},
    {"dedupe_key": {"separator": "|", "fields": "2"}, "keep": "last"},
    {"check": {"format": "email", "keep": "invalid"}},
    {"structure": {"separator": "|", "columns": 3, "mode": "keep"}},
    {"sort": "asc"},
    {"sort": "desc", "ignore_case": True},
    {"sort": "asc", "sort_numeric": True, "dedupe": False},
    {"sort": "desc", "sort_numeric": True, "dedupe": False, "prefix": "-"},
]


@pytest.mark.parametrize("extra", CASES, ids=[str(i) for i in range(len(CASES))])
def test_same_file_with_helpers(client, db, settings, box, extra):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", **extra}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    assert (box / one["path"]).read_bytes() == (box / many["path"]).read_bytes()
    assert one["path"] != many["path"]
    for r in (one, many):
        r.pop("path")
    assert one == many
    assert one["lines_in"] > 4000
    assert not list((settings.data_dir / "tmp").glob("merge-*"))



def test_skipped_files_are_listed_in_the_order_of_the_files(client, db, settings, box, monkeypatch):
    """The helper processes get done with the files in any order, and the files without a
    line of the structure were listed in that one: another list each time, and with more
    than fifty of them, other files."""
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", "structure": {"separator": "|", "columns": 3,
                                                                         "mode": "keep"}}
    one = _run(c, db, settings, loc, 1, body)
    assert [why for _path, why in one["skipped"]].count("no_line_fit") > 5
    real = textparallel.Helpers.run

    def last_first(self, tasks, on_done, on_word=None):
        if on_done.__name__ != "read_done":
            return real(self, tasks, on_done, on_word)
        done = []
        real(self, tasks, lambda tag, result: done.append((tag, result)), on_word)
        for tag, result in reversed(done):
            on_done(tag, result)
        return None

    monkeypatch.setattr(textparallel.Helpers, "run", last_first)
    many = _run(c, db, settings, loc, 3, body)
    assert many["skipped"] == one["skipped"]


@pytest.mark.parametrize("workers", [1, 3])
def test_a_file_with_a_line_too_long_is_not_read(client, db, settings, box, monkeypatch, workers):
    """d/sub/long.txt has a line of 5000 bytes. A line is held whole, so a file without line
    ends (which only looked like text) would be held whole too."""
    c, loc = client
    settings = dataclasses.replace(settings, text_workers=workers)
    monkeypatch.setattr(textmerge, "MAX_LINE", 3000)
    before = {p: p.read_bytes() for p in (box / "d").rglob("*") if p.is_file()}
    r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["d"], "dest": "", "name": "out.txt"})
    Worker(db, settings).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "long_line", job
    assert "d/sub/long.txt" in job["result"]["error"]["message"] and not (box / "out.txt").exists()
    # Each file on its own: that file is left out, the others are tidied.
    r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["d"], "name": "x.txt", "each": True,
                                                         "each_mode": "new", "name_suffix": "-t"})
    Worker(db, settings).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "succeeded", job
    assert ["d/sub/long.txt", "long_line"] in job["result"]["skipped"] and job["result"]["files"] > 30
    assert not (box / "d" / "sub" / "long-t.txt").exists() and (box / "d" / "u8-t.txt").exists()
    assert {p: p.read_bytes() for p in before} == before
    assert not list((settings.data_dir / "tmp").glob("*"))
    # A line of that length is read where a line may be as long.
    monkeypatch.setattr(textmerge, "MAX_LINE", 5000)
    assert _run(c, db, settings, loc, workers, {"paths": ["d"], "dest": "", "name": "out.txt"})["lines_in"] > 4000


@pytest.mark.parametrize("unit", [b"\n", b"\n\x00", b"\x00\n"], ids=["bytes", "le", "be"])
def test_no_piece_is_cut_where_no_line_ends(tmp_path, monkeypatch, unit):
    monkeypatch.setattr(textmerge, "MAX_LINE", 1000)
    wide = len(unit)
    line = "\n".encode({b"\n": "ascii", b"\n\x00": "utf-16-le", b"\x00\n": "utf-16-be"}[unit])
    cr = line.replace(b"\n", b"\r")
    char = line.replace(b"\n", b"x")
    path = tmp_path / "f"

    def cuts(data: bytes) -> list[tuple[int, int]]:
        path.write_bytes(data)
        with open(path, "rb") as f:
            return textparallel._cuts(f.fileno(), len(data), 100 * wide, unit, "d/f")

    # 100 characters to the cut, and a line end 1000 after it: read. One more: not.
    assert cuts(char * 1100 + line + char * 50) == [(0, 1101 * wide), (1101 * wide, 50 * wide)]
    with pytest.raises(textmerge.TextError) as caught:
        cuts(char * 1101 + line + char * 500)
    assert caught.value.code == "long_line" and "d/f" in caught.value.message
    with pytest.raises(textmerge.TextError):
        cuts(char * 90_000)
    # Lines that end with "\r" are lines, though no piece ends at one.
    old_mac = (char * 300 + cr) * 300
    assert cuts(old_mac + line + char) == [(0, len(old_mac) + wide), (len(old_mac) + wide, wide)]
    assert cuts(old_mac) == [(0, len(old_mac))]


def test_length_rest_with_helpers(client, db, settings, box):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", "min_length": 5, "max_length": 9,
            "length_rest": "rest.txt", "trim": True}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    for key in ("path", "rest_path"):
        assert (box / one[key]).read_bytes() == (box / many[key]).read_bytes()
        assert one.pop(key) != many.pop(key)
    assert one == many
    assert one["rest_lines"] > 0 and one["lines_out"] > 0 and one["by_length"] >= one["rest_lines"]

def test_shuffle_with_helpers(client, db, settings, box):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", "sort": "shuffle"}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    a = (box / one["path"]).read_text().split("\n")
    b = (box / many["path"]).read_text().split("\n")
    assert sorted(a) == sorted(b) and a != b
    assert one["lines_out"] == many["lines_out"] and one["duplicates"] == many["duplicates"]


def test_each_file_with_helpers(client, db, settings, box):
    c, loc = client
    body = {"paths": ["d/u8.txt", "d/sub/le.txt"], "each": True, "name": "x.txt", "trim": True}
    one = _run(c, db, settings, loc, 1, {**body, "name_suffix": " one"})
    many = _run(c, db, settings, loc, 3, {**body, "name_suffix": " many"})
    for (_src, a, *_), (_src2, b, *_) in zip(one["outputs"], many["outputs"], strict=True):
        assert (box / a).read_bytes() == (box / b).read_bytes()
    assert one["lines_out"] == many["lines_out"] and one["duplicates"] == many["duplicates"]


A = ["d/sub", "d/u8.txt", "d/cr.txt"]
B = ["d/crlf.txt", "d/gb.txt", "d/sub/be.txt", "d/sub/s03.txt"]
PIPE1, PIPE2 = {"separator": "|", "fields": "1"}, {"separator": "|", "fields": "2"}
TOOL_CASES = [
    ("compare", {"a": A, "b": B}),
    ("compare", {"a": A, "b": B, "mode": "both", "ignore_case": True}),
    ("compare", {"a": A, "b": B, "mode": "only_b", "dedupe": False, "newline": "crlf"}),
    ("compare", {"a": A, "b": B, "key": PIPE2}),
    ("compare", {"a": A, "b": B, "key": PIPE2, "mode": "both", "dedupe": False, "trim": False}),
    ("join", {"a": A, "b": B, "key": PIPE2}),
    ("join", {"a": A, "b": B, "key": PIPE1, "key_b": PIPE2, "take": "line", "unmatched": "drop",
              "ignore_case": True}),
    ("join", {"a": B, "b": A, "key": PIPE2, "trim": False, "newline": "crlf"}),
    ("stats", {"paths": ["d"], "top": 7}),
    ("stats", {"paths": ["d"], "top": 50, "ignore_case": True, "trim": True}),
    ("stats", {"paths": ["d"], "save": "counts.txt"}),
    ("stats", {"paths": ["d"], "group": "column", "column": PIPE2, "save": "cols.txt", "top": 3}),
    ("stats", {"paths": ["d"], "group": "domain", "save": "domains.txt"}),
]


def _count_helpers(monkeypatch) -> list[int]:
    started: list[int] = []
    real = textparallel.Helpers.__init__

    def init(self, count, check):
        started.append(count)
        real(self, count, check)
    monkeypatch.setattr(textparallel.Helpers, "__init__", init)
    return started


def _same(box, one: dict, many: dict, *names: str) -> None:
    for name in names:
        if one.get(name):
            assert (box / one[name]).read_bytes() == (box / many[name]).read_bytes()
            assert one[name] != many[name]
            one.pop(name), many.pop(name)
    assert one == many


@pytest.mark.parametrize(("kind", "body"), TOOL_CASES, ids=[f"{k}{i}" for i, (k, _) in enumerate(TOOL_CASES)])
def test_tools_same_with_helpers(client, db, settings, box, monkeypatch, kind, body):
    c, loc = client
    started = _count_helpers(monkeypatch)
    extra = {} if kind == "stats" else {"dest": "", "name": "out.txt"}
    one = _run(c, db, settings, loc, 1, {**body, **extra}, kind)
    assert started == []
    many = _run(c, db, settings, loc, 3, {**body, **extra}, kind)
    assert started == [3]
    _same(box, one, many, "path", "saved")
    if kind == "stats":
        assert one["lines"] > 2000 and one["top"]
    else:
        assert one["lines_out"] > 100
    for what in ("compare", "join", "stats"):
        assert not list((settings.data_dir / "tmp").glob(f"{what}-*"))


@pytest.mark.parametrize(("encoding", "extra"), [("utf-8", {}), ("utf-8", {"key": PIPE2, "ignore_case": True}),
                                               ("gb18030", {"trim": False})])
def test_append_same_with_helpers(client, db, settings, box, monkeypatch, encoding, extra):
    c, loc = client
    started = _count_helpers(monkeypatch)
    text = (box / "d" / "u8.txt").read_text() + (box / "d" / "crlf.txt").read_text()
    for name in ("m1.txt", "m3.txt"):
        (box / name).write_bytes(text.encode(encoding))
    body = {"paths": ["d/sub", "d/gb.txt", "d/cr.txt"], **extra}
    one = _run(c, db, settings, loc, 1, {**body, "target": "m1.txt"}, "append")
    many = _run(c, db, settings, loc, 3, {**body, "target": "m3.txt"}, "append")
    assert (box / "m1.txt").read_bytes() == (box / "m3.txt").read_bytes()
    assert one.pop("path") == "m1.txt" and many.pop("path") == "m3.txt"
    assert one == many and one["added"] > 50 and started == [3]
    assert not list((settings.data_dir / "tmp").glob("append-*"))


def test_pieces_end_after_a_line_end(tmp_path):
    path = tmp_path / "f"
    data = b"".join(f"{'x' * (i % 37)}\n".encode() for i in range(2000))
    path.write_bytes(data)
    with open(path, "rb") as f:
        cuts = textparallel._cuts(f.fileno(), len(data), 300, b"\n")
    assert sum(n for _, n in cuts) == len(data)
    assert all(data[o + n - 1:o + n] == b"\n" for o, n in cuts)
    text = "ab\n中\n" * 500
    path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    raw = path.read_bytes()
    with open(path, "rb") as f:
        cuts = textparallel._cuts(f.fileno(), len(raw), 101, b"\n\x00")
    assert "".join(raw[o:o + n].decode("utf-16-le") for o, n in cuts) == "\ufeff" + text
    assert all(o % 2 == 0 for o, _ in cuts)


@pytest.mark.parametrize("tail", ["x" * 300, "x" * 40_000, "\u0a0a" * 400, "x" * 299 + "\r"],
                         ids=["short", "long", "0a0a", "cr"])
@pytest.mark.parametrize("stray", [b"", b"\n"], ids=["even", "odd"])
@pytest.mark.parametrize("order", ["le", "be"])
def test_utf16_without_a_line_end_after_the_last_cut(tmp_path, monkeypatch, tail, stray, order):
    """The last line has no line end, or the file ends in half a character: the search for
    the next line end comes to the end of the file, and stops there."""
    reads = []
    pread = os.pread

    def counted(fd, length, offset):
        reads.append(offset)
        assert len(reads) < 200, "reading the same place again and again"
        return pread(fd, length, offset)

    monkeypatch.setattr(os, "pread", counted)
    raw = ("ab\n" * 100 + tail).encode(f"utf-16-{order}") + stray
    (tmp_path / "f").write_bytes(raw)
    unit = "\n".encode(f"utf-16-{order}")
    with open(tmp_path / "f", "rb") as f:
        cuts = textparallel._cuts(f.fileno(), len(raw), 598, unit)
    assert [o for o, _ in cuts] == [0, 600] and cuts[1][1] == len(raw) - 600
    assert reads == sorted(set(reads))


def test_workers_setting(settings):
    assert textparallel.workers_for(dataclasses.replace(settings, text_workers=5)) == 5
    assert textparallel.workers_for(settings) >= 1


# -- splitting -------------------------------------------------------------------------------


def _split_files(box, folder: str) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((box / folder).iterdir())}


def _old_split(data: bytes, by: str, count: int) -> list[bytes]:
    """The parts the line-by-line loop makes. By parts, part k ends with the line that
    reaches k of ``count`` shares of the whole file."""
    import io

    out: list[list[bytes]] = []
    in_part = at = 0
    for line in io.BytesIO(data):
        full = (len(out) < count and at >= -(-len(out) * len(data) // count) if by == "parts"
                else in_part >= count)
        if not out or full:
            out.append([])
            in_part = 0
        out[-1].append(line)
        in_part += 1 if by == "lines" else len(line)
        at += len(line)
    return [b"".join(p) for p in out]


SPLIT_FILES = {
    "u8.txt": "d/u8.txt", "cr.txt": "d/cr.txt", "gb.txt": "d/gb.txt", "sig.txt": "d/sub/sig.txt",
    "long.txt": "d/sub/long.txt", "crlf.txt": "d/crlf.txt",
}


@pytest.mark.parametrize("chunk", [5, 64, 8 * 1024 * 1024])
@pytest.mark.parametrize(("by", "count"), [("lines", 1), ("lines", 7), ("lines", 400), ("bytes", 1), ("bytes", 33),
                                           ("bytes", 2500), ("parts", 1), ("parts", 3), ("parts", 7000)])
def test_split_in_chunks_same_parts(client, db, settings, box, monkeypatch, chunk, by, count):
    from dirhive import texttools

    c, loc = client
    monkeypatch.setattr(texttools, "_CHUNK", chunk)
    if chunk < 1000:  # several blocks of line ends in each chunk
        monkeypatch.setattr(texttools, "_BLOCK", max(1, chunk // 4))
    for name, src in SPLIT_FILES.items():
        data = (box / src).read_bytes()
        n = len(data.split(b"\n")) + 3 if by == "parts" and count > 1000 else count  # more parts than lines
        result = _run(c, db, settings, loc, 1, {"path": src, "by": by, "count": n, "dest": "",
                                                "name": f"{name}-{by}-{n}-{chunk}"}, "split")
        parts = list(_split_files(box, result["path"]).values())
        assert parts == _old_split(data, by, n), name
        assert result["files"] == len(parts)
        assert result["lines"] == data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


RULES = [{"rule": "first_char"}, {"rule": "domain"}, {"rule": "column", "separator": "|", "field": 2}]


@pytest.mark.parametrize("rule", RULES, ids=[r["rule"] for r in RULES])
def test_split_by_rule_same_with_helpers(client, db, settings, box, monkeypatch, rule):
    c, loc = client
    started = _count_helpers(monkeypatch)
    big = box / "big.txt"
    big.write_bytes(codecs.BOM_UTF8 + b"".join((box / src).read_bytes() for src in ("d/u8.txt", "d/crlf.txt",
                                                                                     "d/cr.txt", "d/u8.txt"))
                    + b"zz@last.com|tail")
    for src in ("big.txt", "d/gb.txt", "d/sub/sig.txt", "d/u8.txt"):
        body = {"path": src, "by": "rule", **rule, "dest": ""}
        one = _run(c, db, settings, loc, 1, {**body, "name": f"one-{src.replace('/', '_')}"}, "split")
        n = len(started)
        many = _run(c, db, settings, loc, 3, {**body, "name": f"many-{src.replace('/', '_')}"}, "split")
        assert started[n:] == [3]
        assert _split_files(box, one.pop("path")) == _split_files(box, many.pop("path"))
        assert one == many and one["files"] > 1
    assert not list((settings.data_dir / "tmp").glob("split-*"))


def test_split_by_rule_too_many_groups(client, db, settings, box, monkeypatch):
    from dirhive import texttools

    c, loc = client
    monkeypatch.setattr(texttools, "MAX_GROUPS", 5)
    for workers in (1, 3):
        r = c.post(f"/api/locations/{loc}/text/split", json={"path": "d/u8.txt", "by": "rule", "rule": "column",
                                                             "separator": "|", "field": 2, "dest": ""})
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "failed" and "too_many_files" in str(job), job
    assert not [p for p in box.iterdir() if "split" in p.name]


# -- packing a zip archive ------------------------------------------------------------------


def test_crc32_combine():
    import zlib

    from dirhive.archive_pack import crc32_combine

    rng = random.Random(5)
    for a, b in [(b"hello ", b"world"), (b"x", b""), (b"", b"abc"),
                 (rng.randbytes(1000), rng.randbytes(70000)), (rng.randbytes(3), rng.randbytes(8 * 1024 * 1024))]:
        assert crc32_combine(zlib.crc32(a), zlib.crc32(b), len(b)) == zlib.crc32(a + b)


def test_pack_zip_same_with_helpers(client, db, settings, box, monkeypatch):
    import zipfile

    from dirhive import archive_pack

    monkeypatch.setattr(archive_pack, "PART", 1000)
    (box / "d" / "rand.bin").write_bytes(random.Random(9).randbytes(25000))
    (box / "d" / "none").mkdir()
    c, loc = client
    started = _count_helpers(monkeypatch)
    made = {}
    for workers in (1, 3):
        r = c.post(f"/api/locations/{loc}/archive/create",
                   json={"paths": ["d"], "name": f"p{workers}.zip", "format": "zip", "level": 6})
        assert r.status_code == 202, r.text
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "succeeded", job
        made[workers] = box / job["result"]["path"]
    assert started == [3]
    with zipfile.ZipFile(made[1]) as one, zipfile.ZipFile(made[3]) as many:
        assert many.testzip() is None
        assert one.namelist() == many.namelist()
        for a, b in zip(one.infolist(), many.infolist(), strict=True):
            assert (a.filename, a.date_time, a.external_attr, a.file_size, a.CRC, a.compress_type) == \
                (b.filename, b.date_time, b.external_attr, b.file_size, b.CRC, b.compress_type)
            assert one.read(a) == many.read(b)
        assert many.read("d/rand.bin") == (box / "d" / "rand.bin").read_bytes()
        assert "d/none/" in many.namelist()
    if shutil.which("7z"):
        subprocess.run(["7z", "t", str(made[3])], check=True, capture_output=True)


def test_pack_zip_changed_file(client, db, settings, box, monkeypatch):
    from dirhive import archive_pack

    monkeypatch.setattr(archive_pack, "PART", 1000)
    real = archive_pack._write_zip_parallel

    def shrink(ctx, adapter, members, *args):
        (box / "d" / "sub" / "long.txt").write_bytes(b"short")  # after it was looked at
        return real(ctx, adapter, members, *args)
    monkeypatch.setattr(archive_pack, "_write_zip_parallel", shrink)
    c, loc = client
    r = c.post(f"/api/locations/{loc}/archive/create", json={"paths": ["d"], "name": "c.zip", "format": "zip"})
    Worker(db, dataclasses.replace(settings, text_workers=3)).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "failed" and "changed" in str(job), job
    assert not list(box.glob("c*.zip"))


def test_waits_when_too_many_files_are_on_their_way(client, db, settings, box, monkeypatch):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt"}
    one = _run(c, db, settings, loc, 1, body)
    real, refused = textparallel.socket.send_fds, []

    def send_fds(sock, buffers, fds, *args):
        if fds and len(refused) < 5:
            refused.append(len(fds))
            raise OSError(errno.ETOOMANYREFS, "Too many references: cannot splice")
        return real(sock, buffers, fds, *args)

    monkeypatch.setattr(textparallel.socket, "send_fds", send_fds)
    many = _run(c, db, settings, loc, 3, body)
    assert len(refused) == 5
    assert (box / one["path"]).read_bytes() == (box / many["path"]).read_bytes()


def test_gives_up_waiting_after_a_while(monkeypatch):
    def send_fds(*_args):
        raise OSError(errno.ETOOMANYREFS, "Too many references: cannot splice")

    monkeypatch.setattr(textparallel.socket, "send_fds", send_fds)
    monkeypatch.setattr(textparallel, "SEND_WAIT", 0.05)
    helpers = textparallel.Helpers(1, lambda: None)
    try:
        with pytest.raises(OSError, match="Too many references"):
            helpers.run([("hash", {}, [], 0)], lambda *_a: None)
    finally:
        helpers.close()


@pytest.mark.parametrize("extra", [
    {}, {"min_length": 5, "max_length": 9, "sort": "asc", "newline": "crlf", "prefix": "> "}])
def test_by_length_with_helpers(client, db, settings, box, extra):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", "by_length": True, **extra}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    assert [(n, k) for n, _, k in one["lengths"]] == [(n, k) for n, _, k in many["lengths"]]
    for (_, a, _), (_, b, _) in zip(one["lengths"], many["lengths"], strict=True):
        assert a != b and (box / a).read_bytes() == (box / b).read_bytes()
    assert sum(k for _, _, k in many["lengths"]) == many["lines_out"] > 200
    # Together they are the lines of one merged file.
    plain = {k: v for k, v in body.items() if k not in ("by_length", "min_length", "max_length")}
    whole = _run(c, db, settings, loc, 3, plain)
    parts = b"".join((box / p).read_bytes() for _, p, _ in many["lengths"])
    assert sorted(parts.split(b"\n")) == sorted((box / whole["path"]).read_bytes().split(b"\n"))


@pytest.mark.parametrize("extra", [{"dedupe": False}, {}, {"sort": "asc"}, {"structure": {"each": True, "out": "|"}}])
def test_each_file_its_own_structure_with_helpers(client, db, settings, box, extra):
    """Pieces of several files, each checked against its own structure: the same as one process."""
    c, loc = client
    (box / "s").mkdir()
    (box / "s" / "pipe.txt").write_text("".join(f"s{i % 40}.com|u{i}|p{i}\n" for i in range(120)) + "junk\n")
    (box / "s" / "dash.txt").write_text("".join(f"u{i % 50}@x.com----p{i}\n" for i in range(90)) + "a|b|c\n")
    for n in range(4):  # small files sharing a piece
        (box / "s" / f"z{n}.txt").write_text("".join(f"h{n}{i}:u:p\n" for i in range(12)) + "x----y\n")
    (box / "s" / "words.txt").write_text("some words here\nand more words\n" * 20)
    body = {"paths": ["s"], "dest": "", "structure": {"each": True}, **extra}
    one = _run(c, db, settings, loc, 1, {**body, "name": "one.txt"})
    many = _run(c, db, settings, loc, 3, {**body, "name": "many.txt"})
    assert (box / "one.txt").read_bytes() == (box / "many.txt").read_bytes()
    assert one["structure"] == many["structure"] == 6
    assert ["s/words.txt", "no_structure"] in many["skipped"]
    assert one["lines_out"] == many["lines_out"] > 0


@pytest.mark.parametrize("extra", [{"dedupe": False}, {}, {"sort": "asc"}])
def test_no_line_of_the_structure_with_helpers(client, db, settings, box, extra):
    """One structure for all, files cut into pieces: the files with no line of it are the same
    skipped ones as in one process."""
    c, loc = client
    (box / "s").mkdir()
    (box / "s" / "pipe.txt").write_text("".join(f"s{i % 40}.com|u{i}|p{i}\n" for i in range(120)) + "junk\n")
    (box / "s" / "dash.txt").write_text("".join(f"u{i % 50}@x.com----p{i}\n" for i in range(90)))
    (box / "s" / "mixed.txt").write_text("".join(f"w{i}----v{i}\n" for i in range(60)) + "a.com|b|c\n")
    for n in range(4):  # small files sharing a piece
        (box / "s" / f"z{n}.txt").write_text("".join(f"h{n}{i}:u:p\n" for i in range(12)))
    body = {"paths": ["s"], "dest": "", "structure": {"separator": "|", "columns": 3}, **extra}
    one = _run(c, db, settings, loc, 1, {**body, "name": "one.txt"})
    many = _run(c, db, settings, loc, 3, {**body, "name": "many.txt"})
    assert (box / "one.txt").read_bytes() == (box / "many.txt").read_bytes()
    want = sorted([["s/dash.txt", "no_line_fit"]] + [[f"s/z{n}.txt", "no_line_fit"] for n in range(4)])
    assert sorted(one["skipped"]) == sorted(many["skipped"]) == want
    assert one["skipped_why"] == many["skipped_why"] == {"no_line_fit": 5}
