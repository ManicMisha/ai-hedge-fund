"""The desk's ledger: every signal, assessment, ticket, decision, approval, fill
and position change, in one append-only file.

Each line is a JSON record that carries the hash of the line before it, so an
edited, removed or reordered record breaks the chain. A broken chain is an
error: nothing reads a ledger it cannot verify, and nothing trades on one.

There is no update or delete. Corrections are new records.

The file lives in desk-data/ledger.jsonl (git-ignored), or under DESK_DATA_DIR.
Everything in it is simulated: paper money, paper fills.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from desk import REPO_ROOT
from desk.schemas import Message, parse

GENESIS = "0" * 64

# Every kind of record the desk writes. Anything else is refused.
KINDS = frozenset({
    # the account
    "OPEN", "DEPOSIT", "CONFIG", "HALT", "RESUME",
    # agent messages, stored as their validated text
    "SIGNAL_REPORT", "SETUP_ASSESSMENT", "TRADE_TICKET", "RISK_DECISION", "RISK_ORDER",
    "EXECUTION_REPORT", "POSITION_UPDATE", "DESK_SUMMARY", "ESCALATION",
    # the risk engine's own result, which the broker trusts (an agent's message alone is not enough)
    "RISK_RESULT",
    # the owner's decision on a ticket, and the owner's order to reduce or close a position
    "APPROVAL", "DECLINE", "OWNER_ORDER",
    # the paper broker
    "FILL", "EXIT", "PRICE", "EVENT",
})
MESSAGE_KINDS = frozenset({
    "SIGNAL_REPORT", "SETUP_ASSESSMENT", "TRADE_TICKET", "RISK_DECISION", "RISK_ORDER",
    "EXECUTION_REPORT", "POSITION_UPDATE", "DESK_SUMMARY", "ESCALATION",
})


class LedgerError(Exception):
    """The ledger is unreadable, broken or was asked to store something invalid."""


class LedgerConflict(LedgerError):
    """A guarded append found the ledger already holds what would make the record wrong."""


def data_dir() -> Path:
    return Path(os.environ.get("DESK_DATA_DIR", REPO_ROOT / "desk-data"))


def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    return str(o)


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=_default, ensure_ascii=False)


def _hash(seq: int, at: str, kind: str, data: Any, prev: str) -> str:
    body = _canonical({"seq": seq, "at": at, "kind": kind, "data": data, "prev": prev})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Record:
    seq: int
    at: datetime
    kind: str
    data: dict
    prev: str
    hash: str

    def message(self) -> Message:
        if self.kind not in MESSAGE_KINDS:
            raise LedgerError(f"record {self.seq} ({self.kind}) is not a message")
        return parse(self.data["text"])


class Ledger:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (data_dir() / "ledger.jsonl")
        self._records: list[Record] | None = None
        self._stamp: tuple[int, int] | None = None  # (size, mtime) of the file when last read

    # --- reading ---------------------------------------------------------------

    def _file_stamp(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_size, st.st_mtime_ns)

    def records(self) -> list[Record]:
        """Every record, verified. Re-read whenever the file changed, so a record
        another process wrote (a halt, a decline) is never missed. Raises
        LedgerError if the chain is broken."""
        stamp = self._file_stamp()
        if self._records is None or stamp != self._stamp:
            self._records = self._load()
            self._stamp = stamp
        return list(self._records)

    def _load(self) -> list[Record]:
        if not self.path.exists():
            return []
        out: list[Record] = []
        prev = GENESIS
        last_at: datetime | None = None
        for n, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                raise LedgerError(f"{self.path} line {n} is blank: the ledger has been edited")
            try:
                raw = json.loads(line)
                rec = Record(int(raw["seq"]), datetime.fromisoformat(raw["at"]), raw["kind"], raw["data"], raw["prev"], raw["hash"])
            except (ValueError, KeyError, TypeError) as exc:
                raise LedgerError(f"{self.path} line {n} is not a ledger record") from exc
            if rec.seq != n or rec.prev != prev or _hash(rec.seq, raw["at"], rec.kind, rec.data, rec.prev) != rec.hash:
                raise LedgerError(f"{self.path} line {n}: the hash chain is broken, so the ledger has been changed. The desk will not run on it.")
            if rec.kind not in KINDS:
                raise LedgerError(f"{self.path} line {n}: unknown record kind {rec.kind}")
            if last_at is not None and rec.at < last_at:
                raise LedgerError(f"{self.path} line {n}: records out of time order")
            out.append(rec)
            prev, last_at = rec.hash, rec.at
        return out

    def find(self, kind: str | None = None, **match: Any) -> list[Record]:
        return [r for r in self.records() if (kind is None or r.kind == kind) and all(r.data.get(k) == v for k, v in match.items())]

    def last(self, kind: str, **match: Any) -> Record | None:
        found = self.find(kind, **match)
        return found[-1] if found else None

    def __iter__(self) -> Iterator[Record]:
        return iter(self.records())

    # --- writing ----------------------------------------------------------------

    def append(self, kind: str, data: dict, at: datetime, guard=None) -> Record:
        """Add one record. `guard(records)` runs under the file lock and may return a
        reason to refuse (LedgerConflict), so a check and its write cannot be split
        by another process."""
        if kind not in KINDS:
            raise LedgerError(f"unknown record kind {kind}")
        if at.tzinfo is None:
            raise LedgerError("a record time needs a timezone")
        if kind in MESSAGE_KINDS:
            text = data.get("text", "")
            msg = parse(text)  # raises MessageError: nothing malformed reaches the ledger
            if msg.type != kind:
                raise LedgerError(f"a {kind} record holds a {msg.type} message")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                self._records = None
                records = self._load()  # re-read under the lock: another process may have written
                prev = records[-1].hash if records else GENESIS
                if guard is not None:
                    reason = guard(records)
                    if reason:
                        raise LedgerConflict(reason)
                if records and at < records[-1].at:
                    raise LedgerError(f"record time {at.isoformat()} is before the last record ({records[-1].at.isoformat()})")
                seq = len(records) + 1
                clean = json.loads(_canonical(data))
                at_s = at.isoformat()
                h = _hash(seq, at_s, kind, clean, prev)
                fh.write(json.dumps({"seq": seq, "at": at_s, "kind": kind, "data": clean, "prev": prev, "hash": h}, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                rec = Record(seq, at, kind, clean, prev, h)
                self._records = records + [rec]
                self._stamp = self._file_stamp()
                return rec
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def record_message(self, text: str, at: datetime, **extra: Any) -> Record:
        """Validate an agent message and store it. Raises MessageError if malformed."""
        msg = parse(text)
        key = {f: msg.raw.get(f) for f in ("TICKET_ID", "CANDIDATE_ID", "INSTRUMENT") if msg.raw.get(f)}
        return self.append(msg.type, {"text": msg.to_text(), **{k.lower(): v for k, v in key.items()}, **extra}, at)
