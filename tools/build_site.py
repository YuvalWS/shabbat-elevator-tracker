"""Build the generic static site (GitHub Pages): the web page with no default server, plus the
Python code a phone runs (`phone/tracker.zip`). A visitor chooses a server, or sets up the
phone as the listener; nothing points at any particular building.

    python tools/build_site.py _site
    python tools/build_site.py --channel dev _site/dev    # the test build, beside it

A channel build (`dev`) keeps its storage apart from the main site's on the same origin: every
localStorage key gets a "dev:" prefix and the phone's IndexedDB is /data-dev. Its footer and
home-screen name say so.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

from shabbat_elevator_tracker import __version__
from shabbat_elevator_tracker.phonebundle import build_zip

WEB = Path(__file__).resolve().parents[1] / "shabbat_elevator_tracker" / "web"
CONFIG_JS = """// The generic site: no default server. The page asks where the times come from (a server's
// address, or this phone as the listener); ?api=<address> in a link chooses a server.
export const DEFAULT_API_BASE = null;
export const CHANNEL = "";
export const VERSION = {version};
export const BUILD = {build};
"""

CHANNEL_JS = """// A test build beside the main site, on the same origin: its storage is kept apart.
export const DEFAULT_API_BASE = null;
export const CHANNEL = {channel};
export const VERSION = {version};
export const BUILD = {build};
if (typeof Storage !== "undefined") {{
  const prefix = {prefix};
  const {{ getItem, setItem, removeItem }} = Storage.prototype;
  Storage.prototype.getItem = function (k) {{ return getItem.call(this, prefix + k); }};
  Storage.prototype.setItem = function (k, v) {{ return setItem.call(this, prefix + k, v); }};
  Storage.prototype.removeItem = function (k) {{ return removeItem.call(this, prefix + k); }};
}}
"""


def build(out: Path, channel: str = "") -> None:
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(WEB, out, ignore=shutil.ignore_patterns("__init__.py", "__pycache__", "*.pyc"))
    bundle = build_zip()
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    h = hashlib.sha256(__version__.encode() + bundle)
    for f in files:
        h.update(f.encode() + (out / f).read_bytes().replace(b"\r\n", b"\n"))
    build_id = h.hexdigest()[:12]  # any change is a new build, even with the same version
    if channel:
        js = CHANNEL_JS.format(channel=json.dumps(channel), prefix=json.dumps(channel + ":"),
                               version=json.dumps(__version__), build=json.dumps(build_id))
        (out / "config.js").write_text(js, encoding="utf-8")
        manifest = json.loads((out / "manifest.webmanifest").read_text(encoding="utf-8"))
        manifest["name"] += f" ({channel})"
        manifest["short_name"] += f" {channel}"
        (out / "manifest.webmanifest").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    else:
        (out / "config.js").write_text(CONFIG_JS.format(version=json.dumps(__version__), build=json.dumps(build_id)), encoding="utf-8")
    (out / "phone").mkdir()
    (out / "phone" / "tracker.zip").write_bytes(bundle)
    # what update.js compares, and the files it refreshes before reloading
    (out / "version.json").write_text(json.dumps({
        "version": __version__, "build": build_id, "files": ["./", *files, "phone/tracker.zip"]}) + "\n", encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Build the generic static site.")
    ap.add_argument("out", type=Path)
    ap.add_argument("--channel", default="", help='a test build beside the main site, e.g. "dev"')
    a = ap.parse_args()
    build(a.out, a.channel)
    print(f"built {a.out}" + (f" ({a.channel})" if a.channel else ""))
