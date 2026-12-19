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

The helpers are this module run as ``python -m dirhive.textparallel``: they get only a
socket to the job and the files sent over it, none of the server's settings.
Settings: ``DIRHIVE_TEXT_WORKERS`` (helper processes for one job; 0, the default, is half
the processors; 1 does everything in the job's own process).
"""

from __future__ import annotations

import array
import bisect
import contextlib
import os
import pickle  # nosec B403 - only between the job and its own helper processes
import random
import selectors
import socket
import struct
import subprocess  # nosec B404 - starts this module as helper processes
import sys
import traceback

from . import textmerge as tm

_HEADER = struct.Struct("<QQ")  # length of a block, number of items in it
_LEN = struct.Struct("<Q")
MAX_FDS = 200  # files sent with one task
SAMPLE = 2000  # lines of each piece kept to find the ranges of a sort
_UTF16_PIECE = 4  # a UTF-16 file is read as one piece; up to this many times BUCKET_BYTES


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


def _split_lines(data: bytes, encoding: str) -> list[str]:
    """The lines of a piece, as io.TextIOWrapper(newline=None) gives them, without ends."""
    text = data.decode(encoding, errors="replace")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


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
              prefix, suffix, sample):
    """Step 1 for one piece (or several small files, one after the other)."""
    stats = tm.Stats()
    lines: list[str] = []
    lines_in = 0
    plain = _plain(params)
    step = None if plain else tm.line_steps(params, stats)
    for fd, (offset, length, encoding) in zip(fds, pieces, strict=True):
        got = _split_lines(_read(fd, offset, length), encoding)
        lines_in += len(got)
        if plain:
            lines.extend(got)
        else:
            for line in got:
                line = step(line)
                if line is not None:
                    lines.append(line)
        del got
    result = {"lines_in": lines_in, "kept": len(lines), **{n: getattr(stats, n) for n in _COUNTS}}
    if direct:  # nothing more to do with these lines: write them out now
        result["bytes"] = _write_out(os.path.join(workdir, f"o-{piece_id}"), lines, newline, prefix, suffix)
        return result
    if deduping:
        key_of = tm.key_function(params)
        idx = [array.array("I") for _ in range(groups)]
        keys: list[list[bytes]] = [[] for _ in range(groups)]
        for i, line in enumerate(lines):
            key = key_of(line)
            if key is not None:
                g = int.from_bytes(key[:4], "little") % groups
                idx[g].append(i)
                keys[g].append(key)
        _write_blocks(os.path.join(workdir, f"k-{piece_id}"),
                      [idx[g].tobytes() + b"".join(keys[g]) for g in range(groups)],
                      [len(idx[g]) for g in range(groups)])
        del idx, keys
    if sample and lines:
        rng = random.Random()  # nosec B311 - only where to cut the sort into ranges
        picked = sorted(rng.sample(range(len(lines)), min(sample, len(lines))))
        result["sample"] = [(i, lines[i]) for i in picked]
    with open(os.path.join(workdir, f"l-{piece_id}"), "wb") as f:
        pickle.dump(lines, f, protocol=5)
    return result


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
    path = os.path.join(workdir, f"l-{piece_id}")
    with open(path, "rb") as f:
        lines = pickle.load(f)  # nosec B301 - written by step 1 of this same job
    os.unlink(path)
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
        rng = random.Random(seed)  # nosec B311 - seeded from os.urandom by the job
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
            items.extend(pickle.loads(data))  # nosec B301 - written by step 3 of this same job
    if params.get("sort") == "shuffle":
        random.Random(seed).shuffle(items)  # nosec B311 - seeded from os.urandom by the job
        lines = items
    else:
        items.sort(key=lambda item: item[0], reverse=params.get("sort") == "desc")
        lines = [line for _, line in items]
    del items
    return {"lines": len(lines), "bytes": _write_out(os.path.join(workdir, f"o-{rng_id}"), lines, newline,
                                                    prefix, suffix)}


TASKS = {"read": task_read, "repeats": task_repeats, "write": task_write, "route": task_route,
         "order": task_order}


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
    return pickle.loads(_recv_exact(sock, n)), fds  # nosec B301 - from the job or its own helpers


def main() -> int:
    sock = socket.socket(fileno=int(sys.argv[1]))
    while True:
        try:
            (name, kwargs), fds = _recv(sock)
        except EOFError:
            return 0
        try:
            reply = ("ok", TASKS[name](fds, **kwargs))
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
                    proc = subprocess.Popen(  # nosec B603 - this module, by the running Python
                        [sys.executable, "-P", "-m", "dirhive.textparallel", str(theirs.fileno())],
                        pass_fds=(theirs.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        env=env, cwd="/", start_new_session=True)
                finally:
                    theirs.close()
                self.procs.append((proc, mine))
        except BaseException:
            self.close()
            raise

    def run(self, tasks, on_done) -> None:
        """Runs ``tasks`` ((name, kwargs, fds, tag), as they come) and calls on_done(tag,
        result) for each, in the order they finish."""
        sel = selectors.DefaultSelector()
        idle = [sock for _, sock in self.procs]
        busy: dict[socket.socket, object] = {}
        tasks = iter(tasks)
        more = True
        try:
            while True:
                while idle and more:
                    try:
                        name, kwargs, fds, tag = next(tasks)
                    except StopIteration:
                        more = False
                        break
                    sock = idle.pop()
                    _send(sock, (name, kwargs), fds)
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
                    sel.unregister(sock)
                    tag = busy.pop(sock)
                    idle.append(sock)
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


def _cuts(fd: int, size: int, piece: int, unit: bytes) -> list[tuple[int, int]]:
    """(offset, length) of pieces of about ``piece`` bytes, each ending after a line end
    (``unit``: b"\\n", or the two bytes of one in UTF-16, found only at even offsets)."""
    step = len(unit)
    out = []
    start = 0
    while start < size:
        end = start + piece
        end -= end % step
        if end >= size:
            out.append((start, size - start))
            break
        while True:
            window = os.pread(fd, 64 * 1024, end)
            if len(window) < step:
                end = size
                break
            at = window.find(unit)
            while at >= 0 and at % step:
                at = window.find(unit, at + 1)
            if at >= 0:
                end += at + step
                break
            end += len(window) - len(window) % step - (step - 1 if step > 1 else 0)
            end -= end % step
        out.append((start, end - start))
        start = end
    return out


def _utf16(sample: bytes) -> tuple[bytes, str]:
    """The bytes of a line end and the codec of the pieces after the first, by the BOM."""
    if sample.startswith(b"\xff\xfe"):
        return b"\n\x00", "utf-16-le"
    return b"\x00\n", "utf-16-be"


def can_run(ctx, adapter, total: int) -> bool:
    from .storage.local import LocalStorage

    return total > tm.MEMORY_LIMIT and workers_for(ctx.settings) > 1 and isinstance(adapter, LocalStorage)


class _Piece:
    __slots__ = ("first_of", "handles", "id", "parts", "size")

    def __init__(self, pid: int):
        self.id = pid
        self.parts: list[tuple[int, int, str]] = []  # (offset, length, encoding)
        self.handles: list = []  # one per part, the same handle for parts of one file
        self.first_of: list[str] = []  # the files that start in this piece (for headers)
        self.size = 0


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

    def read_task(p: _Piece):
        return ("read", {"pieces": p.parts, "params": params, "workdir": workdir, "piece_id": p.id,
                         "groups": groups, "deduping": deduping, "direct": direct, "newline": newline,
                         "prefix": prefix, "suffix": suffix,
                         "sample": SAMPLE if sorting and sort != "shuffle" else 0},
                [h.fileno() for h in p.handles], p)

    def read_tasks():
        """The pieces in order, each file opened when it is reached and closed once its last
        piece is sent; small files share a piece unless each gets a header."""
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
                sample = os.pread(fd, tm._SAMPLE, 0)
                encoding = tm.detect_encoding(sample)
                if encoding is None:
                    stats.skip(path, "binary")
                    open_handles.remove(handle)
                    handle.close()
                    continue
                stats.files += 1
                stats.encodings[encoding] = stats.encodings.get(encoding, 0) + 1
                if encoding == "utf-16":
                    unit, later = _utf16(sample)
                else:
                    unit, later = b"\n", ("utf-8" if encoding == "utf-8-sig" else encoding)
                cuts = _cuts(fd, size, piece_bytes, unit)
                if current is not None and (headers or (cuts and (current.size + cuts[0][1] > piece_bytes
                                                                  or len(current.parts) >= MAX_FDS))):
                    yield read_task(current)
                    current = None
                    _close_sent(open_handles, handle)
                if current is None:
                    current = new_piece()
                current.first_of.append(path)
                for i, (offset, length) in enumerate(cuts):
                    if i:
                        yield read_task(current)
                        _close_sent(open_handles, handle)
                        current = new_piece()
                    current.parts.append((offset, length, encoding if offset == 0 else later))
                    current.handles.append(handle)
                    current.size += length
            if current is not None:
                yield read_task(current)
        finally:
            for h in open_handles:
                h.close()

    def read_done(p: _Piece, result) -> None:
        for name in _COUNTS:
            setattr(stats, name, getattr(stats, name) + result[name])
        stats.lines_in += result["lines_in"]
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


if __name__ == "__main__":
    sys.exit(main())
