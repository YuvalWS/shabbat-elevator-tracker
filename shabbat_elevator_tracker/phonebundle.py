"""The Python code the phone page runs in Pyodide, as one zip (`GET /phone/tracker.zip`).

It holds this package (without the server parts and the web files) and the pure-Python
libraries the calendar needs. numpy, PyYAML and tzdata come from Pyodide itself.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import zipfile
from pathlib import Path

PACKAGE = "shabbat_elevator_tracker"
# not needed in the browser (aiohttp, ffmpeg, recording, the CLI)
SKIP_MODULES = {"server.py", "admin.py", "cli.py", "__main__.py", "recorder.py", "phonebundle.py"}
DEPENDENCIES = ("hdate", "num2words", "docopt", "astral")


def _source(name: str) -> tuple[Path, bool]:
    spec = importlib.util.find_spec(name)
    if spec is None or spec.origin is None:
        raise ModuleNotFoundError(name)
    origin = Path(spec.origin)
    return (origin.parent, True) if origin.name == "__init__.py" else (origin, False)


def build_zip() -> bytes:
    buf = io.BytesIO()
    # fixed timestamps: the same code gives the same bytes (and the same ETag)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        def add(path: Path, arc: str) -> None:
            info = zipfile.ZipInfo(arc, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, path.read_bytes())

        pkg, _ = _source(PACKAGE)
        for p in sorted(pkg.glob("*.py")):
            if p.name not in SKIP_MODULES:
                add(p, f"{PACKAGE}/{p.name}")
        for dep in DEPENDENCIES:
            path, is_pkg = _source(dep)
            if not is_pkg:
                add(path, path.name)
                continue
            for p in sorted(path.rglob("*")):
                rel = p.relative_to(path)
                if p.is_dir() or "__pycache__" in rel.parts or p.suffix in (".pyc", ".pyo"):
                    continue
                add(p, f"{dep}/{rel.as_posix()}")
    return buf.getvalue()


_cache: tuple[bytes, str] | None = None


def bundle() -> tuple[bytes, str]:
    """(zip bytes, etag), built once per process."""
    global _cache
    if _cache is None:
        data = build_zip()
        _cache = (data, '"' + hashlib.sha256(data).hexdigest()[:32] + '"')
    return _cache
