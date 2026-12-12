// Runs tools/phone_smoke.py inside Pyodide (the WebAssembly Python the phone page uses), with
// the same Python bundle the server hands to phones, and compares it with CPython.
//
//   npm install --prefix <dir> pyodide@314.0.8     (once, outside the repo)
//   python -c "from shabbat_elevator_tracker.phonebundle import build_zip as b; open('<dir>/tracker.zip','wb').write(b())"
//   NODE_PATH=<dir>/node_modules node tools/pyodide_smoke.mjs <dir>/tracker.zip [cpython.json]
//
// Keep the Pyodide version equal to PYODIDE in shabbat_elevator_tracker/web/phone-worker.js.

import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { loadPyodide } = require("pyodide");

const [zipPath, cpythonPath] = process.argv.slice(2);
if (!zipPath) {
  console.error("usage: node tools/pyodide_smoke.mjs <tracker.zip> [cpython.json]");
  process.exit(2);
}
const here = dirname(fileURLToPath(import.meta.url));
const t0 = performance.now();
const py = await loadPyodide();
await py.loadPackage(["numpy", "pyyaml", "tzdata"]);
py.unpackArchive(new Uint8Array(readFileSync(zipPath)), "zip", { extractDir: "/lib/tracker" });
py.FS.writeFile("/lib/tracker/phone_smoke.py", readFileSync(join(here, "phone_smoke.py")));
py.runPython("import sys; sys.path.insert(0, '/lib/tracker')");
console.error(`pyodide ready in ${Math.round(performance.now() - t0)} ms`);
const out = JSON.parse(py.runPython("import json, phone_smoke; json.dumps(phone_smoke.run())"));
console.log(JSON.stringify(out));
let ok = !!out.learned && out.valid && out.syncs.length >= 3
  && out.export.includes("learned-config.yaml") && out.export.includes("learned.json")
  && out.feature_segments >= 9 && out.restored.startsWith("backup restored");
if (cpythonPath) {
  const ref = JSON.parse(readFileSync(cpythonPath, "utf8"));
  const same = JSON.stringify(ref.learned) === JSON.stringify(out.learned)
    && ref.syncs.length === out.syncs.length
    && ref.syncs.every((s, i) => Math.abs(s - out.syncs[i]) < 0.05);
  console.error(same ? "same result as CPython" : "DIFFERENT from CPython: " + JSON.stringify(ref));
  ok = ok && same;
}
process.exit(ok ? 0 : 1);
