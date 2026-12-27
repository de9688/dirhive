# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Prefix, suffix, case and shuffling when merging; splitting by a rule; packing an
archive again (format, password, volumes, rescuing what can be read)."""

import os
import subprocess
import zipfile

import pytest

from dirhive import textmerge
from dirhive.archive_convert import damaged_files
from dirhive.jobs import Worker
from dirhive.texttools import group_name, rule_key

import test_archive_b
from test_archive_b import SECRET, ZIP_SECRET, _code, _run, _secrets_left, needs_7z
from test_archive_edit import FILES, _names_7z, _names_zip, _no_staging_left

box = test_archive_b.box  # the same fixtures
client = test_archive_b.client
MERGE = "/api/locations/{loc}/text/merge"
SPLIT = "/api/locations/{loc}/text/split"
CONVERT = "/api/locations/{loc}/archive/convert"


def _merge(c, db, settings, loc, **body):
    return _run(c, db, settings, MERGE.format(loc=loc), body)


def _split(c, db, settings, loc, **body):
    return _run(c, db, settings, SPLIT.format(loc=loc), body)


def _convert(c, db, settings, loc, **body):
    return _run(c, db, settings, CONVERT.format(loc=loc), body)


def _trash(c, loc):
    return c.get(f"/api/locations/{loc}/trash").json()["items"]


# -- merging: case, prefix and suffix, shuffling ------------------------------------------


def test_case_prefix_and_suffix(client, db, settings, box):
    c, loc = client
    (box / "w.txt").write_text("Apple\nbanana\nAPPLE\ncherry\n")
    job = _merge(c, db, settings, loc, paths=["w.txt"], name="up.txt", case="upper", prefix="> ", suffix=";")
    assert job["state"] == "succeeded", job
    # Made upper case before repeats are removed; prefix and suffix on what is written.
    assert (box / "up.txt").read_text() == "> APPLE;\n> BANANA;\n> CHERRY;\n"
    job = _merge(c, db, settings, loc, paths=["w.txt"], name="low.txt", case="lower", sort="desc", dedupe=False)
    assert (box / "low.txt").read_text().splitlines() == ["cherry", "banana", "apple", "apple"]
    for bad in ({"case": "title"}, {"prefix": "a\nb"}, {"suffix": "x" * 1001}, {"sort": "random"}):
        r = c.post(MERGE.format(loc=loc), json={"paths": ["w.txt"], "name": "x.txt", **bad})
        assert r.status_code in (400, 422), (bad, r.text)


@pytest.mark.parametrize("big", [False, True])
def test_shuffle_keeps_every_line(client, db, settings, box, monkeypatch, big):
    c, loc = client
    if big:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 3000)
    lines = [f"line {i}" for i in range(3000)]
    (box / "many.txt").write_text("\n".join(lines) + "\n")
    job = _merge(c, db, settings, loc, paths=["many.txt"], name="mixed.txt", sort="shuffle", headers=True)
    assert job["state"] == "succeeded", job
    out = (box / "mixed.txt").read_text().splitlines()
    assert sorted(out) == sorted(lines) and out != lines  # no header when shuffling
    assert not list((settings.data_dir / "tmp").glob("merge-*"))


# -- splitting by a rule ------------------------------------------------------------------


def test_rule_keys_and_names():
    first = rule_key({"rule": "first_char"})
    assert [first(x) for x in ("Apple", "  b", "9x", "中文", "")] == ["a", "b", "0-9", None, None]
    domain = rule_key({"rule": "domain"})
    assert domain("Alice@Gmail.COM:pw") == "gmail.com"
    assert domain("https://user@www.example.org:8080/x") == "www.example.org"
    assert domain("no domain here") is None and domain("a@localhost") is None
    column = rule_key({"rule": "column", "separator": "----", "field": 2})
    assert column("a----b----c") == "b" and column("a") is None and column("a---- ") is None
    assert group_name("gmail.com", ".txt") == "gmail.com.txt"
    assert group_name(None, ".txt") == "other.txt"
    assert group_name("../etc/passwd", ".txt") == "_etc_passwd.txt"
    assert group_name("other", ".txt") == "_other.txt"  # never mixed with the lines that had none
    assert group_name("a:b*c", "") == "a_b_c"


def test_split_by_domain_keeps_the_bytes(client, db, settings, box):
    c, loc = client
    data = "张三@qq.com----1\r\nbob@Gmail.com----2\nno mail\nann@gmail.com----3\nlee@qq.com----4\n"
    (box / "mail.txt").write_bytes(data.encode("gb18030"))
    job = _split(c, db, settings, loc, path="mail.txt", by="rule", rule="domain")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == "mail (split)" and r["files"] == 3 and r["lines"] == 5
    assert r["groups"][0] == ["gmail.com.txt", 2]
    folder = box / "mail (split)"
    assert sorted(os.listdir(folder)) == ["gmail.com.txt", "other.txt", "qq.com.txt"]
    assert (folder / "qq.com.txt").read_bytes() == "张三@qq.com----1\r\nlee@qq.com----4\n".encode("gb18030")
    assert (folder / "other.txt").read_bytes() == b"no mail\n"
    assert oct(os.stat(folder).st_mode & 0o777) == "0o755"
    entry = c.get(f"/api/locations/{loc}/entry", params={"path": "mail (split)/qq.com.txt"})
    assert entry.status_code == 200  # indexed
    _no_staging_left(box)


def test_split_by_first_char_and_column(client, db, settings, box):
    c, loc = client
    (box / "names.txt").write_text("apple\nBanana\navocado\n42\n中\n")
    job = _split(c, db, settings, loc, path="names.txt", by="rule", rule="first_char", name="by letter")
    assert job["state"] == "succeeded", job
    folder = box / "by letter"
    assert sorted(os.listdir(folder)) == ["0-9.txt", "a.txt", "b.txt", "other.txt"]
    assert (folder / "a.txt").read_text() == "apple\navocado\n"
    (box / "cols.txt").write_text("x:red\ny:blue\nz:red\nw\n")
    job = _split(c, db, settings, loc, path="cols.txt", by="rule", rule="column", separator=":", field=2)
    assert sorted(os.listdir(box / "cols (split)")) == ["blue.txt", "other.txt", "red.txt"]


def test_split_by_rule_refusals(client, db, settings, box, monkeypatch):
    c, loc = client
    (box / "n.txt").write_text("".join(f"{i}@d{i}.com\n" for i in range(30)))
    for bad in ({"rule": None}, {"rule": "column", "separator": ":"}, {"rule": "column", "field": 1},
                {"rule": "words"}):
        r = c.post(SPLIT.format(loc=loc), json={"path": "n.txt", "by": "rule", **bad})
        assert r.status_code in (400, 422), (bad, r.text)
    from dirhive import texttools
    monkeypatch.setattr(texttools, "MAX_GROUPS", 10)
    job = _split(c, db, settings, loc, path="n.txt", by="rule", rule="domain")
    assert job["state"] == "failed" and _code(job) == "too_many_files"
    assert not (box / "n (split)").exists()
    _no_staging_left(box)


# -- packing an archive again -------------------------------------------------------------


def test_damaged_files_from_7zip_errors():
    errors = (b"ERROR: CRC Failed : big.bin\n\nERRORS:\nUnexpected end of archive\n\n"
              b"ERROR: Data Error : docs/a b.txt\nERROR: x.7z\n")
    assert damaged_files(errors) == [("big.bin", "CRC Failed"), ("docs/a b.txt", "Data Error")]


@needs_7z
def test_convert_zip_to_7z_and_back(client, db, settings, box):
    c, loc = client
    job = _convert(c, db, settings, loc, path="plain.zip", format="7z")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == "plain (2).7z"  # plain.7z is taken
    assert r["files"] == len(FILES) and r["volumes"] == 0 and r["trashed"] == ["plain.zip"]
    assert not (box / "plain.zip").exists()
    assert _names_7z(box / r["path"]) == _names_7z(box / "plain.7z")
    job = _convert(c, db, settings, loc, path=r["path"], format="zip", replace=False, level=9)
    assert job["state"] == "succeeded", job
    assert job["result"]["path"] == "plain (2).zip" and _names_zip(box / "plain (2).zip") == sorted(FILES)
    assert (box / r["path"]).exists()
    _no_staging_left(box)


@needs_7z
def test_convert_rar_like_split_archive_into_volumes(client, db, settings, box):
    c, loc = client
    job = _convert(c, db, settings, loc, path="split.7z.001", format="7z", volume_mb=1, level=0)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["volumes"] == 1 and r["path"] == "split.7z.001"  # the old volumes went to the trash first
    big = box / "big.bin"
    big.write_bytes(os.urandom(3 * 1024 * 1024 + 5))
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/create",
               {"paths": ["big.bin"], "name": "big", "format": "zip", "level": 0})
    assert job["state"] == "succeeded", job
    job = _convert(c, db, settings, loc, path="big.zip", format="7z", volume_mb=1, level=0)
    assert job["state"] == "succeeded", job
    assert job["result"]["volumes"] == 4
    assert sorted(n for n in os.listdir(box) if n.startswith("big.7z")) == [f"big.7z.{i:03d}" for i in range(1, 5)]
    out = subprocess.run(["7z", "t", str(box / "big.7z.001")], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout
    for bad in ({"format": "zip", "volume_mb": 1}, {"volume_mb": -1}):
        r = c.post(CONVERT.format(loc=loc), json={"path": "plain.zip", **bad})
        assert r.status_code in (400, 422), (bad, r.text)


@needs_7z
def test_convert_sets_changes_and_removes_passwords(client, db, settings, box):
    c, loc = client
    job = _convert(c, db, settings, loc, path="plain.7z", new_password="new", new_password_value=SECRET,
                   replace=False)
    assert job["state"] == "succeeded", job
    locked = job["result"]["path"]
    assert job["result"]["encrypted"] and job["params"]["new_password"] is True
    listed = c.get(f"/api/locations/{loc}/archive", params={"path": locked}).json()
    assert listed["encrypted"] and listed["entries"] == []
    # Without the password it cannot be read; "keep" keeps the old one.
    job = _convert(c, db, settings, loc, path=locked, format="zip", replace=False)
    assert job["state"] == "failed" and _code(job) == "encrypted_archive"
    job = _convert(c, db, settings, loc, path=locked, password=SECRET, new_password="none", replace=False)
    assert job["state"] == "succeeded", job
    assert not job["result"]["encrypted"] and _names_7z(box / job["result"]["path"])
    job = _convert(c, db, settings, loc, path="aes.zip", password=ZIP_SECRET, format="7z")
    assert job["state"] == "succeeded", job
    assert job["result"]["encrypted"]  # kept
    out = subprocess.run(["7z", "l", "-slt", "-p" + ZIP_SECRET, str(box / job["result"]["path"])],
                         capture_output=True, text=True)
    assert "Encrypted = +" in out.stdout
    r = c.post(CONVERT.format(loc=loc), json={"path": "plain.7z", "format": "zip", "new_password": "new",
                                               "new_password_value": "密码"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_password"
    r = c.post(CONVERT.format(loc=loc), json={"path": "plain.7z", "new_password": "new"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_password"
    assert _secrets_left(settings) == []


def _damage(path, name: bytes):
    data = bytearray(path.read_bytes())
    at = data.find(name) + 80
    data[at:at + 40] = b"\0" * 40
    path.write_bytes(bytes(data))


@needs_7z
def test_rescue_leaves_out_damaged_files(client, db, settings, box, tmp_path, monkeypatch):
    import dataclasses

    from dirhive import archives

    c, loc = client
    payload = {"good.txt": b"good", "bad.bin": os.urandom(50_000), "docs/also.txt": b"fine too"}
    with zipfile.ZipFile(box / "hurt.zip", "w", zipfile.ZIP_STORED) as z:
        for name, data in payload.items():
            z.writestr(name, data)
    _damage(box / "hurt.zip", b"bad.bin")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _convert(c, db, settings, loc, path="hurt.zip", format="zip")
    assert job["state"] == "failed" and _code(job) == "archive_damaged"
    assert (box / "hurt.zip").exists()
    # Extracting leaves an entry that cannot be read out and goes on; what takes the
    # archive's place must not. Nor with several processes reading the zip.
    with monkeypatch.context() as patch:
        patch.setattr(archives, "PARALLEL_BYTES", 0)
        job = _convert(c, db, dataclasses.replace(settings, text_workers=4), loc, path="hurt.zip", format="zip")
    assert job["state"] == "failed" and _code(job) == "archive_damaged" and (box / "hurt.zip").exists()
    job = _convert(c, db, settings, loc, path="hurt.zip", format="zip", rescue=True)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["damaged"] == [["bad.bin", "CRC Failed"]] and r["damaged_count"] == 1 and r["files"] == 2
    assert _names_zip(box / "hurt.zip") == ["docs/also.txt", "good.txt"]
    assert any(i["original_path"] == "hurt.zip" for i in _trash(c, loc))
    _no_staging_left(box)


@needs_7z
def test_rescue_a_zip_cut_short(client, db, settings, box):
    c, loc = client
    payload = {"a.txt": b"aaa", "b.bin": os.urandom(40_000), "c.bin": os.urandom(40_000)}
    with zipfile.ZipFile(box / "cut.zip", "w", zipfile.ZIP_STORED) as z:
        for name, data in payload.items():
            z.writestr(name, data)
    data = (box / "cut.zip").read_bytes()
    (box / "cut.zip").write_bytes(data[:len(data) // 2])  # no central directory left
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _convert(c, db, settings, loc, path="cut.zip", format="7z", rescue=True)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert "a.txt" in _names_7z(box / r["path"]) and r["damaged_count"] >= 1
    # Nothing at all can be read: the job fails and changes nothing.
    (box / "junk.7z").write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\0" * 100)
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _convert(c, db, settings, loc, path="junk.7z", rescue=True)
    assert job["state"] == "failed" and _code(job) == "archive_unreadable"
    assert (box / "junk.7z").exists()
    _no_staging_left(box)


@needs_7z
def test_convert_drops_secrets_and_retry_asks_again(client, db, settings, box):
    c, loc = client
    job = _convert(c, db, settings, loc, path="files.7z", password="wrong", format="7z")
    assert job["state"] == "failed" and _code(job) == "wrong_password"
    assert "secret" not in job["params"] and "new_secret" not in job["params"]
    assert _secrets_left(settings) == []
    # The password went when the job ended, so a retry is given it again: without one it
    # is not queued (it could only fail), and with the right one it does the work.
    retried = c.post(f"/api/jobs/{job['id']}/retry")
    assert retried.status_code == 409 and retried.json()["error"]["code"] == "password_required"
    assert retried.json()["error"]["details"] == {"password": True}  # the new archive keeps it
    retried = c.post(f"/api/jobs/{job['id']}/retry", json={"password": SECRET})
    assert retried.status_code == 202, retried.text
    assert "secret" not in retried.json()["params"] and "new_secret" not in retried.json()["params"]
    Worker(db, settings).run_until_idle()
    again = c.get(f"/api/jobs/{retried.json()['id']}").json()
    assert again["state"] == "succeeded" and again["result"]["encrypted"], again
    out = subprocess.run(["7z", "l", "-slt", "-p" + SECRET, str(box / again["result"]["path"])],
                         capture_output=True, text=True)
    assert "Encrypted = +" in out.stdout
    assert _secrets_left(settings) == []
    # One that was unlocked a while ago is retried without asking.
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "aes.zip", "password": "wrong"})
    assert job["state"] == "failed" and _code(job) == "wrong_password"
    r = c.post(f"/api/locations/{loc}/archive/unlock", json={"path": "aes.zip", "password": ZIP_SECRET})
    assert r.status_code == 200
    retried = c.post(f"/api/jobs/{job['id']}/retry")
    assert retried.status_code == 202, retried.text
    Worker(db, settings).run_until_idle()
    assert c.get(f"/api/jobs/{retried.json()['id']}").json()["state"] == "succeeded"
    assert _secrets_left(settings) == []


@needs_7z
def test_rescue_removes_every_damaged_file(client, db, settings, box):
    """What is kept of 7-Zip's error output ends at 64 KB: the files it reported as damaged
    after that were packed into the new archive as if they were good."""
    c, loc = client
    with zipfile.ZipFile(box / "many.zip", "w", zipfile.ZIP_STORED) as z:
        z.writestr("good-first.txt", b"good")
        for n in range(700):
            z.writestr(f"bad-{n:04d}-" + "x" * 100 + ".bin", b"DAMAGE-ME-%04d" % n + b"." * 50)
        z.writestr("good-last.txt", b"fine too")
    data = bytearray((box / "many.zip").read_bytes())
    at = data.find(b"DAMAGE-ME-")
    while at >= 0:
        data[at + 20] ^= 0xFF  # in the file's data
        at = data.find(b"DAMAGE-ME-", at + 1)
    (box / "many.zip").write_bytes(bytes(data))
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _convert(c, db, settings, loc, path="many.zip", format="zip", rescue=True)
    assert job["state"] == "succeeded", job
    assert job["result"]["damaged_count"] == 700 and job["result"]["files"] == 2
    assert _names_zip(box / "many.zip") == ["good-first.txt", "good-last.txt"]
    _no_staging_left(box)


def test_damaged_file_names_are_kept_as_they_are():
    errors = (b"ERRORS:\nUnexpected end of archive\n\nERROR: CRC Failed :  lead and trail \n"
              b"ERROR: Data Error : a : b.bin\n")
    assert damaged_files(errors) == [(" lead and trail ", "CRC Failed"), ("a : b.bin", "Data Error")]


@needs_7z
def test_rescue_of_an_archive_that_cannot_be_listed_makes_no_link(client, db, settings, box, tmp_path, monkeypatch):
    """7-Zip was left to extract whatever it found in an archive that could not be listed,
    links too. It lists what it still reads of it, and is told the files of that."""
    import io
    import tarfile

    c, loc = client
    outside = tmp_path / "outside"
    outside.mkdir()
    with tarfile.open(box / "cut.tar", "w") as t:
        link = tarfile.TarInfo("way-out")
        link.type, link.linkname = tarfile.SYMTYPE, str(outside)
        t.addfile(link)
        for name, data in {"a.txt": b"aaa", "way-out/in.txt": b"through", "b.bin": os.urandom(40_000),
                           "c.bin": os.urandom(40_000)}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    data = (box / "cut.tar").read_bytes()
    (box / "cut.tar").write_bytes(data[:len(data) * 55 // 100])  # ends inside c.bin
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    assert c.get(f"/api/locations/{loc}/archive", params={"path": "cut.tar"}).status_code == 422
    removed = test_archive_b._spy_on_cleaning(monkeypatch)
    job = _convert(c, db, settings, loc, path="cut.tar", format="7z", rescue=True)
    assert job["state"] == "succeeded", job
    assert removed and not any(removed) and list(outside.iterdir()) == []
    r = job["result"]
    assert _names_7z(box / r["path"]) == ["a.txt", "b.bin"]  # nor what is below the link's name
    assert [d[0] for d in r["damaged"]] == ["c.bin"]
    # Only what the name says it is: a zip named .tar is not handed to 7-Zip to make sense of.
    with zipfile.ZipFile(box / "really-a-zip.tar", "w") as z:
        z.writestr("x.txt", b"x")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _convert(c, db, settings, loc, path="really-a-zip.tar", format="7z", rescue=True)
    assert job["state"] == "failed" and _code(job) == "archive_unreadable"
    _no_staging_left(box)
