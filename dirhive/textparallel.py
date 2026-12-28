# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Tidying large text inputs with several helper processes.

The merge reads every line through the same steps whether it runs here or in one process
(textmerge._tidy); this module only spreads the work, and the file it writes is the same,
byte for byte:

1. Reading. The files are cut into pieces of about ``textmerge.BUCKET_BYTES`` between
   lines. Each helper process gets a piece (the file itself, opened by the server, is
   passed to it), decodes it, runs every step on its lines and keeps them in a file of its
   own. When repeats are removed it also writes the key of each line, sorted into groups
   by the key's hash.
2. Repeats. Each group is gone through by one process, the pieces in their order (or
   backwards to keep the last copy), and the lines that repeat an earlier key are noted.
3. Writing. Each piece is written out without those lines, in the order of the input.
   When sorting, the lines are instead sent to ranges of the sort order (found from a
   sample), each range sorted on its own and the ranges written one after the other; when
   shuffling, to ranges picked at random, each shuffled.

Comparing, adding to a master file, joining and counting are spread the same way: each
piece's lines are read, keyed and their keys sorted into groups; each group is matched (or
counted) by one process, the pieces in their order; and the kept pieces are written out in
the input's order. Counting uses the groups of its bucket files, so that ties come out the
same. Splitting by a rule sorts each piece's lines into the rule's groups, and each group's
file is then put together by one process from its lines in each piece, in order.

Packing a zip archive (archive_pack) uses the helpers too: they deflate parts of the files,
each part from the 32 KiB before it, and the job writes the parts in order. So does a
duplicate scan (duplicates): each helper hashes some files at a time, opening them in the
location itself.

The helpers are this module run as ``python -m dirhive.textparallel``: they get only a
socket to the job and the files sent over it, none of the server's settings.
Settings: ``DIRHIVE_TEXT_WORKERS`` (helper processes for one job; 0, the default, is half
the processors; 1 does everything in the job's own process).
"""

from __future__ import annotations

import array
import bisect
import contextlib
import errno
import hashlib
import heapq
import itertools
import os
import pickle  # nosec B403 # only between the job and its own helper processes
import random
import selectors
import socket
import struct
import subprocess  # nosec B404 # starts this module as helper processes
import sys
import time
import traceback
import zlib

from . import textmerge as tm

_HEADER = struct.Struct("<QQ")  # length of a block, number of items in it
_LEN = struct.Struct("<Q")
MAX_FDS = 200  # files sent with one task
SEND_WAIT = 120  # seconds to wait for the helpers to take the files already sent
SAMPLE = 2000  # lines of each piece kept to find the ranges of a sort
_UTF16_PIECE = 4  # a UTF-16 file is read as one piece; up to this many times BUCKET_BYTES
_WINDOW = 32 * 1024  # the most a deflate stream looks back


HELPER_MEMORY = 1024 * 1024 * 1024  # about the most one helper holds (a piece, its lines and keys)


def _available_memory() -> int | None:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def workers_for(settings) -> int:
    """How many helper processes a job uses: DIRHIVE_TEXT_WORKERS, or half the processors,
    at most 64 and no more than the free memory holds."""
    wanted = int(getattr(settings, "text_workers", 0) or 0)
    if wanted:
        return wanted
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    count = min(64, cpus // 2)
    free = _available_memory()
    if free is not None:
        count = min(count, free // HELPER_MEMORY)
    return max(1, count)


# -- the steps, as the helpers run them ------------------------------------------------------


def _plain(params: dict) -> bool:
    """True when no step changes or drops a line, so they need not be run."""
    return not (params.get("trim") or params.get("drop_empty") or params.get("column")
                or params.get("replace") or params.get("filter") or params.get("check")
                or params.get("structure") or params.get("min_length") is not None
                or params.get("max_length") is not None or (params.get("case") or "none") != "none")


_COUNTS = ("duplicates", "empty", "no_column", "filtered", "by_length", "replaced", "structure", "invalid")


def _read(fd: int, offset: int, length: int) -> bytes:
    parts = []
    while length > 0:
        data = os.pread(fd, min(length, 64 * 1024 * 1024), offset)
        if not data:
            break
        parts.append(data)
        offset += len(data)
        length -= len(data)
    return b"".join(parts)


def _write_blocks(path: str, blocks: list[bytes], counts: list[int]) -> None:
    """A file of blocks with a table of where each starts, so one block is read alone."""
    with open(path, "wb") as f:
        f.write(_LEN.pack(len(blocks)))
        f.write(b"".join(_HEADER.pack(len(b), n) for b, n in zip(blocks, counts, strict=True)))
        for b in blocks:
            f.write(b)


def _read_block(path: str, index: int) -> tuple[bytes, int]:
    with open(path, "rb") as f:
        (count,) = _LEN.unpack(f.read(_LEN.size))
        table = f.read(_HEADER.size * count)
        start = _LEN.size + _HEADER.size * count
        for i in range(index):
            start += _HEADER.unpack_from(table, i * _HEADER.size)[0]
        length, items = _HEADER.unpack_from(table, index * _HEADER.size)
        f.seek(start)
        return f.read(length), items


def task_read(fds, *, pieces, params, workdir, piece_id, groups, deduping, direct, newline,
              prefix, suffix, sample, structures=None):
    """Step 1 for one piece (or several small files, one after the other). ``structures``:
    the structure of each part's file, when every file has one of its own."""
    stats = tm.Stats()
    lines: list[str] = []
    lines_in = 0
    plain = _plain(params)
    step = None if plain else tm.bulk_steps(params, stats)
    steps: dict = {}
    fits: list[list[int]] = []  # each part's lines and how many the structure step dropped
    for n, (fd, (offset, length, encoding)) in enumerate(zip(fds, pieces, strict=True)):
        if structures is not None:
            key = repr(structures[n])
            if key not in steps:
                steps[key] = tm.bulk_steps({**params, "structure": structures[n]}, stats)
            plain, step = False, steps[key]
        got = tm.decode_lines(_read(fd, offset, length), encoding)
        lines_in += len(got)
        dropped = stats.structure
        lines.extend(got if plain else step(got))
        fits.append([len(got), stats.structure - dropped])
        del got
    result = {"lines_in": lines_in, "kept": len(lines), "fits": fits, **{n: getattr(stats, n) for n in _COUNTS}}
    if direct:  # nothing more to do with these lines: write them out now
        result["bytes"] = _write_out(os.path.join(workdir, f"o-{piece_id}"), lines, newline, prefix, suffix)
        return result
    if deduping:
        idx = [array.array("I") for _ in range(groups)]
        keys: list[list[bytes]] = [[] for _ in range(groups)]
        if params.get("dedupe_key") or params.get("ignore_case"):
            for i, key in enumerate(map(tm.key_function(params), lines)):
                if key is not None:
                    g = _group_of(key, groups)
                    idx[g].append(i)
                    keys[g].append(key)
        else:  # the same for whole lines, written out: this is most of the work
            hashed = hashlib.blake2b
            for i, line in enumerate(lines):
                key = hashed(line.encode("utf-8", "surrogatepass"), digest_size=16).digest()
                g = (key[0] | key[1] << 8) % groups
                idx[g].append(i)
                keys[g].append(key)
        _write_blocks(os.path.join(workdir, f"k-{piece_id}"),
                      [idx[g].tobytes() + b"".join(keys[g]) for g in range(groups)],
                      [len(idx[g]) for g in range(groups)])
        del idx, keys
    if sample and lines:
        rng = random.Random()  # nosec B311 # only where to cut the sort into ranges
        picked = sorted(rng.sample(range(len(lines)), min(sample, len(lines))))
        result["sample"] = [(i, lines[i]) for i in picked]
    _save_lines(os.path.join(workdir, f"l-{piece_id}"), lines)
    return result


def _save_lines(path: str, lines: list[str]) -> None:
    """Lines set aside until a later step: as one text, many times quicker than a pickled
    list; that only when a replacement has put a line end into one."""
    text = "\n".join(lines)
    with open(path, "wb") as f:
        if lines and text.count("\n") == len(lines) - 1:
            f.write(b"T")
            f.write(text.encode("utf-8", "surrogatepass"))
        else:
            f.write(b"P")
            pickle.dump(lines, f, protocol=5)


def _saved_lines(path: str) -> list[str]:
    """The lines _save_lines wrote, and the file deleted."""
    with open(path, "rb") as f:
        as_text = f.read(1) == b"T"
        lines = f.read().decode("utf-8", "surrogatepass").split("\n") if as_text else \
            pickle.load(f)  # nosec B301 # written by an earlier step of this same job
    os.unlink(path)
    return lines


def task_repeats(fds, *, group, pieces, workdir, keep_last):
    """Step 2 for one group: the lines of each piece that repeat a key, in a block file."""
    seen: set[bytes] = set()
    dropped: dict[int, array.array] = {}
    order = list(reversed(pieces)) if keep_last else pieces
    total = 0
    for piece in order:
        data, n = _read_block(os.path.join(workdir, f"k-{piece}"), group)
        if not n:
            continue
        idx = array.array("I")
        idx.frombytes(data[:4 * n])
        keys = data[4 * n:]
        out = array.array("I")
        positions = range(n - 1, -1, -1) if keep_last else range(n)
        for j in positions:
            key = keys[16 * j:16 * j + 16]
            if key in seen:
                out.append(idx[j])
            else:
                seen.add(key)
        if out:
            dropped[piece] = out
            total += len(out)
    blocks = [dropped[p].tobytes() if p in dropped else b"" for p in pieces]
    _write_blocks(os.path.join(workdir, f"d-{group}"), blocks, [len(dropped.get(p, ())) for p in pieces])
    return {"duplicates": total}


def _load_lines(workdir: str, piece_id: int, position: int, groups: int) -> list[str]:
    """A piece's lines from step 1, without the repeats step 2 found (position: the piece's
    place among those step 2 went through, or -1 when repeats were not removed)."""
    lines = _saved_lines(os.path.join(workdir, f"l-{piece_id}"))
    if position < 0:
        return lines
    drop: set[int] = set()
    for g in range(groups):
        data, n = _read_block(os.path.join(workdir, f"d-{g}"), position)
        if n:
            idx = array.array("I")
            idx.frombytes(data)
            drop.update(idx)
    if drop:
        lines = [line for i, line in enumerate(lines) if i not in drop]
    return lines


def _write_out(path: str, lines: list[str], newline: str, prefix: str, suffix: str) -> int:
    if not lines:
        data = b""
    elif prefix or suffix:
        data = (newline.join(prefix + line + suffix for line in lines) + newline).encode("utf-8", "replace")
    else:
        data = (newline.join(lines) + newline).encode("utf-8", "replace")
    with open(path, "wb") as f:
        f.write(data)
    return len(data)


def task_write(fds, *, piece_id, position, groups, workdir, newline, prefix, suffix):
    """Step 3 for one piece, in the input's order."""
    lines = _load_lines(workdir, piece_id, position, groups)
    return {"lines": len(lines), "bytes": _write_out(os.path.join(workdir, f"o-{piece_id}"), lines, newline,
                                                    prefix, suffix)}


def _order_key(params: dict):
    key = tm.sort_key(bool(params.get("sort_numeric")), bool(params.get("ignore_case")))
    if params.get("sort") == "desc":
        # Ranges and lines are ordered backwards by (key, -piece, -line): equal keys stay
        # in the input's order, like a stable sort.
        return lambda piece, i, line: (key(line), -piece, -i)
    return lambda piece, i, line: (key(line), piece, i)


def task_route(fds, *, piece_id, position, groups, workdir, params, bounds, ranges, seed):
    """Step 3 when sorting or shuffling: each line of a piece sent to its range."""
    lines = _load_lines(workdir, piece_id, position, groups)
    out: list[list] = [[] for _ in range(ranges)]
    if params.get("sort") == "shuffle":
        rng = random.Random(seed)  # nosec B311 # seeded from os.urandom by the job
        for line in lines:
            out[rng.randrange(ranges)].append(line)
    else:
        order = _order_key(params)
        for i, line in enumerate(lines):
            k = order(piece_id, i, line)
            out[bisect.bisect_right(bounds, k)].append((k, line))
    _write_blocks(os.path.join(workdir, f"r-{piece_id}"),
                  [pickle.dumps(o, protocol=5) for o in out], [len(o) for o in out])
    return {"lines": len(lines)}


def task_order(fds, *, rng_id, pieces, workdir, params, newline, prefix, suffix, seed):
    """Step 4: one range sorted (or shuffled) and written out."""
    items: list = []
    for piece in pieces:
        data, n = _read_block(os.path.join(workdir, f"r-{piece}"), rng_id)
        if n:
            items.extend(pickle.loads(data))  # nosec B301 # written by step 3 of this same job
    if params.get("sort") == "shuffle":
        random.Random(seed).shuffle(items)  # nosec B311 # seeded from os.urandom by the job
        lines = items
    else:
        items.sort(key=lambda item: item[0], reverse=params.get("sort") == "desc")
        lines = [line for _, line in items]
    del items
    return {"lines": len(lines), "bytes": _write_out(os.path.join(workdir, f"o-{rng_id}"), lines, newline,
                                                    prefix, suffix)}


# -- compare, add to a master file, join, count: the helpers' side ---------------------------


def _tool_lines(fds, parts, trim: bool) -> list[str]:
    """The lines of a piece as the other text tools read them (ends removed, trimmed)."""
    lines: list[str] = []
    for fd, (offset, length, encoding) in zip(fds, parts, strict=True):
        got = tm.decode_lines(_read(fd, offset, length), encoding)
        lines.extend([line.strip() for line in got] if trim else got)
        del got
    return lines


def _group_of(key: bytes, groups: int) -> int:
    return int.from_bytes(key[:4], "little") % groups


def task_keys(fds, *, parts, trim, key, workdir, piece_id, groups):
    """The keys of the lines looked in (the other side of a comparison), by group."""
    lines = _tool_lines(fds, parts, trim)
    key_of = tm.key_function(key)
    keys: list[list[bytes]] = [[] for _ in range(groups)]
    for line in lines:
        k = key_of(line)
        if k is not None:
            keys[_group_of(k, groups)].append(k)
    _write_blocks(os.path.join(workdir, f"s-{piece_id}"), [b"".join(g) for g in keys], [len(g) for g in keys])
    return {"lines_in": len(lines)}


def task_lines(fds, *, parts, trim, key, workdir, piece_id, groups):
    """The lines kept from (or added to), with the key of each by group and the lines that
    have no key."""
    lines = _tool_lines(fds, parts, trim)
    key_of = tm.key_function(key)
    idx = [array.array("I") for _ in range(groups)]
    keys: list[list[bytes]] = [[] for _ in range(groups)]
    nokey = array.array("I")
    for i, line in enumerate(lines):
        k = key_of(line)
        if k is None:
            nokey.append(i)
            continue
        g = _group_of(k, groups)
        idx[g].append(i)
        keys[g].append(k)
    _write_blocks(os.path.join(workdir, f"k-{piece_id}"),
                  [idx[g].tobytes() + b"".join(keys[g]) for g in range(groups)], [len(i) for i in idx])
    del idx, keys
    with open(os.path.join(workdir, f"l-{piece_id}"), "wb") as f:
        pickle.dump((lines, nokey.tobytes()), f, protocol=5)
    return {"lines_in": len(lines)}


def _keyed(workdir: str, piece: int, group: int):
    """(line numbers, keys) of a piece's lines in one group, from task_lines."""
    data, n = _read_block(os.path.join(workdir, f"k-{piece}"), group)
    idx = array.array("I")
    idx.frombytes(data[:4 * n])
    return idx, data[4 * n:], n


def task_against(fds, *, group, look, keep, workdir, want_in, deduping):
    """One group: the lines of each kept piece left out, because their key is (not) among
    those looked in or, with ``deduping``, repeats an earlier one."""
    seen_look: set[bytes] = set()
    for p in look:
        data, n = _read_block(os.path.join(workdir, f"s-{p}"), group)
        seen_look.update(data[16 * j:16 * j + 16] for j in range(n))
    seen: set[bytes] = set()
    duplicates = 0
    blocks, counts = [], []
    for p in keep:
        idx, keys, n = _keyed(workdir, p, group)
        out = array.array("I")
        for j in range(n):
            k = keys[16 * j:16 * j + 16]
            if (k in seen_look) != want_in:
                out.append(idx[j])
            elif deduping:
                if k in seen:
                    out.append(idx[j])
                    duplicates += 1
                else:
                    seen.add(k)
        blocks.append(out.tobytes())
        counts.append(len(out))
    _write_blocks(os.path.join(workdir, f"d-{group}"), blocks, counts)
    return {"duplicates": duplicates}


def _load_keyed(workdir: str, piece_id: int) -> tuple[list[str], array.array]:
    path = os.path.join(workdir, f"l-{piece_id}")
    with open(path, "rb") as f:
        lines, raw = pickle.load(f)  # nosec B301 # written by task_lines of this same job
    os.unlink(path)
    nokey = array.array("I")
    nokey.frombytes(raw)
    return lines, nokey


def task_kept(fds, *, piece_id, position, groups, workdir, newline, drop_nokey):
    """A kept piece written out without the lines task_against left out."""
    lines, nokey = _load_keyed(workdir, piece_id)
    drop: set[int] = set(nokey) if drop_nokey else set()
    for g in range(groups):
        data, n = _read_block(os.path.join(workdir, f"d-{g}"), position)
        if n:
            idx = array.array("I")
            idx.frombytes(data)
            drop.update(idx)
    if drop:
        lines = [line for i, line in enumerate(lines) if i not in drop]
    return {"lines": len(lines), "bytes": _write_out(os.path.join(workdir, f"o-{piece_id}"), lines, newline, "", "")}


def task_table(fds, *, parts, trim, key, spec, take, workdir, piece_id, groups):
    """What each key of a piece adds to the lines it matches (its first line), by group."""
    from .texttools import _payload_of

    lines = _tool_lines(fds, parts, trim)
    key_of = tm.key_function(key)
    payload = _payload_of(spec, take)
    seen: set[bytes] = set()
    keys: list[list[bytes]] = [[] for _ in range(groups)]
    pays: list[list[str]] = [[] for _ in range(groups)]
    for line in lines:
        k = key_of(line)
        if k is None or k in seen:
            continue
        seen.add(k)
        g = _group_of(k, groups)
        keys[g].append(k)
        pays[g].append(payload(line))
    _write_blocks(os.path.join(workdir, f"t-{piece_id}"),
                  [b"".join(keys[g]) + pickle.dumps(pays[g], protocol=5) if keys[g] else b"" for g in range(groups)],
                  [len(k) for k in keys])
    return {"lines_in": len(lines)}


def task_match(fds, *, group, table, a, workdir):
    """One group: what is added to each line of the joined pieces that has a match."""
    found: dict[bytes, str] = {}
    for p in table:
        data, n = _read_block(os.path.join(workdir, f"t-{p}"), group)
        if not n:
            continue
        pays = pickle.loads(data[16 * n:])  # nosec B301 # written by task_table of this same job
        for j in range(n):
            found.setdefault(data[16 * j:16 * j + 16], pays[j])
    blocks, counts = [], []
    for p in a:
        idx, keys, n = _keyed(workdir, p, group)
        hit = array.array("I")
        extra: list[str] = []
        for j in range(n):
            x = found.get(keys[16 * j:16 * j + 16])
            if x is not None:
                hit.append(idx[j])
                extra.append(x)
        blocks.append(pickle.dumps((hit.tobytes(), extra), protocol=5) if hit else b"")
        counts.append(len(hit))
    _write_blocks(os.path.join(workdir, f"m-{group}"), blocks, counts)
    return {}


def task_joined(fds, *, piece_id, position, groups, workdir, newline, joiner, keep_unmatched):
    """A joined piece written out: each line with what its match adds."""
    lines, _nokey = _load_keyed(workdir, piece_id)
    hits: dict[int, str] = {}
    for g in range(groups):
        data, n = _read_block(os.path.join(workdir, f"m-{g}"), position)
        if n:
            raw, extra = pickle.loads(data)  # nosec B301 # written by task_match of this same job
            idx = array.array("I")
            idx.frombytes(raw)
            hits.update(zip(idx, extra, strict=True))
    out: list[str] = []
    for i, line in enumerate(lines):
        x = hits.get(i)
        if x is None:
            if keep_unmatched:
                out.append(line)
        else:
            out.append(f"{line}{joiner}{x}" if x else line)
    return {"lines": len(out), "matched": len(hits), "unmatched": len(lines) - len(hits),
            "bytes": _write_out(os.path.join(workdir, f"o-{piece_id}"), out, newline, "", "")}


def task_count(fds, *, parts, trim, what, ignore_case, keep_at, workdir, piece_id, groups):
    """The values of a piece counted, by group: each with its count here and the text of its
    first (and, when ``keep_at`` is 2, second) time."""
    from .texttools import _value_of

    value_of = _value_of(what)
    lines = _tool_lines(fds, parts, trim)
    chars = longest = empty = no_value = 0
    local: dict[bytes, list] = {}
    for line in lines:
        chars += len(line)
        longest = max(longest, len(line))
        if not line.strip():
            empty += 1
        value = value_of(line)
        if value is None:
            no_value += 1
            continue
        k = tm._key(value, ignore_case)
        entry = local.get(k)
        if entry is None:
            local[k] = [1, value, None]
        else:
            entry[0] += 1
            if entry[0] == 2 and keep_at == 2:
                entry[2] = value
    result = {"lines_in": len(lines), "chars": chars, "longest": longest, "empty": empty, "no_value": no_value}
    del lines
    keys: list[list[bytes]] = [[] for _ in range(groups)]
    ns = [array.array("Q") for _ in range(groups)]
    texts: list[list] = [[] for _ in range(groups)]
    for k, (n, first, second) in local.items():
        g = _group_of(k, groups)
        keys[g].append(k)
        ns[g].append(n)
        texts[g].append(first if keep_at == 1 else (first, second))
    del local
    _write_blocks(os.path.join(workdir, f"c-{piece_id}"),
                  [b"".join(keys[g]) + ns[g].tobytes() + pickle.dumps(texts[g], protocol=5) if keys[g] else b""
                   for g in range(groups)], [len(k) for k in keys])
    return result


def task_tally(fds, *, group, pieces, workdir, keep_at, top, least, save):
    """One group of values counted over every piece, in the input's order; with ``save``
    its rows written out by count (as texttools._CountTable files them)."""
    from .texttools import _EXACT, _top

    counts: dict[bytes, int] = {}
    texts: dict[bytes, str] = {}
    for p in pieces:
        data, n = _read_block(os.path.join(workdir, f"c-{p}"), group)
        if not n:
            continue
        ns = array.array("Q")
        ns.frombytes(data[16 * n:24 * n])
        tx = pickle.loads(data[24 * n:])  # nosec B301 # written by task_count of this same job
        for j in range(n):
            k = data[16 * j:16 * j + 16]
            before = counts.get(k, 0)
            counts[k] = before + ns[j]
            if before < keep_at <= before + ns[j]:
                texts[k] = tx[j] if keep_at == 1 else tx[j][1 - before]  # (first, second)
    result = {"distinct": len(counts), "repeated": sum(n - 1 for n in counts.values()),
              "best": _top(counts, texts, top, least)}
    if save:
        big: list[tuple[str, int]] = []
        slots: list[list[str]] = [[] for _ in range(_EXACT)]
        for k, n in counts.items():
            if n >= _EXACT:
                big.append((texts[k], n))
            else:
                slots[n].append(f"{texts[k]}\t{n}")
        blocks = [pickle.dumps(big, protocol=5)]
        blocks += [("\n".join(s) + "\n").encode("utf-8", "replace") if s else b"" for s in slots[1:]]
        _write_blocks(os.path.join(workdir, f"n-{group}"), blocks, [len(big)] + [len(s) for s in slots[1:]])
    return result


def task_split(fds, *, parts, rule, ext, decode, first, workdir, piece_id, max_groups):
    """The lines of a piece sorted into the groups of a split by rule, in their order and as
    they are in the file; the groups in the order they first come."""
    from .texttools import group_name, rule_key

    key_of = rule_key(rule)
    groups: dict[str, list[bytes]] = {}
    for fd, (offset, length, _encoding) in zip(fds, parts, strict=True):
        data = _read(fd, offset, length)
        if first and offset == 0 and data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        raws = data.split(b"\n")
        del data
        last = raws.pop()
        for raw in raws:
            name = group_name(key_of(tm.line_text(raw, decode).rstrip("\r\n")), ext)
            got = groups.get(name)
            if got is None:
                if len(groups) >= max_groups:
                    return {"too_many": True}
                got = groups[name] = []
            got.append(raw + b"\n")
        if last:
            name = group_name(key_of(tm.line_text(last, decode).rstrip("\r\n")), ext)
            if name not in groups and len(groups) >= max_groups:
                return {"too_many": True}
            groups.setdefault(name, []).append(last)
    names = list(groups)
    _write_blocks(os.path.join(workdir, f"p-{piece_id}"), [b"".join(groups[n]) for n in names],
                  [len(groups[n]) for n in names])
    return {"names": names, "counts": [len(groups[n]) for n in names]}


def task_gather(fds, *, name, sources, workdir):
    """One group's file of a split by rule, made in the folder sent (``fds[0]``) from its
    lines in each piece, in order."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                 dir_fd=fds[0])
    try:
        for piece, index in sources:
            data, _n = _read_block(os.path.join(workdir, f"p-{piece}"), index)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    return {}


def task_deflate(fds, *, parts, level):
    """Deflates parts of files for a zip archive (archive_pack): each part (index of its
    file in ``fds``, offset, length, last) is compressed on its own, starting from the 32 KiB
    before it, so that the parts of one file put together are one deflate stream. For each:
    (CRC-32 of its bytes, bytes read, the compressed bytes, a hash of the 32 KiB it started
    from and one of its last 32 KiB: the job checks that they agree, so that a file changed
    meanwhile is noticed)."""
    out = []
    for index, offset, length, last in parts:
        fd = fds[index]
        start = max(0, offset - _WINDOW)
        before = _read(fd, start, offset - start) if offset else b""
        data = _read(fd, offset, length)
        comp = zlib.compressobj(level, zlib.DEFLATED, -15, zdict=before) if before else \
            zlib.compressobj(level, zlib.DEFLATED, -15)
        packed = comp.compress(data) + comp.flush(zlib.Z_FINISH if last else zlib.Z_SYNC_FLUSH)
        tail = (before + data)[-_WINDOW:]
        out.append((zlib.crc32(data), len(data), packed, hashlib.blake2b(before, digest_size=16).digest(),
                    hashlib.blake2b(tail, digest_size=16).digest()))
    return out


_STORAGES: dict = {}


def task_hash(fds, *, root, files, quick):
    """Hashes files for a duplicate scan (duplicates.hash_files), opened in the location
    ``root`` the way the server opens them."""
    from .duplicates import hash_files
    from .storage.local import LocalStorage

    if root not in _STORAGES:
        _STORAGES[root] = LocalStorage(root)
    return hash_files(_STORAGES[root], files, quick)


def task_whole(fds, *, root, path, size, params, workdir, memory):
    """One file tidied on its own into the new file ``fds[0]`` (textmerge._tidy_one): its
    Stats, or the error of a file to be skipped. Says how far it is as it goes."""
    from .storage.local import LocalStorage

    if root not in _STORAGES:
        _STORAGES[root] = LocalStorage(root)
    read, told = 0, time.monotonic()

    def on_bytes(n: int) -> None:
        nonlocal read, told
        read += n
        if time.monotonic() - told > 0.5:
            _tell(read)
            told = time.monotonic()

    try:
        return {"stats": tm._tidy_one(_Alone(memory), _STORAGES[root], path, size, params, tm.Stats(),
                                      tm._FdOut(fds[0]), workdir, on_bytes)}
    except tm.SlowPattern:
        raise  # not this file's fault: the job fails
    except tm.StorageError as exc:
        return {"error": [exc.path, exc.message, exc.code, exc.status]}


def task_tidy(fds, *, root, files, total, params, stats, workdir, headers):
    """textmerge._tidy as one process does it, into the new file ``fds[0]`` (tidy_apart): the
    Stats it was given, counted on, and the number of lines written."""
    from .storage.local import LocalStorage

    read, told = 0, time.monotonic()

    def on_bytes(n: int) -> None:
        nonlocal read, told
        read += n
        if time.monotonic() - told > 0.5:
            _tell(read)
            told = time.monotonic()

    try:
        lines = tm._tidy(_Alone(0), LocalStorage(root), files, total, params, stats, tm._FdOut(fds[0]), workdir,
                         on_bytes, headers)
    except tm.SlowPattern:
        raise
    except tm.StorageError as exc:
        return {"error": [exc.path, exc.message, exc.code, exc.status]}
    return {"stats": stats, "lines": lines, "read": read}


class _Alone:
    """What the steps need of a job, in a helper that does all of them by itself."""

    alone = True

    class settings:
        text_workers = 1

    def __init__(self, memory: int):
        self.memory = memory

    def check(self) -> None:
        """A helper is stopped from outside."""


TASKS = {"read": task_read, "repeats": task_repeats, "write": task_write, "route": task_route,
         "order": task_order, "keys": task_keys, "lines": task_lines, "against": task_against,
         "kept": task_kept, "table": task_table, "match": task_match, "joined": task_joined,
         "count": task_count, "tally": task_tally, "split": task_split,
         "gather": task_gather, "deflate": task_deflate,
         "hash": task_hash, "whole": task_whole, "tidy": task_tidy}


# -- the helper processes ------------------------------------------------------------------


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    parts = []
    while n:
        data = sock.recv(min(n, 1 << 20))
        if not data:
            raise EOFError
        parts.append(data)
        n -= len(data)
    return b"".join(parts)


def _send(sock: socket.socket, obj, fds=()) -> None:
    payload = pickle.dumps(obj, protocol=5)
    socket.send_fds(sock, [b"T"], list(fds))
    sock.sendall(_LEN.pack(len(payload)) + payload)


def _recv(sock: socket.socket):
    msg, fds, _flags, _addr = socket.recv_fds(sock, 1, MAX_FDS)
    if not msg:
        for fd in fds:
            os.close(fd)
        raise EOFError
    (n,) = _LEN.unpack(_recv_exact(sock, _LEN.size))
    return pickle.loads(_recv_exact(sock, n)), fds  # nosec B301 # from the job or its own helpers


def _tell(what) -> None:
    """Sends word of a task still running to Helpers.run's ``on_word``."""
    if _SOCKET:
        _send(_SOCKET[0], ("word", what))


_SOCKET: list[socket.socket] = []


def main() -> int:
    sock = socket.socket(fileno=int(sys.argv[1]))
    _SOCKET.append(sock)
    tm.watch_patterns(float(sys.argv[2]))
    while True:
        try:
            (name, kwargs), fds = _recv(sock)
        except EOFError:
            os._exit(0)  # nothing is left to do, and taking the interpreter down takes a while
        try:
            reply = ("ok", TASKS[name](fds, **kwargs))
        except tm.TextError as exc:  # the job fails with it, as when it does this work itself
            reply = ("failed", [exc.path, exc.message, exc.code, exc.status])
        except BaseException:
            reply = ("error", traceback.format_exc(limit=8))
        finally:
            for fd in fds:
                with contextlib.suppress(OSError):
                    os.close(fd)
        _send(sock, reply)


class HelperError(RuntimeError):
    pass


class Helpers:
    """A few helper processes, each running one task at a time."""

    def __init__(self, count: int, check):
        self.check = check
        self.procs: list[tuple[subprocess.Popen, socket.socket]] = []
        env = {"PATH": os.environ.get("PATH") or os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        if os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        try:
            for _ in range(count):
                mine, theirs = socket.socketpair()
                try:
                    proc = subprocess.Popen(  # nosec B603 # this module, by the running Python
                        [sys.executable, "-P", "-m", "dirhive.textparallel", str(theirs.fileno()),
                         str(tm.PATTERN_SECONDS)],
                        pass_fds=(theirs.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        env=env, cwd="/", start_new_session=True)
                finally:
                    theirs.close()
                self.procs.append((proc, mine))
        except BaseException:
            self.close()
            raise

    def _give(self, sock: socket.socket, task, fds) -> None:
        """Sends a task. The system limits the files sent and not yet taken (to the open file
        limit, usually 1024, unless privileged): many small files reach it while the helpers
        are starting. Nothing is sent then, so wait until they have taken some."""
        until = time.monotonic() + SEND_WAIT
        while True:
            try:
                return _send(sock, task, fds)
            except OSError as exc:
                # Raised only by the first step of _send, before any of the task has gone.
                if exc.errno != errno.ETOOMANYREFS or time.monotonic() > until:
                    raise
            self.check()
            time.sleep(0.01)

    def run(self, tasks, on_done, on_word=None) -> None:
        """Runs ``tasks`` ((name, kwargs, fds, tag), as they come) and calls on_done(tag,
        result) for each, in the order they finish, and on_word(tag, what) for what one says
        meanwhile. ``tasks`` may yield None for "nothing more for now": it is asked again
        once a task has finished."""
        sel = selectors.DefaultSelector()
        idle = [sock for _, sock in self.procs]
        busy: dict[socket.socket, object] = {}
        tasks = iter(tasks)
        more = True
        try:
            while True:
                while idle and more:
                    try:
                        task = next(tasks)
                    except StopIteration:
                        more = False
                        break
                    if task is None:
                        if not busy:
                            raise HelperError("nothing to run and nothing running")
                        break
                    name, kwargs, fds, tag = task
                    sock = idle.pop()
                    self._give(sock, (name, kwargs), fds)
                    busy[sock] = tag
                    sel.register(sock, selectors.EVENT_READ)
                if not busy:
                    return
                for key, _ in sel.select(timeout=0.5):
                    sock = key.fileobj
                    try:
                        (status, result), fds = _recv(sock)
                    except EOFError:
                        raise HelperError("a helper process stopped") from None
                    for fd in fds:
                        os.close(fd)
                    if status == "word":
                        if on_word is not None:
                            on_word(busy[sock], result)
                        continue
                    sel.unregister(sock)
                    tag = busy.pop(sock)
                    idle.append(sock)
                    if status == "failed":
                        raise tm.SlowPattern if result[2] == "slow_pattern" else tm.TextError(*result)
                    if status != "ok":
                        raise HelperError(result)
                    on_done(tag, result)
                self.check()
        finally:
            sel.close()

    def close(self, kill: bool = False) -> None:
        """Stops the helpers: they end once their socket closes; with ``kill`` (the job failed
        or was cancelled) at once, whatever they are doing."""
        for proc, sock in self.procs:
            sock.close()
            if kill:
                with contextlib.suppress(OSError):
                    proc.kill()
        for proc, _ in self.procs:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.procs = []


# -- the job's side --------------------------------------------------------------------------


def _cuts(fd: int, size: int, piece: int, unit: bytes, path: str = "") -> list[tuple[int, int]]:
    """(offset, length) of pieces of about ``piece`` bytes, each ending after a line end
    (``unit``: b"\\n", or the two bytes of one in UTF-16, found only at even offsets). A piece
    is read whole by a helper: where no line ends for longer than a line may be
    (textmerge.MAX_LINE), the file is not cut and nothing reads it."""
    step = len(unit)
    out = []
    start = 0
    while start < size:
        end = start + piece
        end -= end % step
        if end >= size:
            out.append((start, size - start))
            break
        quiet = 0  # bytes since a line end, from where the piece was to end
        while True:
            window = os.pread(fd, 64 * 1024, end)
            if len(window) < step:
                end = size
                break
            at = window.find(unit)
            while at >= 0 and at % step:
                at = window.find(unit, at + 1)
            # ``end`` stays a multiple of ``step``, so no line end lies across two windows,
            # and it goes on by a whole unit at least: the last window has an end too.
            whole = len(window) - len(window) % step
            passed = at if at >= 0 else whole
            # Lines that end with "\r" alone are lines too, though no piece ends at one.
            cr = window.rfind(b"\r", 0, passed)
            quiet = passed - cr - 1 if cr >= 0 else quiet + passed
            if quiet - quiet % step > tm.MAX_LINE * step:
                raise tm.long_line(path)
            if at >= 0:
                end += at + step
                break
            end += whole
        out.append((start, end - start))
        start = end
    return out


def _utf16(encoding: str, sample: bytes) -> tuple[bytes, str]:
    """The bytes of a line end and the codec of the pieces after the first, by the encoding
    found or, for "utf-16", the byte order mark."""
    if encoding == "utf-16-le" or (encoding == "utf-16" and sample.startswith(b"\xff\xfe")):
        return b"\n\x00", "utf-16-le"
    return b"\x00\n", "utf-16-be"


def can_run(ctx, adapter, total: int) -> bool:
    from .storage.local import LocalStorage

    return total > tm.MEMORY_LIMIT and workers_for(ctx.settings) > 1 and isinstance(adapter, LocalStorage)


class _Piece:
    __slots__ = ("first_of", "handles", "id", "parts", "paths", "size")

    def __init__(self, pid: int):
        self.id = pid
        self.parts: list[tuple[int, int, str]] = []  # (offset, length, encoding)
        self.handles: list = []  # one per part, the same handle for parts of one file
        self.paths: list[str] = []  # the file of each part
        self.first_of: list[str] = []  # the files that start in this piece (for headers)
        self.size = 0


def _plan(adapter, files, stats: tm.Stats, piece_bytes: int, headers: bool, pieces: list):
    """The pieces of ``files`` in order, each added to ``pieces`` and yielded with its files
    open; a file is opened when it is reached and closed once its last piece has been sent
    (the next one asked for). Small files share a piece unless each gets a header. Files
    that cannot be read are noted in ``stats``, the rest counted there."""
    current: _Piece | None = None
    open_handles: list = []

    def new_piece() -> _Piece:
        p = _Piece(len(pieces))
        pieces.append(p)
        return p

    try:
        for path, _size in files:
            try:
                handle = adapter.open_read(path)
            except tm.StorageError as exc:
                stats.skip(path, exc.code or "unreadable")
                continue
            open_handles.append(handle)
            fd = handle.fileno()
            size = os.fstat(fd).st_size
            encoding = tm.encoding_of(handle)
            if encoding is None:
                stats.skip(path, "binary")
                open_handles.remove(handle)
                handle.close()
                continue
            stats.files += 1
            stats.encodings[encoding] = stats.encodings.get(encoding, 0) + 1
            if encoding.startswith("utf-16"):
                unit, later = _utf16(encoding, os.pread(fd, 2, 0))
            else:
                unit, later = b"\n", ("utf-8" if encoding == "utf-8-sig" else encoding)
            cuts = _cuts(fd, size, piece_bytes, unit, path)
            if current is not None and (headers or (cuts and (current.size + cuts[0][1] > piece_bytes
                                                              or len(current.parts) >= MAX_FDS))):
                yield current
                current = None
                _close_sent(open_handles, handle)
            if current is None:
                current = new_piece()
            current.first_of.append(path)
            for i, (offset, length) in enumerate(cuts):
                if i:
                    yield current
                    _close_sent(open_handles, handle)
                    current = new_piece()
                current.parts.append((offset, length, encoding if offset == 0 else later))
                current.handles.append(handle)
                current.paths.append(path)
                current.size += length
        if current is not None:
            yield current
    finally:
        for h in open_handles:
            h.close()


def tidy(ctx, adapter, files, total: int, params: dict, stats: tm.Stats, out, workdir: str, on_bytes,
         headers: bool) -> int:
    """textmerge._tidy with helper processes: the same lines written to ``out``; the number
    of lines written."""
    sort = params.get("sort") or "none"
    sorting = sort in ("asc", "desc", "shuffle")
    deduping = bool(params.get("dedupe", True))
    headers = headers and not sorting
    newline = "\r\n" if params.get("newline") == "crlf" else "\n"
    prefix, suffix = params.get("prefix") or "", params.get("suffix") or ""
    piece_bytes = max(64, tm.BUCKET_BYTES)
    count = workers_for(ctx.settings)
    groups = max(count, min(4096, -(-total // piece_bytes)))
    direct = not deduping and not sorting  # nothing to do after step 1 but write the lines
    os.makedirs(workdir, mode=0o700, exist_ok=True)

    pieces: list[_Piece] = []
    kept: dict[int, int] = {}
    samples: list = []

    shapes = params.get("structures")  # each file's structure: sent with its parts only
    sent = {k: v for k, v in params.items() if k != "structures"}

    def read_task(p: _Piece):
        return ("read", {"pieces": p.parts, "params": sent, "workdir": workdir, "piece_id": p.id,
                         "groups": groups, "deduping": deduping, "direct": direct, "newline": newline,
                         "prefix": prefix, "suffix": suffix,
                         "sample": SAMPLE if sorting and sort != "shuffle" else 0,
                         **({"structures": [shapes[path] for path in p.paths]} if shapes is not None else {})},
                [h.fileno() for h in p.handles], p)

    def read_tasks():
        for p in _plan(adapter, files, stats, piece_bytes, headers, pieces):
            yield read_task(p)

    def read_done(p: _Piece, result) -> None:
        for name in _COUNTS:
            setattr(stats, name, getattr(stats, name) + result[name])
        stats.lines_in += result["lines_in"]
        for path, (lines, dropped) in zip(p.paths, result.get("fits") or (), strict=False):
            fit = stats.fits.setdefault(path, [0, 0])
            fit[0] += lines
            fit[1] += dropped
        kept[p.id] = result["kept"]
        for i, line in result.get("sample") or ():
            samples.append((p.id, i, line))
        p.handles = []
        on_bytes(p.size)

    helpers = Helpers(count, ctx.check)
    try:
        helpers.run(read_tasks(), read_done)
        ids = [p.id for p in pieces]
        # position of each piece in the files of step 2, or -1 when repeats are kept
        position = {pid: (i if deduping else -1) for i, pid in enumerate(ids)}
        if deduping:
            found = [0]

            def repeats_done(g, result) -> None:
                found[0] += result["duplicates"]
                ctx.progress(message=f"{stats.lines_in:,} lines, removing repeats {g + 1}/{groups}")

            helpers.run((("repeats", {"group": g, "pieces": ids, "workdir": workdir,
                                      "keep_last": params.get("keep") == "last"}, [], g)
                         for g in range(groups)), repeats_done)
            stats.duplicates += found[0]
            for pid in ids:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(workdir, f"k-{pid}"))

        if not sorting:
            written = sum(kept.values())
            if not direct:
                lines = [0]

                def write_done(_pid, result) -> None:
                    lines[0] += result["lines"]

                helpers.run((("write", {"piece_id": pid, "position": position[pid], "groups": groups,
                                        "workdir": workdir, "newline": newline, "prefix": prefix,
                                        "suffix": suffix}, [], pid) for pid in ids), write_done)
                written = lines[0]
            for p in pieces:
                for path in (p.first_of if headers else ()):
                    out.write((prefix + f"==> {path} <==" + suffix + newline).encode("utf-8", "replace"))
                    written += 1
                _copy(os.path.join(workdir, f"o-{p.id}"), out, ctx.check)
            return written

        # Sorting or shuffling: ranges of the order, each made by one process.
        ranges = max(count, min(4096, -(-total // piece_bytes)))
        bounds: list = []
        if sort != "shuffle" and samples:
            order = _order_key(params)
            keys = sorted(order(pid, i, line) for pid, i, line in samples)
            bounds = [keys[len(keys) * r // ranges] for r in range(1, ranges)]
        seeds = [int.from_bytes(os.urandom(8), "little") for _ in range(len(ids) + ranges)]
        helpers.run((("route", {"piece_id": pid, "position": position[pid], "groups": groups, "workdir": workdir,
                                "params": params, "bounds": bounds, "ranges": ranges, "seed": seeds[n]}, [], pid)
                     for n, pid in enumerate(ids)),
                    lambda _pid, _r: ctx.progress(message=f"{stats.lines_in:,} lines, sorting"))
        lines = [0]

        def order_done(_r, result) -> None:
            lines[0] += result["lines"]

        helpers.run((("order", {"rng_id": r, "pieces": ids, "workdir": workdir, "params": params,
                                "newline": newline, "prefix": prefix, "suffix": suffix,
                                "seed": seeds[len(ids) + r]}, [], r) for r in range(ranges)), order_done)
        for pid in ids:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(workdir, f"r-{pid}"))
        for r in (range(ranges - 1, -1, -1) if sort == "desc" else range(ranges)):
            _copy(os.path.join(workdir, f"o-{r}"), out, ctx.check)
        return lines[0]
    except BaseException:
        helpers.close(kill=True)
        raise
    finally:
        helpers.close()


def tidy_apart(ctx, adapter, files, total: int, params: dict, stats: tm.Stats, out, workdir: str, on_bytes,
               headers: bool) -> int:
    """textmerge._tidy done by one helper process, as that process does it by itself: for
    steps with a regular expression the user wrote, which the job's own process must not
    run (textmerge.PATTERN_SECONDS). The same lines written to ``out``; their number."""
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    made = os.path.join(workdir, "apart")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(made)  # of a call before this one that did not come to its end
    fd = os.open(made, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    got: dict = {}
    told = 0

    def word(_tag, read: int) -> None:
        nonlocal told
        on_bytes(read - told)
        told = read

    try:
        task = ("tidy", {"root": adapter.root, "files": files, "total": total, "params": params, "stats": stats,
                         "workdir": os.path.join(workdir, "apart.d"), "headers": headers}, [fd], None)
        _with_helpers(1, ctx.check, lambda helpers: helpers.run([task], lambda _tag, reply: got.update(reply), word))
    finally:
        os.close(fd)
    if "error" in got:
        path, message, code, status = got["error"]
        raise tm.StorageError(path, message, code=code, status=status)
    word(None, got["read"])
    vars(stats).update(vars(got["stats"]))
    _copy(made, out, ctx.check)
    return got["lines"]


def _close_sent(open_handles: list, keep) -> None:
    """Closes the files whose pieces have all been sent (every one but ``keep``)."""
    for h in list(open_handles):
        if h is not keep:
            h.close()
            open_handles.remove(h)


def _copy(path: str, out, check) -> None:
    """Copies a written piece to the output, and deletes it."""
    with open(path, "rb") as f:
        while data := f.read(8 * 1024 * 1024):
            out.write(data)
            check()
    os.unlink(path)


# -- compare, add to a master file, join, count: the job's side ------------------------------


def _layout(ctx, total: int) -> tuple[int, int, int]:
    """Bytes per piece, helper processes and groups of keys for ``total`` bytes of input."""
    piece_bytes = max(64, tm.BUCKET_BYTES)
    count = workers_for(ctx.settings)
    return piece_bytes, count, max(count, min(4096, -(-total // piece_bytes)))


def _side(adapter, files, stats, piece_bytes, pieces, ids, name, kwargs):
    """The read tasks of one side's pieces, their ids noted in ``ids``."""
    for p in _plan(adapter, files, stats, piece_bytes, False, pieces):
        ids.append(p.id)
        yield name, {**kwargs, "parts": p.parts, "piece_id": p.id}, [h.fileno() for h in p.handles], (p, stats)


def _read_done(advance):
    def done(tag, result) -> None:
        p, stats = tag
        stats.lines_in += result["lines_in"]
        p.handles = []
        advance(p.size, result["lines_in"])
    return done


def _unlink(workdir: str, prefix: str, ids) -> None:
    for i in ids:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(workdir, f"{prefix}-{i}"))


def _with_helpers(count: int, check, work):
    helpers = Helpers(count, check)
    try:
        return work(helpers)
    except BaseException:
        helpers.close(kill=True)
        raise
    finally:
        helpers.close()


def against(ctx, adapter, keep_files, look_files, stats_keep: tm.Stats, stats_look: tm.Stats, out, *, key: dict,
            trim: bool, want_in: bool, deduping: bool, newline: str, workdir: str, advance) -> tuple[int, int]:
    """texttools._against with helper processes, the lines written to ``out``: (lines
    written, repeats left out). ``advance(bytes, lines)`` is called as pieces are read."""
    total = sum(s for _, s in keep_files) + sum(s for _, s in look_files)
    piece_bytes, count, groups = _layout(ctx, total)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    pieces: list[_Piece] = []
    look_ids: list[int] = []
    keep_ids: list[int] = []
    common = {"trim": trim, "key": key, "workdir": workdir, "groups": groups}

    def work(helpers: Helpers):
        helpers.run(itertools.chain(_side(adapter, look_files, stats_look, piece_bytes, pieces, look_ids, "keys",
                                          common),
                                    _side(adapter, keep_files, stats_keep, piece_bytes, pieces, keep_ids, "lines",
                                          common)),
                    _read_done(advance))
        found = [0, 0]

        def against_done(_g, result) -> None:
            found[0] += result["duplicates"]
            found[1] += 1
            ctx.progress(message=f"{stats_keep.lines_in + stats_look.lines_in:,} lines, matching {found[1]}/{groups}")

        helpers.run((("against", {"group": g, "look": look_ids, "keep": keep_ids, "workdir": workdir,
                                  "want_in": want_in, "deduping": deduping}, [], g) for g in range(groups)),
                    against_done)
        _unlink(workdir, "s", look_ids)
        _unlink(workdir, "k", keep_ids)
        lines = [0]
        helpers.run((("kept", {"piece_id": pid, "position": i, "groups": groups, "workdir": workdir,
                               "newline": newline, "drop_nokey": want_in}, [], pid)
                     for i, pid in enumerate(keep_ids)),
                    lambda _pid, result: lines.__setitem__(0, lines[0] + result["lines"]))
        for pid in keep_ids:
            _copy(os.path.join(workdir, f"o-{pid}"), out, ctx.check)
        return lines[0], found[0]

    return _with_helpers(count, ctx.check, work)


def join(ctx, adapter, a_files, b_files, stats_a: tm.Stats, stats_b: tm.Stats, out, *, key_a: dict, key_b: dict,
         spec_b: dict, take: str, joiner: str, keep_unmatched: bool, trim: bool, newline: str, workdir: str,
         advance) -> tuple[int, int, int]:
    """texttools.join_files with helper processes, the lines written to ``out``: (lines
    written, matched, unmatched)."""
    total = sum(s for _, s in a_files) + sum(s for _, s in b_files)
    piece_bytes, count, groups = _layout(ctx, total)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    pieces: list[_Piece] = []
    b_ids: list[int] = []
    a_ids: list[int] = []
    common = {"trim": trim, "workdir": workdir, "groups": groups}

    def work(helpers: Helpers):
        helpers.run(itertools.chain(_side(adapter, b_files, stats_b, piece_bytes, pieces, b_ids, "table",
                                          {**common, "key": key_b, "spec": spec_b, "take": take}),
                                    _side(adapter, a_files, stats_a, piece_bytes, pieces, a_ids, "lines",
                                          {**common, "key": key_a})),
                    _read_done(advance))
        n = [0]

        def match_done(_g, _result) -> None:
            n[0] += 1
            ctx.progress(message=f"{stats_a.lines_in + stats_b.lines_in:,} lines, matching {n[0]}/{groups}")

        helpers.run((("match", {"group": g, "table": b_ids, "a": a_ids, "workdir": workdir}, [], g)
                     for g in range(groups)), match_done)
        _unlink(workdir, "t", b_ids)
        _unlink(workdir, "k", a_ids)
        sums = [0, 0, 0]

        def joined_done(_pid, result) -> None:
            sums[0] += result["lines"]
            sums[1] += result["matched"]
            sums[2] += result["unmatched"]

        helpers.run((("joined", {"piece_id": pid, "position": i, "groups": groups, "workdir": workdir,
                                 "newline": newline, "joiner": joiner, "keep_unmatched": keep_unmatched}, [], pid)
                     for i, pid in enumerate(a_ids)), joined_done)
        for pid in a_ids:
            _copy(os.path.join(workdir, f"o-{pid}"), out, ctx.check)
        return sums[0], sums[1], sums[2]

    return _with_helpers(count, ctx.check, work)


def count(ctx, adapter, files, stats: tm.Stats, *, what: dict, trim: bool, ignore_case: bool, keep_at: int,
          top: int, least: int, save: bool, workdir: str, advance) -> dict:
    """The counting of texttools.count_lines with helper processes, its values grouped as
    its bucket files are, so that the result is the same. With ``save`` the rows are left
    for write_counts."""
    total = sum(s for _, s in files)
    piece_bytes, workers, _ = _layout(ctx, total)
    groups = tm.bucket_count(total)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    pieces: list[_Piece] = []
    ids: list[int] = []
    sums = {"chars": 0, "longest": 0, "empty": 0, "no_value": 0}

    def count_done(tag, result) -> None:
        for name in ("chars", "empty", "no_value"):
            sums[name] += result[name]
        sums["longest"] = max(sums["longest"], result["longest"])
        read(tag, result)

    read = _read_done(advance)

    def work(helpers: Helpers):
        helpers.run(_side(adapter, files, stats, piece_bytes, pieces, ids, "count",
                          {"trim": trim, "what": what, "ignore_case": ignore_case, "keep_at": keep_at,
                           "workdir": workdir, "groups": groups}), count_done)
        tallies: dict[int, dict] = {}

        def tally_done(g, result) -> None:
            tallies[g] = result
            ctx.progress(message=f"{stats.lines_in:,} lines, counting {len(tallies)}/{groups}")

        helpers.run((("tally", {"group": g, "pieces": ids, "workdir": workdir, "keep_at": keep_at, "top": top,
                                "least": least, "save": save}, [], g) for g in range(groups)), tally_done)
        _unlink(workdir, "c", ids)
        best: list = []
        for g in range(groups):  # in the order of the buckets, for the same ties
            best = heapq.nlargest(top, [*best, *tallies[g]["best"]], key=lambda x: x[0])
        return {**sums, "distinct": sum(t["distinct"] for t in tallies.values()),
                "repeated": sum(t["repeated"] for t in tallies.values()), "best": best, "groups": groups}

    return _with_helpers(workers, ctx.check, work)


def write_counts(workdir: str, groups: int, pending, check) -> None:
    """The rows count() left, most common first, as texttools._CountTable gives them."""
    from .texttools import _EXACT

    big: list[tuple[str, int]] = []
    for g in range(groups):
        data, n = _read_block(os.path.join(workdir, f"n-{g}"), 0)
        if n:
            big.extend(pickle.loads(data))  # nosec B301 # written by task_tally of this same job
    big.sort(key=lambda r: -r[1])
    tm.write_lines(pending, (f"{text}\t{n}" for text, n in big), "\n", check)
    del big
    for slot in range(_EXACT - 1, 0, -1):
        for g in range(groups):
            data, n = _read_block(os.path.join(workdir, f"n-{g}"), slot)
            if n:
                pending.write(data)
                check()


def split_by_rule(ctx, adapter, path: str, size: int, rule: dict, ext: str, decode: str, staging_fd: int,
                  workdir: str, on_bytes, max_groups: int) -> tuple[dict[str, int], int]:
    """The split by rule of texttools._split_by_rule with helper processes: each group's
    file made in the folder ``staging_fd``, the same as with one process. (lines in each
    group, by file name in the order they first come; lines in all)."""
    piece_bytes, count, _ = _layout(ctx, size)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    pieces: list[_Piece] = []
    found: dict[int, dict] = {}
    stats = tm.Stats()

    def tasks():
        for p in _plan(adapter, [(path, size)], stats, piece_bytes, False, pieces):
            yield ("split", {"parts": p.parts, "rule": rule, "ext": ext, "decode": decode, "first": p.id == 0,
                             "workdir": workdir, "piece_id": p.id, "max_groups": max_groups},
                   [h.fileno() for h in p.handles], p)

    def split_done(p: _Piece, result) -> None:
        if result.get("too_many"):
            raise tm.TextError(path, f"this would make more than {max_groups} files", "too_many_files", 413)
        found[p.id] = result
        p.handles = []
        on_bytes(p.size)

    def work(helpers: Helpers):
        helpers.run(tasks(), split_done)
        if stats.skipped:
            raise tm.TextError(path, "the file could not be read", stats.skipped[0][1])
        counts: dict[str, int] = {}
        sources: dict[str, list[tuple[int, int]]] = {}
        for p in pieces:
            for index, (name, n) in enumerate(zip(found[p.id]["names"], found[p.id]["counts"], strict=True)):
                if name not in counts:
                    if len(counts) >= max_groups:
                        raise tm.TextError(path, f"this would make more than {max_groups} files",
                                           "too_many_files", 413)
                    counts[name] = 0
                    sources[name] = []
                counts[name] += n
                sources[name].append((p.id, index))
        made = [0]

        def gather_done(_name, _result) -> None:
            made[0] += 1
            ctx.progress(message=f"{made[0]}/{len(counts)} files")

        helpers.run((("gather", {"name": name, "sources": src, "workdir": workdir}, [staging_fd], name)
                     for name, src in sources.items()), gather_done)
        return counts, sum(counts.values())

    return _with_helpers(count, ctx.check, work)


def split_by_length(ctx, path: str, rule: dict, staging_fd: int, workdir: str, parallel: bool,
                    most: int) -> dict[str, int]:
    """Sorts the lines of ``path``, a UTF-8 work file of the job, into a file per length made
    in the folder ``staging_fd`` ("8", "9", ... and "other"): the lines in each, by name. Only
    the ``most`` lengths with the most lines get a file; the others go to "other" too. The
    same steps with helper processes (``parallel``) or without."""
    found: dict[int, dict] = {}
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    count = workers_for(ctx.settings) if parallel else 0
    with open(path, "rb", buffering=0) as f:
        cuts = _cuts(f.fileno(), os.fstat(f.fileno()).st_size, max(64, tm.BUCKET_BYTES), b"\n")

        def tasks():
            for i, (offset, length) in enumerate(cuts):
                yield ("split", {"parts": [(offset, length, "utf-8")], "rule": rule, "ext": "", "decode": "utf-8",
                                 "first": False, "workdir": workdir, "piece_id": i, "max_groups": 1 << 40},
                       [f.fileno()], i)

        def gather(run) -> dict[str, int]:
            run(tasks(), found.__setitem__)
            lines: dict[str, int] = {}
            for i in range(len(cuts)):
                for name, n in zip(found[i]["names"], found[i]["counts"], strict=True):
                    lines[name] = lines.get(name, 0) + n
            own = set(sorted((n for n in lines if n != "other"), key=lambda n: (-lines[n], int(n)))[:most])
            counts: dict[str, int] = {}
            sources: dict[str, list[tuple[int, int]]] = {}
            for i in range(len(cuts)):
                for index, name in enumerate(found[i]["names"]):
                    target = name if name in own else "other"
                    counts[target] = counts.get(target, 0) + found[i]["counts"][index]
                    sources.setdefault(target, []).append((i, index))
            made = [0]

            def gather_done(_name, _result) -> None:
                made[0] += 1
                ctx.progress(message=f"{made[0]}/{len(counts)} files")

            run((("gather", {"name": name, "sources": src, "workdir": workdir}, [staging_fd], name)
                 for name, src in sources.items()), gather_done)
            return counts

        def here(todo, on_done) -> None:
            for name, kwargs, fds, tag in todo:
                on_done(tag, TASKS[name](fds, **kwargs))
                ctx.check()

        return _with_helpers(min(count, len(cuts)), ctx.check, lambda h: gather(h.run)) if count > 1 else gather(here)


if __name__ == "__main__":
    sys.exit(main())
