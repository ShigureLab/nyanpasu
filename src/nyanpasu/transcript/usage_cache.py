from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from nyanpasu.safe_files import open_regular_file
from nyanpasu.transcript.codex import zstd
from nyanpasu.transcript.models import ModelUsageSnapshot
from nyanpasu.transcript.usage_logs import AgyLog, ClaudeLog, CodexLog, agy_calls, claude_calls, codex_calls

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Iterator
    from typing import BinaryIO

    from nyanpasu.transcript.usage_logs import Call

LogKey = tuple[str, str, str]  # native home, driver, thread
Signature = tuple[int, int, int, int]  # device, inode, size, mtime_ns
LOG_TYPES = {"codex": CodexLog, "claude-code": ClaudeLog, "agy": AgyLog}


@contextmanager
def usage_cache(path: Path) -> Generator[sqlite3.Connection]:
    """Keep the disposable usage index independent of the task database."""
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS logs (
                root TEXT, driver TEXT, thread TEXT,
                device INTEGER, inode INTEGER, size INTEGER, mtime INTEGER,
                position INTEGER, anchor BLOB, state BLOB,
                PRIMARY KEY (root, driver, thread)
            );
            CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY, source TEXT, data BLOB);
        """)
        yield conn


def read_snapshot(path: Path, source: str) -> ModelUsageSnapshot | None:
    if not path.exists():
        return None
    with usage_cache(path) as conn:
        row = conn.execute("SELECT data FROM snapshot WHERE source=?", (source,)).fetchone()
    if row is not None:
        try:
            return ModelUsageSnapshot.model_validate_json(row[0])
        except ValidationError:
            # The dashboard contract changed. Rebuild from per-session usage.
            return None
    return None


def write_snapshot(conn: sqlite3.Connection, source: str, snapshot: ModelUsageSnapshot) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO snapshot VALUES (1,?,?)",
        (source, snapshot.model_dump_json(exclude_computed_fields=True)),
    )


def anchor(stream: BinaryIO, position: int) -> bytes:
    """Check the last complete record boundary before treating growth as an append."""
    length = min(4096, position)
    stream.seek(position - length)
    return hashlib.sha256(stream.read(length)).digest()


def parse(state: CodexLog | ClaudeLog | AgyLog, thread: str, lines: Iterable[bytes]) -> list[Call]:
    if isinstance(state, CodexLog):
        return list(codex_calls(lines, thread, state))
    if isinstance(state, ClaudeLog):
        return list(claude_calls(lines, thread, state))
    return list(agy_calls(lines, state))


def read_log(conn: sqlite3.Connection, key: LogKey, path: Path, signature: Signature) -> list[Call]:
    home, driver, thread = key
    row = conn.execute(
        "SELECT device,inode,size,mtime,position,anchor,state FROM logs WHERE root=? AND driver=? AND thread=?", key
    ).fetchone()
    log_type = LOG_TYPES[driver]
    state = None
    compressed = path.suffix == ".zst"
    position, digest = 0, b""
    if row is not None:
        previous = row[:4]
        position, digest, data = row[4:]
        grew = previous[:2] == signature[:2] and previous[2] < signature[2]
        if previous == signature or (grew and not compressed):
            try:
                state = log_type.model_validate_json(data)
                # Rebuild pre-correlation AGY entries, including logs paused after USER_INPUT.
                if isinstance(state, AgyLog) and "turn_id" not in state.model_fields_set:
                    state = None
            except ValidationError:
                # Re-index just this log if its parser state is no longer usable.
                pass
            if state is not None and previous == signature:
                return parse(state, thread, ())

    root = Path(home)
    with open_regular_file(root, path.relative_to(root)) as stream:
        if compressed:
            state = log_type()
            position, digest = 0, b""
            with zstd.open(stream, "rb") as decoded:
                calls = parse(state, thread, decoded)
        else:
            if state is None or anchor(stream, position) != digest:
                state = log_type()
                stream.seek(0)

            def complete_lines() -> Iterator[bytes]:
                nonlocal position
                position = stream.tell()
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    position += len(line)
                    yield line

            calls = parse(state, thread, complete_lines())
            digest = anchor(stream, position)
    conn.execute(
        "INSERT OR REPLACE INTO logs VALUES (?,?,?,?,?,?,?,?,?,?)",
        (*key, *signature, position, digest, state.model_dump_json(exclude_defaults=not isinstance(state, AgyLog))),
    )
    return calls
