"""Build the generic static site (GitHub Pages): the web page with no default server, plus the
Python code a phone runs (`phone/tracker.zip`). A visitor chooses a server, or sets up the
phone as the listener; nothing points at any particular building.

    python tools/build_site.py _site
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from shabbat_elevator_tracker.phonebundle import build_zip

WEB = Path(__file__).resolve().parents[1] / "shabbat_elevator_tracker" / "web"
CONFIG_JS = """// The generic site: no default server. The page asks where the times come from (a server's
// address, or this phone as the listener); ?api=<address> in a link chooses a server.
export const DEFAULT_API_BASE = null;
"""


def build(out: Path) -> None:
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(WEB, out, ignore=shutil.ignore_patterns("__init__.py", "__pycache__", "*.pyc"))
    (out / "config.js").write_text(CONFIG_JS, encoding="utf-8")
    (out / "phone").mkdir()
    (out / "phone" / "tracker.zip").write_bytes(build_zip())
    (out / ".nojekyll").write_text("", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python tools/build_site.py <output dir>")
    build(Path(sys.argv[1]))
    print(f"built {sys.argv[1]}")
