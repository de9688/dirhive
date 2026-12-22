# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The encoding text files are read in: found from their start, middle and end, and checked
line by line, so files that change encoding on the way or have a wrong byte are read right."""

import codecs
import dataclasses
import gzip
import io
import math
import random
import struct
import tarfile
import zipfile

import pytest
from fastapi.testclient import TestClient

from dirhive import textmerge, texttools
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.storage.local import LocalStorage
from dirhive.textmerge import decode_lines, detect_encoding, encoding_of, line_text

from conftest import PASSWORD, add_user

ASCII = [f"user{i}@example.com----pass{i}" for i in range(6000)]  # more than the 64 KB looked at of a start
CHINESE = [f"用户{i}----密码{i}" for i in range(6000)]
WRONG = b"x\xff"  # not a character in any encoding
LOST = "\ufffd\ufffd----\ufffd\ufffd"


def _bytes(lines, encoding="utf-8", eol="\n") -> bytes:
    return "".join(line + eol for line in lines).encode(encoding)


# name: (bytes, the lines in it, the encoding it counts as)
FILES = {
    # As plain ASCII is the same in both, its start alone does not tell which it is.
    "gb-after-ascii": (_bytes(ASCII) + _bytes(CHINESE, "gb18030"), ASCII + CHINESE, "gb18030"),
    "utf8-after-ascii": (_bytes(ASCII) + _bytes(CHINESE), ASCII + CHINESE, "utf-8"),
    # Between the parts looked at: found line by line.
    "gb-unseen": (_bytes(ASCII) + _bytes(CHINESE[100:200], "gb18030") + _bytes(ASCII * 3),
                  ASCII + CHINESE[100:200] + ASCII * 3, "utf-8"),
    # One wrong byte near the start used to turn the whole file into GB18030.
    "utf8-wrong-byte": (WRONG + _bytes(CHINESE), ["x\ufffd" + CHINESE[0], *CHINESE[1:]], "utf-8"),
    "gb-wrong-byte": (WRONG + _bytes(CHINESE, "gb18030"), ["x\ufffd" + CHINESE[0], *CHINESE[1:]], "gb18030"),
    # Files of both encodings put one after the other.
    "mostly-utf8": (_bytes(CHINESE[:4000]) + _bytes(CHINESE[4000:], "gb18030"), CHINESE, "utf-8"),
    "mostly-gb": (_bytes(CHINESE[:4000], "gb18030") + _bytes(CHINESE[4000:]), CHINESE, "gb18030"),
    "mark-then-gb": (codecs.BOM_UTF8 + _bytes(CHINESE[:3000]) + _bytes(CHINESE[3000:], "gb18030"), CHINESE,
                     "utf-8-sig"),
    # A few zero bytes, or UTF-16 without its mark, used to make a file "binary".
    "one-zero": (_bytes(["a\0b", *ASCII]), ["a\0b", *ASCII], "utf-8"),
    "some-zeros": (_bytes(f"{x}\0" if i % 40 == 9 else x for i, x in enumerate(CHINESE)),
                   [f"{x}\0" if i % 40 == 9 else x for i, x in enumerate(CHINESE)], "utf-8"),
    "gb-zero": (_bytes([*CHINESE[:20], "\0", *CHINESE[20:]], "gb18030"), [*CHINESE[:20], "\0", *CHINESE[20:]],
                "gb18030"),
    "utf16-le-no-mark": (_bytes(ASCII + CHINESE, "utf-16-le"), ASCII + CHINESE, "utf-16-le"),
    "utf16-be-no-mark": (_bytes(CHINESE + ASCII, "utf-16-be"), CHINESE + ASCII, "utf-16-be"),
    # Characters lost before: they are read as they are, not as GB18030 ("锟斤拷").
    "lost-before": (_bytes([LOST, *CHINESE]), [LOST, *CHINESE], "utf-8"),
}


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    (root / "in").mkdir(parents=True)
    return root


@pytest.fixture
def client(db, settings, box):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        yield c, loc


@pytest.fixture(params=[1, 3], ids=["one", "helpers"])
def run(request, client, db, settings, monkeypatch):
    """Runs a text tool on its own or with helper processes, in pieces of about 20 KB."""
    c, loc = client
    if request.param > 1:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 20_000)
    worker = Worker(db, dataclasses.replace(settings, text_workers=request.param))

    def go(kind: str, **body) -> dict:
        r = c.post(f"/api/locations/{loc}/text/{kind}", json=body)
        assert r.status_code == 202, r.text
        worker.run_until_idle()
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "succeeded", job
        return job["result"]
    return go


def test_every_line_is_read_in_its_own_encoding(run, box):
    for name, (data, lines, encoding) in FILES.items():
        (box / "in" / f"{name}.txt").write_bytes(data)
        result = run("merge", paths=[f"in/{name}.txt"], dest="", name=f"{name}.txt", dedupe=False)
        got = (box / result["path"]).read_text(encoding="utf-8").splitlines()
        assert got == lines, name
        assert result["encodings"] == {encoding: 1}, name


def test_files_tidied_in_place_keep_every_character(run, box):
    for name, (data, _lines, _encoding) in FILES.items():
        (box / "in" / f"{name}.txt").write_bytes(data)
    result = run("merge", paths=["in"], name="in.txt", each=True, each_mode="replace", trim=True)
    assert result["files"] == len(FILES) and not result["skipped"]
    for name, (_data, lines, _encoding) in FILES.items():
        got = (box / "in" / f"{name}.txt").read_text(encoding="utf-8").splitlines()
        assert got == list(dict.fromkeys(lines)), name


def test_split_by_rule_names_files_by_what_is_read(run, box):
    colours = ["红色", "蓝色", "绿色"]
    rows = [f"第{i}行|{colours[i % 3]}" for i in range(3000)]
    raws = [row.encode("gb18030" if i % 2 else "utf-8") + b"\n" for i, row in enumerate(rows)]
    (box / "in" / "c.txt").write_bytes(_bytes(ASCII) + b"".join(raws))
    result = run("split", path="in/c.txt", by="rule", rule="column", separator="|", field=2)
    folder = box / result["path"]
    assert {p.name for p in folder.iterdir()} == {"红色.txt", "蓝色.txt", "绿色.txt", "other.txt"}
    for k, colour in enumerate(colours):  # the bytes stay as they were
        assert (folder / f"{colour}.txt").read_bytes() == b"".join(raws[k::3])


def test_append_and_compare_match_lines_of_both_encodings(run, box):
    (box / "master.txt").write_bytes(FILES["gb-after-ascii"][0])
    (box / "in" / "new.txt").write_bytes(_bytes([*CHINESE[:50], "新的一行"]))
    both = run("compare", a=["master.txt"], b=["in/new.txt"], mode="both", dest="", name="both.txt")
    assert (box / both["path"]).read_text(encoding="utf-8").splitlines() == CHINESE[:50]
    result = run("append", target="master.txt", paths=["in"])
    assert (result["added"], result["already"]) == (1, 50)
    assert (box / "master.txt").read_text(encoding="utf-8").splitlines() == [*ASCII, *CHINESE, "新的一行"]


def test_structure_found_of_a_file_that_starts_in_ascii(box):
    rows = [f"用户{i}|密码{i}|北京" for i in range(9000)]
    (box / "a.txt").write_bytes(_bytes(["# notes"] * 9000) + _bytes(rows, "gb18030"))
    adapter = LocalStorage(str(box))
    found = texttools.detect_structure(adapter, [("a.txt", (box / "a.txt").stat().st_size)], "|")
    assert (found["separator"], found["columns"]) == ("|", 3)
    assert all(row in {tuple(r.split("|")) for r in rows} for row in map(tuple, found["samples"]))


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_unmarked_utf16_in_the_other_tools(run, box, encoding, eol):
    rows = [f"用户{i}|密码{i}|{'红蓝'[i % 2]}" for i in range(9000)]
    (box / "in" / "u.txt").write_bytes(_bytes(rows, encoding, eol))
    result = run("split", path="in/u.txt", by="rule", rule="column", separator="|", field=3)
    for k, colour in enumerate("红蓝"):
        assert (box / result["path"] / f"{colour}.txt").read_text(encoding="utf-8").splitlines() == rows[k::2]
    result = run("split", path="in/u.txt", by="lines", count=4000)
    parts = sorted((box / result["path"]).iterdir())
    assert [x for p in parts for x in p.read_text(encoding="utf-8").splitlines()] == rows and len(parts) == 3
    size = (box / "in" / "u.txt").stat().st_size
    for most in (texttools.DETECT_BYTES, 60_000):  # the whole file, and parts of it
        found = texttools.detect_structure(LocalStorage(str(box)), [("in/u.txt", size)], max_bytes=most)
        assert (found["found"], found["separator"], found["columns"], found["share"]) == (True, "|", 3, 1.0)
    (box / "in" / "new.txt").write_bytes(_bytes([*rows[:9], "新的"]))
    result = run("append", target="in/u.txt", paths=["in/new.txt"])
    assert (result["added"], result["already"]) == (1, 9)
    assert (box / "in" / "u.txt").read_text(encoding="utf-8").splitlines() == [*rows, "新的"]


def _packed(kind: str) -> bytes:
    text, out = _bytes(ASCII), io.BytesIO()
    if kind in ("stored zip", "zip"):
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED if kind == "stored zip" else zipfile.ZIP_DEFLATED) as z:
            z.writestr("a.txt", text)
    elif kind == "tar":
        with tarfile.open(fileobj=out, mode="w") as t:
            info = tarfile.TarInfo("a.txt")
            info.size = len(text)
            t.addfile(info, io.BytesIO(text))
    return out.getvalue() or {
        "gzip": gzip.compress(text), "stored gzip": gzip.compress(text, 0),
        "random": random.Random(1).randbytes(200_000), "int32": struct.pack("<20000i", *range(20_000)),
        "int16": struct.pack("<20000h", *(i % 300 for i in range(20_000))),
        "sound": struct.pack("<20000h", *(int(9000 * math.sin(i / 20)) for i in range(20_000))),
        "sqlite": b"SQLite format 3\0" + bytes(84) + text, "zeros": bytes(90_000),
        "image": b"\x89PNG\0\0\0\rIHDR" + bytes(9),
        "text, then zeros": text[:30_000] + bytes(4096), "one zero": b"\0", "short": b"ab\0"}[kind]


@pytest.mark.parametrize("kind", ["stored zip", "zip", "tar", "gzip", "stored gzip", "random", "int32", "int16",
                                  "sound", "sqlite", "zeros", "image", "text, then zeros", "one zero", "short"])
def test_other_files_are_still_told_from_text(kind):
    assert encoding_of(io.BytesIO(_packed(kind))) is None


def test_detect_encoding_of_several_pieces():
    gb, utf8 = _bytes(CHINESE[:50], "gb18030"), _bytes(CHINESE[:50])
    assert detect_encoding(b"plain\n", gb) == "gb18030"
    assert detect_encoding(b"plain\n", utf8) == "utf-8"
    assert detect_encoding(gb, b"plain\n" * 9) == "gb18030"
    for cut in range(1, 6):  # a piece may start and end inside a character
        assert detect_encoding(b"plain\n", gb[cut:-cut]) == "gb18030"
        assert detect_encoding(b"plain\n", utf8[cut:-cut]) == "utf-8"
        assert detect_encoding(utf8[:-cut]) == "utf-8"
    assert detect_encoding(b"plain\n", b"one line only, cut at both ends \xff") == "utf-8"
    handle = io.BytesIO(FILES["gb-after-ascii"][0])
    assert encoding_of(handle) == "gb18030" and handle.tell() == 0
    assert encoding_of(io.BytesIO(b"")) == "utf-8"


def test_line_text():
    for text in ("用户", "用户----密码", "é", "Привет----мир", "𠀀𠀁", "plain", ""):
        assert line_text(text.encode(), "utf-8") == text
        assert line_text(text.encode("gb18030"), "gb18030") == text
    assert line_text("用户----密码".encode("gb18030"), "utf-8") == "用户----密码"
    assert line_text("用户----密码".encode(), "gb18030") == "用户----密码"
    # A character cut short leaves the rest of its line as it was, whichever the file is in.
    damaged = "用户名称".encode()[:-1] + "----密码".encode()
    assert line_text(damaged, "utf-8") == "用户名\ufffd----密码"
    assert line_text(WRONG + "用户".encode("gb18030"), "utf-8") == "x\ufffd用户"
    assert line_text(WRONG + "用户".encode(), "gb18030") == "x\ufffd用户"
    assert line_text(b"caf\xe9: 1", "utf-8") == "caf\ufffd: 1"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_pieces_are_read_as_the_whole_file(tmp_path, monkeypatch, encoding):
    """Clean files, read a little at a time: the lines io.TextIOWrapper gives."""
    rng = random.Random(3)
    adapter = LocalStorage(str(tmp_path))
    for _ in range(150):
        monkeypatch.setattr(textmerge, "_READ", rng.choice([1, 2, 3, 7, 50]))
        ends = rng.choice([["\n"], ["\r\n"], ["\r"], ["\n", "\r\n", "\r"]])
        lines = ["".join(rng.choices(["a", "用", "户名", "é", "|", " ", "𠀀"], k=rng.randrange(9))) + rng.choice(ends)
                 for _ in range(rng.randrange(20))]
        text = "".join(lines) + rng.choice(["", "尾巴"])
        data = text.encode(encoding)
        (tmp_path / "x.txt").write_bytes(data)
        seen = []
        got = [line for _, line in textmerge._lines(adapter, [("x.txt", len(data))], textmerge.Stats(), headers=False,
                                                    on_bytes=seen.append, check=lambda: None)]
        assert got == [line.rstrip("\n") for line in io.StringIO(text, newline=None)]
        assert sum(seen) == len(data)


def test_pieces_of_wild_bytes_are_read_line_by_line():
    rng = random.Random(4)
    pool = [b"a", b"----", b"\n", b"\r\n", b"\r", b"\xff", b"\x81", b"\x810", "用户".encode(), "密码".encode("gb18030"),
            "𠀀".encode("gb18030"), b"\xe7\x94", "\ufffd".encode(), "é".encode()]
    for _ in range(5000):
        data = b"".join(rng.choices([*pool, bytes([rng.randrange(1, 256)])], k=rng.randrange(14)))
        raws = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        raws = raws[:-1] if not raws[-1] else raws
        for encoding in ("utf-8", "gb18030"):
            assert decode_lines(data, encoding) == [line_text(raw, encoding) for raw in raws], (data, encoding)
