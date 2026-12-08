"""CLI entry point for font-exhumer."""

import importlib.util
import sys
from pathlib import Path
import sysconfig

_SCRIPT = Path(sysconfig.get_path("data")) / "share" / "font-exhumer" / "font-exhumer.py"
_spec = importlib.util.spec_from_file_location("_font_exhumer_script", _SCRIPT)
if _spec is None or _spec.loader is None:
    raise ImportError(f"Unable to load {_SCRIPT}")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
main = _module.main


if __name__ == "__main__":
    sys.exit(main())
