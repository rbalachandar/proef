"""Helpers shared by more than one command group."""
from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    pass


def _load_adapter(path: str, options: dict):
    from proef.core.registry import import_string

    cls = import_string(path)
    return cls(**options)
