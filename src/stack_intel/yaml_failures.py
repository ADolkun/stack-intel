"""Which errors of a YAML reading are the text's: PyYAML lets ``KeyError``, ``TypeError`` and more through beside
its ``YAMLError``, so the type alone cannot tell them from a bug of this project's.
"""

from __future__ import annotations

from pathlib import Path

import yaml

_PYYAML = Path(yaml.__file__).parent


def raised_by_pyyaml(exc: Exception) -> bool:
    """Whether PyYAML failed on the text. A ``RecursionError`` is the text's depth wherever the limit was met."""
    frame = exc.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    return isinstance(exc, RecursionError) or (
        frame is not None and Path(frame.tb_frame.f_code.co_filename).parent == _PYYAML
    )
