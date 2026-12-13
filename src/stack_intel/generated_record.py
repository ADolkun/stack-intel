"""``.stack-intel/generated.toml``: what each generated text was generated from.

``doc-sync`` writes it with the texts: one entry per text, ``agents`` for the
routing region wherever it is and one per card path. An entry is ``v1:`` and 16
hex characters of a sha256 over the scheme, the generator's inputs
(``agent_card.inputs``) and the text as the check compares it
(``doc_regions.region_text``, ``doc_regions.file_text``).

A text that differs from what the running release generates is from another
release when its entry equals the digest of today's inputs and the text as it
stands: some release generated exactly that text for exactly this config, so
only the generator differs. Anything else (a changed config, an edited text, no
entry, an entry of a scheme this release does not know) is stale.

A generator that starts reading another config key needs a new scheme, and the
reader keeps the old one.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from stack_intel.doc_regions import KINDS, region_text
from stack_intel.file_reads import read_regular_file

RECORD_REL = ".stack-intel/generated.toml"
SCHEME = "v1"
HEADER = "# Written by stack-intel doc-sync: what each generated text was generated from. Do not edit.\n"

OTHER_RELEASE = "generated text from another stack-intel release; the repository has not changed since"


def digest(inputs: str, text: str) -> str:
    """The entry of ``text`` (already normalised) generated from ``inputs``."""
    data = "\0".join((SCHEME, inputs, text)).encode()
    return f"{SCHEME}:{hashlib.sha256(data).hexdigest()[:16]}"


def region_entry(inputs: str, body: str) -> str:
    return digest(inputs, region_text(body))


def read(root: Path) -> dict[str, str]:
    """The entries of the record at ``root``; none when it is missing or cannot be read, so every text that
    differs from this release's is stale."""
    try:
        data = read_regular_file(root / RECORD_REL, root)
        parsed = tomllib.loads(data.decode("utf-8-sig"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return {}
    return {key: value for key, value in parsed.items() if isinstance(value, str)}


def render(entries: Mapping[str, str]) -> str:
    return HEADER + "".join(f"{json.dumps(key)} = {json.dumps(value)}\n" for key, value in sorted(entries.items()))


def text_name(key: str) -> str:
    """An entry's text as a note names it: a region kind, or a file's path."""
    return f"the {key} region" if key in KINDS else key


def other_release_note(path: str, line: int, fix: str) -> str:
    return f"{path}:{line}: {OTHER_RELEASE}. Fix: {fix}"


def unrecorded_note(texts: Sequence[str], fix: str) -> str:
    """The note for current generated text (``path:line`` each) that the record does not hold."""
    return (
        f"{RECORD_REL}: no entry for the current generated text of {', '.join(texts)}. "
        f"Fix: {fix} once, so a later release's wording is not read as a change"
    )
