"""Binary Ninja entry point for Autosave.

Binary Ninja imports this folder as a package under a name it chooses, so every
import below is relative.
"""

try:
    from .autosave.plugin import register as _r

    _r()
except ImportError as _exc:
    # Tolerate only an import of this file outside any package (tools, linters)
    # or a missing Binary Ninja API; inside Binary Ninja every other import
    # problem of the plugin must surface.
    if __package__ and (_exc.name or "").partition(".")[0] != "binaryninja":
        raise
