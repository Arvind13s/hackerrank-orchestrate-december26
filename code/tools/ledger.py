"""Per-case evidence ledger tracking every tool call and returned source ID."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class EvidenceLedger:
    """Records every retrieval tool call and the source IDs it returned."""

    case_id: str | None = None
    _entries: list[dict[str, Any]] = field(default_factory=list)
    _source_ids: set[str] = field(default_factory=set)

    def record(self, tool: str, args: dict[str, Any], source_ids: list[str]) -> None:
        """Append a tool call entry and register its returned source IDs."""
        clean_ids = [str(sid) for sid in dict.fromkeys(source_ids) if sid]
        self._entries.append(
            {
                "tool": tool,
                "args": dict(args),
                "source_ids": clean_ids,
            }
        )
        self._source_ids.update(clean_ids)

    def source_ids(self) -> set[str]:
        """Return the set of all source IDs observed in this ledger."""
        return set(self._source_ids)

    def entries(self) -> list[dict[str, Any]]:
        """Return a shallow copy of recorded ledger entries."""
        return list(self._entries)

    def validate_citations(self, evidence_refs: list[dict[str, Any]]) -> list[str]:
        """Return any cited source_id values not present in the ledger."""
        missing: list[str] = []
        for ref in evidence_refs:
            sid = ref.get("source_id")
            if sid and sid not in self._source_ids:
                missing.append(str(sid))
        return missing

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger state to a JSON-compatible dictionary."""
        return {
            "case_id": self.case_id,
            "entry_count": len(self._entries),
            "source_ids": sorted(self._source_ids),
            "entries": self.entries(),
        }
