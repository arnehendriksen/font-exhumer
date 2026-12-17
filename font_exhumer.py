"""CLI entry point for font-exhumer."""

import importlib.util
import sys
from pathlib import Path
_SCRIPT = Path(__file__).with_name("font-exhumer.py")
_spec = importlib.util.spec_from_file_location("_font_exhumer_script", _SCRIPT)
if _spec is None or _spec.loader is None:
    raise ImportError(f"Unable to load {_SCRIPT}")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
main = _module.main


def __getattr__(name):
    """Expose implementation helpers without duplicating the legacy script."""
    return getattr(_module, name)


if __name__ == "__main__":
    sys.exit(main())
