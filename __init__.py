"""Binary Ninja entry point for Autosave.

Binary Ninja imports this folder as a package under a name it chooses, so every
import below is relative.
"""

try:
    from .autosave.plugin import register as _r

    _r()
except ImportError as _exc:
    # Tolerate only a missing Binary Ninja API (tests, linters) or an import of
    # this file outside any package; a broken plugin module must surface.
    if _exc.name is not None and _exc.name.split(".")[0] not in ("binaryninja", "binaryninjaui"):
        raise
