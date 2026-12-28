# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Finding the structure of lines (separator, columns, types) and keeping or removing them."""

import codecs
import io

import pytest

from dirhive import texttools
from dirhive.textmerge import detect_encoding, structure_check
from dirhive.texttools import guess_type

import test_texttools
from test_texttools import _job

box = test_texttools.box  # the same fixtures
client = test_texttools.client

ROWS = ["https://a.com/login|alice|pw1", "www.b.cn|bob|p:w2", "android://x@com.app/|carol|pw3",
        "10.0.0.1:8080|dave|pw4", "junk line", "e.com|only-two", "f.com|u|p|extra"]


def test_guess_types():
    assert guess_type(["a@x.com", "b@y.cn"]) == "email"
    assert guess_type(["https://a.com", "http://b.cn/x"]) == "url"
    assert guess_type(["www.a.com", "android://x/", "10.0.0.1:80"]) == "address"
    assert guess_type(["13800138000", "13900139000"]) == "mobile_cn"
    assert guess_type(["12", "7"]) == "integer"
    assert guess_type(["alice", "bob"]) == "text"
    assert guess_type(["", " "]) == "text"


def test_structure_check():
    keep = structure_check({"separator": "|", "columns": 3})
    assert [r for r in ROWS if keep(r)] == ROWS[:4]
    typed = structure_check({"separator": "|", "columns": 3, "types": ["url", None, "text"]})
    assert [r for r in ROWS if typed(r)] == ROWS[:1]
    drop = structure_check({"separator": "|", "columns": 3, "mode": "drop"})
    assert [r for r in ROWS if drop(r)] == ROWS[4:]


def test_detect(client, box):
    c, loc = client
    (box / "acc.txt").write_text("\n".join(ROWS[:4] * 5 + ROWS[4:]) + "\n\n")
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["acc.txt"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["found"], d["separator"], d["columns"], d["matching"], d["lines"]) == (True, "|", 3, 20, 23)
    assert d["types"] == ["address", "text", "text"]
    assert d["samples"][0] == ["https://a.com/login", "alice", "pw1"]
    # Only the separator asked for; one most lines do not have is not found.
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["acc.txt"], "separator": ","}).json()
    assert d["found"] is False
    (box / "mail.txt").write_text("a@x.com----pw1\nb@y.cn----pw2\nc@z.com----p----w3\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["mail.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"], d["types"][0]) == (True, "----", 2, "email")
    (box / "prose.txt").write_text("just some words\nmore words here today\none\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["prose.txt"]}).json()
    assert d["found"] is False
    # Words of sentences split alike are not taken for columns, unless the separator is chosen.
    (box / "words.txt").write_text("just some words\nmore words here\none\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["words.txt"]}).json()
    assert (d["found"], d["unsure"], d["separator"]) == (False, True, " ")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["words.txt"], "separator": " "}).json()
    assert d["found"] is True
    (box / "plain.txt").write_text("".join(f"name{i}|city{i}|job{i}\n" for i in range(9)) + "x\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["plain.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, "|", 3)
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["gbk.txt", "a.txt"], "extensions": ["md"]})
    assert r.status_code == 200
    (box / "sub").mkdir()
    (box / "sub" / "x.bin").write_bytes(b"\0\1")
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["sub"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_text_files"


@pytest.mark.parametrize("mode, expected", [
    ("keep", ["alice|pw1", "bob|p:w2", "carol|pw3", "dave|pw4"]),
    ("drop", ["junk line", "e.com|only-two", "f.com|u|p|extra"]),
])
def test_merge_by_structure(client, db, settings, box, mode, expected):
    c, loc = client
    (box / "acc.txt").write_text("\n".join(ROWS) + "\n")
    body = {"paths": ["acc.txt"], "name": f"{mode}.txt", "structure": {"separator": "|", "columns": 3, "mode": mode}}
    if mode == "keep":
        body["column"] = {"separator": "|", "fields": "2,3"}
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert (box / f"{mode}.txt").read_text().splitlines() == expected
    assert job["result"]["structure"] == (3 if mode == "keep" else 4)


def test_structure_refusals(client):
    c, loc = client
    for bad in ({"separator": "|", "columns": 1}, {"separator": "", "columns": 3},
                {"separator": "|", "columns": 2, "types": ["zip"]}):
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": "x.txt", "structure": bad})
        assert r.status_code == 422, bad


def test_a_file_for_each_length_of_a_column(client, db, settings, box):
    c, loc = client
    rows = ["a.com|u1|12345678", "b.com|u2|123456789", "junk", "c.com|u3|87654321", "d.com|u4|1", "e.com|u5|12345678"]
    (box / "p.txt").write_text("\n".join(rows) + "\n")
    body = {"paths": ["p.txt"], "name": "pw.txt", "structure": {"separator": "|", "columns": 3}, "by_length": True,
            "column": {"separator": "|", "fields": "3"}, "min_length": 8, "max_length": 9, "dedupe": True}
    r = _job(c, db, settings, loc, "merge", **body)["result"]
    assert r["lengths"] == [[8, "pw-8.txt", 2], [9, "pw-9.txt", 1], [None, "pw-other.txt", 1]]
    assert (box / "pw-8.txt").read_text() == "12345678\n87654321\n"
    assert (r["structure"], r["duplicates"]) == (1, 1)



# URL:user:password lines (credential dumps): the leading web address keeps its own colons.
ULP = ["https://a.com/login:alice:pw1", "https://b.com:8080/p:bob:pw2", "http://c.io:443/x:carol:pw3",
       "shop.net/acc:dave:pw4", "u@mail.com:eve:pw5", "android://zZ==@com.app/:fred:pw6"]


def test_split_fields_keeps_the_url():
    from dirhive.textmerge import split_fields
    assert split_fields("https://a.com/login:alice:pw1", ":") == ["https://a.com/login", "alice", "pw1"]
    assert split_fields("https://a.com:8080/p:bob:pw2", ":") == ["https://a.com:8080/p", "bob", "pw2"]
    assert split_fields("android://zZ==@com.app/:eve:pw", ":") == ["android://zZ==@com.app/", "eve", "pw"]
    assert split_fields("host.com/y:dan:pw", ":") == ["host.com/y", "dan", "pw"]  # no scheme: plain
    assert split_fields("https://only.example.com", ":") == ["https://only.example.com"]  # no credentials
    assert split_fields("a:b:c", ":") == ["a", "b", "c"]
    assert split_fields("https://a.com/x|u|p", "|") == ["https://a.com/x", "u", "p"]  # other separators unchanged
    assert split_fields("https\t//a.com\tuser\tpw", "\t") == ["https://a.com", "user", "pw"]
    assert split_fields("https||//a.com||user||pw", "||") == ["https://a.com", "user", "pw"]
    assert split_fields("https://a.com/:first last:pw", ":") == ["https://a.com/", "firstlast", "pw"]
    assert split_fields("https://a.com/path user:pw", " ") == ["https://a.com/path", "user", "pw"]
    assert split_fields("https://a.com/:first last:pw", " ") == ["https://a.com/", "firstlast", "pw"]


@pytest.mark.parametrize("separator", ["\t", "||"])
def test_structure_merge_keeps_a_scheme_split_by_its_separator(client, db, settings, box, separator):
    c, loc = client
    rows = [f"https{separator}//site{i}.example{separator}user{i}{separator}pw{i}" for i in range(12)]
    (box / "split-scheme.txt").write_text("\n".join(rows) + "\n")
    job = test_texttools._job(
        c, db, settings, loc, "merge", paths=["split-scheme.txt"], name="urls.txt",
        structure={"separator": separator, "columns": 3}, column={"separator": separator, "fields": "1"},
    )
    assert job["state"] == "succeeded", job
    assert (box / "urls.txt").read_text().splitlines() == [f"https://site{i}.example" for i in range(12)]


def test_only_the_scheme_of_a_web_address_gets_its_colon_back(client, db, settings, box):
    """Any first column before one that begins with "//" was taken for a scheme, and the
    two were made one column with a ":" nobody wrote."""
    from dirhive.textmerge import split_fields
    assert split_fields("logo,//cdn.example.com/logo.png", ",") == ["logo", "//cdn.example.com/logo.png"]
    assert split_fields("note\t// to do\tx", "\t") == ["note", "// to do", "x"]
    for scheme in ("http", "HTTPS", "ftp", "ftps", "sftp", "ws", "wss", "android"):
        assert split_fields(f"{scheme}|//a.com/x|u|p", "|") == [f"{scheme}://a.com/x", "u", "p"]
    c, loc = client
    (box / "assets.csv").write_text("".join(f"logo{i},//cdn.example.com/{i}.png\n" for i in range(12)))
    job = _job(c, db, settings, loc, "merge", paths=["assets.csv"], name="names.txt",
               column={"separator": ",", "fields": "1"})
    assert job["state"] == "succeeded", job
    assert (box / "names.txt").read_text().splitlines() == [f"logo{i}" for i in range(12)]


def test_merge_url_user_password_with_spaced_username(client, db, settings, box):
    c, loc = client
    rows = [f"https://1-king-450.online/:muhammed{i} amuri:kfw!ydt$9esah6a{i}" for i in range(12)]
    (box / "creds.txt").write_text("\n".join(rows) + "\n")
    job = test_texttools._job(
        c, db, settings, loc, "merge", paths=["creds.txt"], name="clean.txt",
        structure={"separator": ":", "columns": 3}, column={"separator": ":", "fields": "1-3"},
    )
    assert job["state"] == "succeeded", job
    assert (box / "clean.txt").read_text().splitlines() == [
        f"https://1-king-450.online/:muhammed{i}amuri:kfw!ydt$9esah6a{i}"
        for i in range(12)
    ]


def test_merge_mixed_url_user_password_rows_as_three_columns(client, db, settings, box):
    c, loc = client
    rows = [
        f"https://a{i}.example/path user{i}:pw{i}" if i % 2 == 0 else
        f"https://b{i}.example/:first{i} last:pw{i}"
        for i in range(12)
    ]
    (box / "mixed-creds.txt").write_text("\n".join(rows) + "\n")
    job = test_texttools._job(
        c, db, settings, loc, "merge", paths=["mixed-creds.txt"], name="three.txt",
        structure={"separator": " ", "columns": 3}, column={"separator": " ", "fields": "1-3"},
        dedupe=False,
    )
    assert job["state"] == "succeeded", job
    expected = [
        f"https://a{i}.example/path user{i} pw{i}" if i % 2 == 0 else
        f"https://b{i}.example/ first{i}last pw{i}"
        for i in range(12)
    ]
    assert (box / "three.txt").read_text().splitlines() == expected


def test_detect_colon_url_user_pass(client, box):
    c, loc = client
    # Half the lines carry a scheme, half do not; without URL-aware splitting the ":" column
    # count is split between 3 and 4 and nothing is found.
    (box / "ulp.txt").write_text("\n".join(ULP * 20) + "\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["ulp.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, ":", 3), d
    assert d["types"][0] in ("address", "url") and d["samples"][0] == ["https://a.com/login", "alice", "pw1"]


def test_detect_fullwidth_separators(client, box):
    c, loc = client
    # Chinese text commonly uses full-width punctuation; it is found like its ASCII twin.
    (box / "colon.txt").write_text("".join(f"姓名{i}：值{i}\n" for i in range(12)))
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["colon.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, "：", 2), d
    (box / "comma.txt").write_text("".join(f"甲{i}，乙{i}，丙{i}\n" for i in range(12)))
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["comma.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, "，", 3), d
    (box / "semi.txt").write_text("".join(f"a{i}；b{i}；c{i}\n" for i in range(12)))
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["semi.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, "；", 3), d


def test_extract_password_column_from_ulp(client, db, settings, box):
    c, loc = client
    (box / "ulp.txt").write_text("\n".join(ULP) + "\n")
    body = {"paths": ["ulp.txt"], "name": "pw.txt", "structure": {"separator": ":", "columns": 3, "mode": "keep"},
            "column": {"separator": ":", "fields": "3"}}
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert (box / "pw.txt").read_text().splitlines() == ["pw1", "pw2", "pw3", "pw4", "pw5", "pw6"]
    # user:pass, with the web address dropped
    body = {"paths": ["ulp.txt"], "name": "up.txt", "structure": {"separator": ":", "columns": 3, "mode": "keep"},
            "column": {"separator": ":", "fields": "2,3"}}
    job = _job(c, db, settings, loc, "merge", **body)
    assert (box / "up.txt").read_text().splitlines()[1] == "bob:pw2"


def test_colon_dedupe_key_keeps_url(client, db, settings, box):
    c, loc = client  # same address, different passwords -> one line by the url column
    (box / "d.txt").write_text("https://a.com:8080/p:bob:pw2\nhttps://a.com:8080/p:bob:other\n")
    body = {"paths": ["d.txt"], "name": "u.txt", "dedupe": True, "dedupe_key": {"separator": ":", "fields": "1"}}
    _job(c, db, settings, loc, "merge", **body)
    assert (box / "u.txt").read_text() == "https://a.com:8080/p:bob:pw2\n"


# -- each file a structure of its own ---------------------------------------------------------

PIPE = [f"s{i}.com|u{i}|p{i}" for i in range(30)]
DASH = [f"u{i}@x.com----p{i}" for i in range(30)]
COLON = [f"https://a{i}.com:u{i}:p{i}" for i in range(30)]
WORDS = ["just some words here", "and a few more of them", "nothing like a record"] * 10


def _mixed(box, big=False):
    (box / "m").mkdir()
    (box / "m" / "a_pipe.txt").write_text("\n".join((PIPE * 200) if big else [*PIPE, "junk"]) + "\n")
    (box / "m" / "b_dash.txt").write_text("\n".join([*DASH, "junk", "x|y|z"]) + "\n")
    (box / "m" / "c_colon.txt").write_text("\n".join(COLON) + "\n")
    (box / "m" / "d_words.txt").write_text("\n".join(WORDS) + "\n")


def test_detect_each_groups_the_files(client, box):
    c, loc = client
    _mixed(box, big=True)
    one = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"]}).json()
    assert one["found"] and one["separator"] == "|" and one["files"] == 4  # some lines of every file
    assert one["others"] == 2  # and two of them have a structure of their own
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"], "each": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["each"] and d["found"] and d["checked"] == 4 and not d["more"]
    shapes = {(g["separator"], g["columns"]): g for g in d["groups"]}
    assert set(shapes) == {("|", 3), ("----", 2), (":", 3)}
    assert shapes[(":", 3)]["samples"][0] == ["https://a0.com", "u0", "p0"]
    assert shapes[("----", 2)]["types"] == ["email", "text"]
    assert shapes[("|", 3)]["names"] == ["m/a_pipe.txt"]
    assert d["none"] == 1 and d["none_names"] == ["m/d_words.txt"]
    only = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"], "each": True, "separator": "|"}).json()
    assert [(g["separator"], g["files"]) for g in only["groups"]] == [("|", 1)] and only["none"] == 3


# A separator none of the ones tried by itself, typed by hand: "#|#" (and "|" inside a column).
TYPED = [f"u{i}@x.com#|#pa|ss{i}#|#2026-01-0{i % 9 + 1}" for i in range(8)] + ["no separator here"]


def test_detect_a_typed_separator(client, box):
    c, loc = client
    (box / "t").mkdir()
    (box / "t" / "typed.txt").write_text("\n".join(TYPED) + "\n")
    (box / "t" / "other.txt").write_text("a:b\nc:d\n")
    auto = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["t/typed.txt"]}).json()
    assert auto["separator"] != "#|#"
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["t/typed.txt"], "separator": "#|#"}).json()
    assert (d["found"], d["separator"], d["columns"], d["matching"]) == (True, "#|#", 3, 8)
    assert d["types"] == ["email", "text", "date"] and d["samples"][0] == ["u0@x.com", "pa|ss0", "2026-01-01"]
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["t"], "each": True, "separator": "#|#"}).json()
    assert [(g["separator"], g["columns"], g["files"]) for g in d["groups"]] == [("#|#", 3, 1)]
    assert d["none_names"] == ["t/other.txt"]
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["t/other.txt"], "separator": "##"}).json()
    assert (d["found"], d["separator"]) == (False, None)  # no line has it
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["t"], "separator": "x" * 21})
    assert r.status_code == 422


def test_merge_with_a_typed_separator(client, db, settings, box):
    c, loc = client
    (box / "t").mkdir()
    (box / "t" / "typed.txt").write_text("\n".join(TYPED) + "\n")
    (box / "t" / "other.txt").write_text("a:b\nc:d\n")
    job = _job(c, db, settings, loc, "merge", paths=["t"], dest="", name="one.txt", dedupe=False,
               structure={"separator": "#|#", "columns": 3, "mode": "keep"},
               column={"separator": "#|#", "fields": "1,3"})
    assert job["state"] == "succeeded", job
    assert (box / "one.txt").read_text().splitlines() == [f"u{i}@x.com#|#2026-01-0{i % 9 + 1}" for i in range(8)]
    assert ["t/other.txt", "no_line_fit"] in job["result"]["skipped"]
    job = _job(c, db, settings, loc, "merge", paths=["t"], dest="t", name="each.txt", dedupe=False,
               structure={"each": True, "separator": "#|#", "out": "|"})
    assert job["state"] == "succeeded", job
    out = (box / "t" / "each.txt").read_text().splitlines()
    assert out == [f"u{i}@x.com|pa|ss{i}|2026-01-0{i % 9 + 1}" for i in range(8)]
    assert ["t/other.txt", "no_structure"] in job["result"]["skipped"]


def test_detect_each_stops_at_the_first_files(client, box, monkeypatch):
    from dirhive.api.routes import text

    monkeypatch.setattr(text, "EACH_FILES", 2)
    c, loc = client
    _mixed(box)
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"], "each": True}).json()
    assert d["checked"] == 2 and d["more"]


def _each_body(**structure):
    return {"paths": ["m"], "dest": "m", "name": "all.txt", "dedupe": False, "structure": {"each": True, **structure}}


def test_merge_each_file_by_its_own_structure(client, db, settings, box):
    c, loc = client
    _mixed(box)
    job = _job(c, db, settings, loc, "merge", **_each_body())
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert (box / "m" / "all.txt").read_text().splitlines() == PIPE + DASH + COLON  # in their order, junk gone
    assert r["files"] == 3 and r["structure"] == 3  # "junk", "junk" and "x|y|z" (not this file's structure)
    assert ["m/d_words.txt", "no_structure"] in r["skipped"]


@pytest.mark.parametrize("each", [False, True])
def test_picks_follow_the_format_across_files(client, db, settings, box, each):
    c, loc = client
    folder = box / "m"
    folder.mkdir()
    files = {
        "a": "docs.example.org|red|spring\nnews.example.org|blue|fall\njunk\n",
        "b": "art.example.org|green|summer\nshop.example.org|brown|winter\n",
        "c": "red|spring\nblue|fall\n",
        "d": "oak,green,tree\nfern,red,plant\n",
        "e": "https://example.org:8443/path:green:tree\nhttps://example.org/news:red:plant\n",
    }
    for name, data in files.items():
        (folder / f"{name}.txt").write_text(data)
    preview = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"], "each": True}).json()
    group = next(g for g in preview["groups"] if g["separator"] == "|" and g["columns"] == 3)
    assert group["types"] == ["address", "text", "text"] and group["files"] == 2
    picks = [{"separator": "|", "columns": 3, "fields": [1, 3]},
             {"separator": "|", "columns": 2, "fields": [2]},
             {"separator": ":", "columns": 3, "fields": [3, 1]}]
    job = _job(c, db, settings, loc, "merge", each=each, **_each_body(picks=picks))
    assert job["state"] == "succeeded", job
    expected = {
        "a": "docs.example.org|spring\nnews.example.org|fall\n",
        "b": "art.example.org|summer\nshop.example.org|winter\n",
        "c": "spring\nfall\n",
        "d": files["d"],  # the same column count with a different separator
        "e": "tree:https://example.org:8443/path\nplant:https://example.org/news\n",
    }
    if each:
        for name, output in expected.items():
            assert (folder / f"{name} (tidy).txt").read_text() == output
    else:
        assert (folder / "all.txt").read_text() == "".join(expected.values())
    for name, data in files.items():
        assert (folder / f"{name}.txt").read_text() == data


def test_picks_are_applied_after_type_checks_and_before_rejoining_and_deduping(client, db, settings, box):
    c, loc = client
    (box / "m").mkdir()
    lines = [f"item|{n}#|#{n}#|#tree" for n in range(15)]
    (box / "m/input.txt").write_text("\n".join([*lines, "bad#|#oops#|#invalid", "item|1#|#21#|#tree"]) + "\n")
    picks = [{"separator": "#|#", "columns": 3, "fields": [1, 3]}]
    body = _each_body(separator="#|#", out="|", typed=True, picks=picks)
    body["dedupe"] = True
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert (box / "m/all.txt").read_text().splitlines() == [f"item|{n}|tree" for n in range(15)]
    assert job["result"]["structure"] == 1 and job["result"]["duplicates"] == 1


def test_invalid_format_picks_are_rejected_before_queueing(client):
    c, loc = client
    pick = {"separator": "|", "columns": 3, "fields": [1, 3]}
    invalid = [{"each": True, "picks": [{**pick, "fields": fields}]}
               for fields in ([], [0], [4], [-1], [1, 1], [True], [1.5])]
    invalid.extend([{"each": True, "picks": [pick, pick]},
                    {"each": True, "picks": [pick], "mode": "drop"},
                    {"each": True, "picks": [pick], "separator": ","},
                    {"each": False, "separator": "|", "columns": 3, "picks": [pick]}])
    for spec in invalid:
        r = c.post(f"/api/locations/{loc}/text/merge", json=_each_body(**spec))
        assert r.status_code in (400, 422), spec


def test_merge_each_with_one_separator_written(client, db, settings, box):
    c, loc = client
    _mixed(box)
    job = _job(c, db, settings, loc, "merge", **_each_body(out="|"))
    assert job["state"] == "succeeded", job
    out = (box / "m" / "all.txt").read_text().splitlines()
    assert out[:2] == ["s0.com|u0|p0", "s1.com|u1|p1"]
    assert out[30:32] == ["u0@x.com|p0", "u1@x.com|p1"]
    assert out[60:62] == ["https://a0.com|u0|p0", "https://a1.com|u1|p1"]  # the url's own ":" stays


def test_merge_each_dropping_the_structure(client, db, settings, box):
    c, loc = client
    _mixed(box)
    job = _job(c, db, settings, loc, "merge", **_each_body(mode="drop", out="|"))
    assert job["state"] == "succeeded", job
    assert (box / "m" / "all.txt").read_text().splitlines() == ["junk", "junk", "x|y|z"]  # written as they were


def test_each_file_replaced_by_its_own_structure(client, db, settings, box):
    c, loc = client
    _mixed(box)
    before = (box / "m" / "d_words.txt").read_text()
    job = _job(c, db, settings, loc, "merge", **{**_each_body(), "each": True, "each_mode": "replace"})
    assert job["state"] == "succeeded", job
    assert (box / "m" / "a_pipe.txt").read_text().splitlines() == PIPE
    assert (box / "m" / "b_dash.txt").read_text().splitlines() == DASH
    assert (box / "m" / "c_colon.txt").read_text().splitlines() == COLON
    assert (box / "m" / "d_words.txt").read_text() == before  # none found: kept as it is
    assert job["result"]["files"] == 3 and ["m/d_words.txt", "no_structure"] in job["result"]["skipped"]


def test_each_with_no_structure_anywhere(client, db, settings, box):
    c, loc = client
    (box / "w").mkdir()
    (box / "w" / "x.txt").write_text("\n".join(WORDS) + "\n")
    for extra in ({}, {"each": True, "each_mode": "new", "name_suffix": " (s)"}):
        body = {**_each_body(), "paths": ["w"], "dest": "w", **extra}
        job = _job(c, db, settings, loc, "merge", **body)
        assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_structure", job
    assert sorted(p.name for p in (box / "w").iterdir()) == ["x.txt"]


def test_each_structure_refusals(client):
    c, loc = client
    for bad in ({"each": True, "columns": 3}, {"each": True, "types": ["url"]}, {"separator": "|"},
                {"each": True, "out": ""}, {"each": True, "separator": ""}):
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": "x.txt", "structure": bad})
        assert r.status_code == 422, bad
    body = {"paths": ["a.txt"], "name": "x.txt", "structure": {"each": True},
            "column": {"separator": "|", "fields": "1"}}
    r = c.post(f"/api/locations/{loc}/text/merge", json=body)
    assert r.status_code == 400, r.text


def test_typed_each_uses_the_types_of_each_file(client, db, settings, box):
    c, loc = client
    (box / "t").mkdir()
    (box / "t" / "mail.txt").write_text("\n".join([f"u{i}@x.com----p{i}" for i in range(20)] + ["notmail----p"]) + "\n")
    job = _job(c, db, settings, loc, "merge", **{**_each_body(typed=True), "paths": ["t"], "dest": "t"})
    assert job["state"] == "succeeded", job
    assert (box / "t" / "all.txt").read_text().splitlines() == [f"u{i}@x.com----p{i}" for i in range(20)]


def _fit_files(box):
    s = box / "fit"
    s.mkdir()
    (s / "a_good.txt").write_text("".join(f"u{i}@m.com|pw{i}|s{i}.com\n" for i in range(10)))
    (s / "b_some_bad.txt").write_text("u1@m.com|pw1|s1.com\njunk line\nu2@m.com|pw2|s2.com\n")
    (s / "c_other.txt").write_text("x1----y1\nx2----y2\n")
    return s


SHAPE = {"separator": "|", "columns": 3}


def test_merge_lists_a_file_with_no_line_of_the_structure(client, db, settings, box):
    """One structure for all, into one file: a file none of whose lines fit is skipped, not
    counted as merged; the others give their lines that fit."""
    c, loc = client
    _fit_files(box)
    job = _job(c, db, settings, loc, "merge", paths=["fit"], dest="", name="all.txt", dedupe=False,
               structure={**SHAPE, "mode": "keep"})
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["skipped"] == [["fit/c_other.txt", "no_line_fit"]] and r["skipped_count"] == 1
    assert r["skipped_why"] == {"no_line_fit": 1}
    assert r["lines_out"] == 12 and r["structure"] == 3
    assert (box / "all.txt").read_text().splitlines()[-2:] == ["u1@m.com|pw1|s1.com", "u2@m.com|pw2|s2.com"]


def test_a_file_with_no_line_of_the_structure_stays_out_of_the_trash(client, db, settings, box):
    c, loc = client
    s = _fit_files(box)
    job = _job(c, db, settings, loc, "merge", paths=["fit"], dest="", name="all.txt", dedupe=False,
               structure={**SHAPE, "mode": "keep"}, trash_sources=True)
    assert job["state"] == "succeeded", job
    assert (job["result"]["trashed"], job["result"]["trash_left"]) == (2, 1)
    assert sorted(p.name for p in s.iterdir()) == ["c_other.txt"]
    assert (s / "c_other.txt").read_text() == "x1----y1\nx2----y2\n"


def test_dropping_a_structure_skips_no_file(client, db, settings, box):
    """Dropping the lines of the structure: a file of other lines only is kept whole, and a
    file all of whose lines were dropped did what was asked: neither is listed."""
    c, loc = client
    _fit_files(box)
    job = _job(c, db, settings, loc, "merge", paths=["fit"], dest="", name="all.txt", dedupe=False,
               structure={**SHAPE, "mode": "drop"})
    assert job["state"] == "succeeded", job
    assert job["result"]["skipped"] == [] and job["result"]["skipped_why"] == {}
    assert (box / "all.txt").read_text().splitlines() == ["junk line", "x1----y1", "x2----y2"]


# -- lines of the start, middle and end of a file ---------------------------------------------
# Every file here is made by the test, in its own temporary folder.

def test_spread_takes_the_start_middle_and_end():
    rows = list(range(100))
    assert texttools.spread(rows, 100) == rows
    assert texttools.spread(rows, 10) == [0, 1, 2, 3, 48, 49, 50, 97, 98, 99]
    for wanted in range(1, 13):
        for count in range(wanted + 1, 40):
            got = texttools.spread(list(range(count)), wanted)
            # As many as wanted, none twice, in order, the first and (from 3 on) the last.
            assert len(got) == wanted and got == sorted(set(got)) and got[0] == 0
            assert wanted < 3 or got[-1] == count - 1


def _record(i: int) -> str:
    """A line of its own (its number in it), of a length that varies, with characters of 2 and
    3 bytes in UTF-8 and GB18030, so the parts start and end inside lines and characters."""
    return f"用户{i}----密码{'é' * (i % 7)}{'x' * (i % 13)}{i}"


ENCODINGS = {"utf-8": "utf-8", "utf-8-sig": "utf-8-sig", "gb18030": "gb18030",
             "utf-16-le": "utf-16", "utf-16-be": "utf-16"}


def _encoded(text: str, name: str) -> bytes:
    if name == "utf-16-le":
        return codecs.BOM_UTF16_LE + text.encode("utf-16-le")
    if name == "utf-16-be":
        return codecs.BOM_UTF16_BE + text.encode("utf-16-be")
    return text.encode(name)


@pytest.mark.parametrize("name", list(ENCODINGS))
@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("last_eol", [True, False])
def test_parts_are_whole_lines_of_the_start_middle_and_end(monkeypatch, name, eol, last_eol):
    # Read in three parts even when small, a little at a time, to cut at many places.
    monkeypatch.setattr(texttools, "_WHOLE", 0)
    monkeypatch.setattr(texttools, "_CHUNK", 64)
    rows = [_record(i) for i in range(2000)]
    data = _encoded(eol.join(rows) + (eol if last_eol else ""), name)
    encoding = detect_encoding(data[:65536])
    assert encoding == ENCODINGS[name]
    where = {row: i for i, row in enumerate(rows)}
    for wanted in (3, 7, 30, 301):
        for budget in (*range(700, 30_000, 1543), len(data) + 1):
            got, used = texttools._file_lines(io.BytesIO(data), encoding, wanted, budget)
            assert used <= budget
            # Whole lines only, each read right: every one is a line of the file.
            assert all(line in where for line in got), (wanted, budget, [x for x in got if x not in where][:3])
            at = [where[line] for line in got]
            assert at == sorted(set(at)) and len(at) <= wanted
            # Runs of lines one after the other: the first lines, some around the middle, the last.
            runs, start = [], 0
            for k in range(1, len(at) + 1):
                if k == len(at) or at[k] != at[k - 1] + 1:
                    runs.append(at[start:k])
                    start = k
            assert runs[0][0] == 0 and runs[-1][-1] == len(rows) - 1, (wanted, budget, runs)
            if len(runs) == 3:
                middle = runs[1]
                assert abs((middle[0] + middle[-1]) / 2 - len(rows) / 2) < len(rows) / 6
            if budget > len(data):
                assert len(at) == wanted  # with enough to read, as many lines as wanted
                head, _middle, tail = texttools._thirds(wanted)
                assert at[:head] == list(range(head))
                assert at[len(at) - tail:] == list(range(len(rows) - tail, len(rows)))


NOTES = [f"# exported by the old tool, note {i}: nothing here, see the end" for i in range(4000)]
RECORDS = [f"u{i}@x.com----p{i}" for i in range(30_000)]


def _long_header(box, name="dump", encoding="utf-8"):
    """A file whose first 4000 lines are notes and the rest records: before, only its first
    lines were looked at and no structure was found."""
    (box / name).mkdir()
    (box / name / "big.txt").write_bytes(_encoded("\n".join(NOTES + RECORDS) + "\n", encoding))


@pytest.mark.parametrize("encoding", ["utf-8", "gb18030", "utf-16-le"])
def test_detect_finds_the_structure_past_a_long_header(client, box, encoding):
    c, loc = client
    _long_header(box, encoding=encoding)
    # All the files by one structure: 5000 lines, a third from the start (notes only).
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["dump"]}).json()
    assert (d["found"], d["separator"], d["columns"], d["types"]) == (True, "----", 2, ["email", "text"])
    assert d["lines"] == 5000 and d["matching"] == 3333
    assert d["samples"][-1] == ["u29999@x.com", "p29999"]  # the examples come from the end too
    # Each file by its own: 500 lines of the start, middle and end of a file bigger than 256 KB.
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["dump"], "each": True}).json()
    assert d["found"] and d["none"] == 0, d
    (group,) = d["groups"]
    assert (group["separator"], group["columns"], group["types"]) == ("----", 2, ["email", "text"])
    assert group["lines"] == 500 and group["matching"] == 333


def test_merge_each_keeps_the_records_of_a_file_with_a_long_header(client, db, settings, box):
    c, loc = client
    _long_header(box)
    job = _job(c, db, settings, loc, "merge", paths=["dump"], dest="dump", name="all.txt", dedupe=False,
               structure={"each": True})
    assert job["state"] == "succeeded", job
    assert job["result"]["skipped"] == []
    assert (box / "dump" / "all.txt").read_text().splitlines() == RECORDS
