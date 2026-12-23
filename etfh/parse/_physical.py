"""Recognise crypto assets a fund holds directly, by the holding's printed name.

A fund that keeps bitcoin or ether in cold storage prints the asset itself
("Physical Bitcoin"), not a security. Such a row is classed ``crypto`` and the
file records a ``physical_crypto=`` note that lists the holdings as printed.
QA needs both the class and the note to count a row as a non-security line, the
mechanism physical bullion already uses (D82, D107).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = ["CRYPTO_CLASS", "crypto_note", "is_physical_crypto"]

CRYPTO_CLASS = "crypto"

# The whole name has to be "Physical" and one asset. Units of a crypto fund
# ("... Bitcoin ETF"), companies and trusts named after an asset, and a bare
# "Bitcoin" stay securities: nothing printed says the asset itself is held.
_PHYSICAL_CRYPTO = re.compile(r"physical\s+(?:bitcoin|ether(?:eum)?|solana|xrp)", re.IGNORECASE)


def is_physical_crypto(name: str) -> bool:
    """True when the whole holding name is a directly held crypto asset."""
    return _PHYSICAL_CRYPTO.fullmatch(name.strip()) is not None


def crypto_note(names: Sequence[str], asset_classes: Sequence[str]) -> str | None:
    """The ``physical_crypto=`` note for a file's rows, or ``None`` without one."""
    held = [name for name, kind in zip(names, asset_classes, strict=True) if kind == CRYPTO_CLASS]
    return f"physical_crypto={'; '.join(held)}" if held else None
