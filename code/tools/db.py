"""Read-only SQLite connection manager and ToolContext for dataset and in-memory test DBs."""
from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config import DATASET_DIR, SQLITE_FILES
from tools.ledger import EvidenceLedger


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


@dataclass
class ToolContext:
    """Holds dataset directory, SQLite connections, optional request overrides, and an EvidenceLedger."""

    dataset_dir: Path = DATASET_DIR
    ledger: EvidenceLedger = field(default_factory=EvidenceLedger)
    connections: dict[str, sqlite3.Connection] = field(default_factory=dict)
    requests_override: dict[str, dict[str, Any]] | None = None
    llm_caller: Any = None
    _owns_connections: bool = True

    def conn(self, db_name: str) -> sqlite3.Connection:
        """Return a SQLite connection with Row factory for the named database."""
        if db_name not in self.connections:
            if db_name not in SQLITE_FILES:
                raise KeyError(f"Unknown database: {db_name}")
            db_path = self.dataset_dir / SQLITE_FILES[db_name]
            self.connections[db_name] = _open_readonly_sqlite(db_path)
        con = self.connections[db_name]
        if con.row_factory is not sqlite3.Row:
            con.row_factory = sqlite3.Row
        return con

    def load_requests(self) -> dict[str, dict[str, Any]]:
        """Load scored and sample requests keyed by case_id."""
        if self.requests_override is not None:
            return self.requests_override
        out: dict[str, dict[str, Any]] = {}
        for fname in ("marketing_requests.csv", "sample_marketing_requests.csv"):
            fpath = self.dataset_dir / fname
            if not fpath.exists():
                continue
            with fpath.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    out[row["case_id"]] = dict(row)
        self.requests_override = out
        return out

    def clone_in_memory(self) -> ToolContext:
        """Copy all SQLite databases into fresh in-memory connections for isolated mutation tests."""
        mem_conns: dict[str, sqlite3.Connection] = {}
        for name in SQLITE_FILES:
            src = self.conn(name)
            dst = sqlite3.connect(":memory:", check_same_thread=False)
            src.backup(dst)
            dst.row_factory = sqlite3.Row
            mem_conns[name] = dst
        return ToolContext(
            dataset_dir=self.dataset_dir,
            ledger=EvidenceLedger(case_id=self.ledger.case_id),
            connections=mem_conns,
            requests_override=dict(self.load_requests()),
            llm_caller=self.llm_caller,
            _owns_connections=True,
        )

    def close(self) -> None:
        """Close owned SQLite connections."""
        if self._owns_connections:
            for con in self.connections.values():
                con.close()
            self.connections.clear()


_DEFAULT_CONTEXT: ToolContext | None = None


def get_default_context() -> ToolContext:
    """Return a shared default ToolContext backed by dataset/."""
    global _DEFAULT_CONTEXT
    if _DEFAULT_CONTEXT is None:
        _DEFAULT_CONTEXT = ToolContext()
    return _DEFAULT_CONTEXT
