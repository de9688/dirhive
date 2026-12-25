# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Which separator is found by itself, in generated lines: the less usual ones, notes around
the records, files of several formats, and text that has no columns."""

import random

import pytest

from dirhive import texttools

import test_texttools

box = test_texttools.box
client = test_texttools.client

R = random.Random(7)
WORDS = ["the", "old", "server", "was", "moved", "to", "another", "room", "last", "week", "and", "nobody", "told",
         "us", "about", "it", "so", "we", "had", "look"]


def _word(n: int = 8) -> str:
    return "".join(R.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(n))


def _sentence() -> str:
    return " ".join(R.choice(WORDS) for _ in range(R.randint(4, 14)))


def _find(lines):
    best, _tried = texttools._find(lines)
    return (best["found"], best["separator"], best["columns"]) if best else (False, None, 0)


def _accounts(sep: str, count: int = 300) -> list[str]:
    return [sep.join((f"{_word()}@mail.com", _word(10), str(R.randint(1, 99)))) for _ in range(count)]


SEPARATORS = ["----", "---", "--", "-----", "|", "||", "|||", "::", ":::", "#", "##", "#|#", "=", "=>", "->", "~",
              "~~~", "/", "^", "*", "&", "\\", " - ", " | ", " ---- ", "｜", "、", "\t", ";", "；",
              ",", "，", ":", "："]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_separators_found_by_themselves(sep):
    found, got, columns = _find(_accounts(sep))
    # Spaces around it may stay with the columns.
    assert found and columns == 3 and got in (sep, sep.strip()), (got, columns)


@pytest.mark.parametrize("sep", ["----", "---", "|", "\t", "||", "#|#"])
@pytest.mark.parametrize("notes", ["start", "end"])
def test_columns_of_text_with_long_notes_at_one_end(client, box, sep, notes):
    c, loc = client
    text = [f"说明第{i}行 {_sentence()}" for i in range(4000)]
    rows = [f"账号{_word()}{sep}密码{_word()}" for _ in range(30_000)]
    (box / "d").mkdir()
    (box / "d" / "one.txt").write_text("\n".join(text + rows if notes == "start" else rows + text) + "\n", "utf-8")
    for body in ({"paths": ["d/one.txt"]}, {"paths": ["d"], "each": True}):
        d = c.post(f"/api/locations/{loc}/text/detect", json=body).json()
        assert d["found"], d
        got = d["groups"][0] if "groups" in d else d
        assert (got["separator"], got["columns"], got["types"]) == (sep, 2, ["text", "text"])


@pytest.mark.parametrize("lines", [
    [_sentence() for _ in range(300)],
    [f"{_sentence()}, {_sentence()}" if i % 2 else _sentence() for i in range(300)],
    [f"“{_sentence()}” —— {_word()}" if i % 3 else _sentence() for i in range(300)],
    [f"{_sentence()} -- {_sentence()}" if i % 3 else _sentence() for i in range(300)],
    [f"/home/{_word()}/{_word()}" for _ in range(300)],
    [f"https://{_word()}.com/{_word()}/{_word()}?id={i}" for i in range(300)],
    [f"2026/{i % 12 + 1:02}/{i % 28 + 1:02}" for i in range(300)],
    [f"{_word()}@mail.com" for _ in range(300)],
    [f"13{R.randint(100000000, 999999999)}" for _ in range(300)],
    [_word(16) for _ in range(300)],
    [f"{_word(3)}-{_word(4)}={_word(5)}" if i % 2 else f"{_word(4)}#{_word(4)}" for i in range(300)],
    ["-" * 40, "=" * 40, "*" * 12] * 100,
], ids=["words", "commas", "dashes", "double-hyphens", "paths", "addresses", "dates", "emails", "phones", "passwords",
        "signs", "rulers"])
def test_text_without_columns_is_not_taken_for_some(lines):
    assert _find(lines)[0] is False


def test_the_separator_inside_a_column_does_not_win():
    assert _find([f"{_word()}@x.com----{_word(4)} {_word(3)} {_word(3)}" for _ in range(200)]) == (True, "----", 2)
    assert _find([f"{_word()}|{_word()}||{i}" for i in range(200)]) == (True, "|", 4)  # an empty column
    assert _find([f"{_word()}@x.com|-|{_word()}|{i}" for i in range(200)]) == (True, "|", 4)
    assert _find([f"https://{_word()}.com/a:{_word()}:{_word()}" for _ in range(200)]) == (True, ":", 3)
    assert _find([f"root{i}:x:{i}:0::/root:/bin/sh" for i in range(200)]) == (True, ":", 7)


def test_a_pipe_column_is_not_misread_as_a_separator_after_a_double_pipe_in_a_value():
    # Some URL values contain "||", so the true pipe separator has fewer consistent rows
    # than a space split, which leaves the actual pipe as a useless middle column.
    rows = [f"android://device{i} | https://t.me/Crane_{i}" if i % 5 else
            f"android://device{i} | https://t.me/Crane_{i}||backup" for i in range(100)]
    assert _find(rows) == (True, "|", 2)


def test_a_standalone_pipe_column_is_removed_from_plain_text_rows():
    rows = [f"device-{i} | channel-{i}" if i % 5 else f"device-{i} | channel||backup-{i}" for i in range(100)]
    assert _find(rows) == (True, "|", 2)


@pytest.mark.parametrize("sep", ["\t", "||"])
def test_a_separator_between_url_scheme_and_slashes_stays_part_of_the_url(sep):
    rows = [f"https{sep}//site{i}.example{sep}user{i}{sep}pw{i}" for i in range(100)]
    found, _tried = texttools._find(rows)
    assert found and (found["separator"], found["columns"], found["types"][0]) == (sep, 3, "url")


def test_detects_url_username_password_when_username_has_spaces():
    rows = ["https://1-king-450.online/:muhammed amuri:kfw!ydt$9esah6a"] * 100
    found, _tried = texttools._find(rows)
    assert found and (found["separator"], found["columns"]) == (":", 3)
    assert found["samples"][0] == ["https://1-king-450.online/", "muhammedamuri", "kfw!ydt$9esah6a"]


def test_detect_each_detects_mixed_url_credential_rows_as_three_columns(client, box):
    c, loc = client
    (box / "url-creds").mkdir()
    for file_no in range(6):
        rows = [
            f"https://a{file_no}-{i}.example/path user{i}:pw{i}" if i % 2 == 0 else
            f"https://b{file_no}-{i}.example/:first{i} last:pw{i}"
            for i in range(40)
        ]
        (box / "url-creds" / f"{file_no}.txt").write_text("\n".join(rows) + "\n")
    response = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["url-creds"], "each": True})
    assert response.status_code == 200, response.text
    detected = response.json()
    assert detected["found"] and detected["groups"][0]["separator"] == " "
    assert detected["groups"][0]["columns"] == 3 and detected["groups"][0]["files"] == 6
    assert detected["groups"][0]["types"][0] == "url"
    assert ["https://b0-1.example/", "first1last", "pw1"] in detected["groups"][0]["samples"]


def test_detect_each_groups_pipe_records_when_values_contain_double_pipes(client, box):
    c, loc = client
    (box / "pipes").mkdir()
    for file_no in range(6):
        rows = [f"android://device{file_no}-{i} | https://t.me/Crane_{i}" if i % 5 else
                f"android://device{file_no}-{i} | https://t.me/Crane_{i}||backup" for i in range(100)]
        (box / "pipes" / f"{file_no}.txt").write_text("\n".join(rows) + "\n")
    response = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["pipes"], "each": True})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["found"] and found["groups"][0]["separator"] == "|"
    assert found["groups"][0]["columns"] == 2 and found["groups"][0]["files"] == 6


def test_space_separator_stays_two_columns_with_colons_in_credentials():
    rows = [f"https://www.dropbox.com/forgot_{i} dropbox:token:{i}" if i % 3 else
            f"https://1-king-{i}.online/:user{i} pass{i}" for i in range(100)]
    assert _find(rows) == (True, " ", 2)


def test_every_file_is_looked_at(client, box):
    c, loc = client
    (box / "m").mkdir()
    (box / "m" / "00.txt").write_text("\n".join(_accounts("|", 20_000)) + "\n")  # big, and the first
    for i in range(1, 20):
        (box / "m" / f"{i:02}.txt").write_text("\n".join(_accounts("----", 400)) + "\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"]}).json()
    assert (d["found"], d["separator"], d["columns"], d["files"], d["lines"]) == (True, "----", 3, 20, 5000)
    assert d["share"] == 0.95 and d["others"] == 1 and d["other_names"] == ["m/00.txt"]
    # What small files do not need goes to the bigger ones.
    for i in range(2, 20):
        (box / "m" / f"{i:02}.txt").write_text("\n".join(_accounts("----", 10)) + "\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["m"]}).json()
    assert d["files"] == 20 and d["lines"] == 5000 and (d["separator"], d["others"]) == ("|", 19)


def test_files_from_all_over_a_big_folder(client, box):
    c, loc = client
    (box / "many").mkdir()
    for i in range(60):
        (box / "many" / f"{i:02}.txt").write_text("\n".join(_accounts("|" if i < 7 else "----", 30)) + "\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["many"]}).json()
    assert d["files"] == 20 and (d["found"], d["separator"]) == (True, "----")


def test_two_structures_in_one_file_are_offered(client, box):
    c, loc = client
    rows = _accounts("|") + _accounts("----")
    R.shuffle(rows)
    (box / "both.txt").write_text("\n".join(rows) + "\n")
    url = f"/api/locations/{loc}/text/detect"
    d = c.post(url, json={"paths": ["both.txt"]}).json()
    assert not d["found"]
    assert {(k["separator"], k["columns"], k["share"]) for k in d["candidates"]} >= {("|", 3, 0.5), ("----", 3, 0.5)}
    d = c.post(url, json={"paths": ["both.txt"], "separator": "|"}).json()  # chosen: the user sees how many fit
    assert (d["found"], d["columns"], d["share"]) == (True, 3, 0.5)
    # A job that checks each file by itself still leaves such a file alone.
    d = c.post(url, json={"paths": ["both.txt"], "separator": "|", "each": True}).json()
    assert not d["found"] and d["none"] == 1
