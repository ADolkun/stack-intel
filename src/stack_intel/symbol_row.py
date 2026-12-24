"""One entry of the symbol table the docs check resolves names in.

Apart from ``doc_report``, which reads markdown: modules the server loads at start build these rows, and the server
starts without markdown-it.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolRow:
    name: str
    kind: str
    container: str | None
    file: str
    line: int
    language: str
    scope: str = "module"

    @property
    def location(self) -> str:
        return f"{self.file}:{self.line}"
