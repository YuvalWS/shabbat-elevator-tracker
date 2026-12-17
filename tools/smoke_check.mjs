// The checks shared by tools/pyodide_smoke.mjs (Node) and tools/browser_smoke.mjs (desktop
// Chrome) on the JSON line of tools/phone_smoke.py: what it must show by itself, and that it is
// the same as the CPython run.

const close = (a, b) => a.length === b.length && a.every((s, i) => Math.abs(s - b[i]) < 0.05);

/** A list of problems (empty: all good). `ref` is the CPython result, if there is one. */
export function smokeProblems(out, ref) {
  const p = [];
  if (!out.learned) p.push("nothing learned");
  if (!out.valid) p.push("no valid prediction after learning");
  if (out.syncs.length < 3) p.push(`only ${out.syncs.length} syncs after learning`);
  for (const f of ["learned-config.yaml", "learned.json"]) if (!out.export.includes(f)) p.push(`backup without ${f}`);
  if (out.feature_segments < 9) p.push(`only ${out.feature_segments} feature segments`);
  if (!String(out.restored).startsWith("backup restored")) p.push(`restore: ${out.restored}`);
  const m = out.moved;
  if (!m || m.rechecks[0] !== true) p.push("the moved phone did not learn the new level");
  else if (m.syncs.length < 2) p.push(`moved phone: only ${m.syncs.length} syncs after the re-check`);
  if (ref) {
    if (JSON.stringify(ref.learned) !== JSON.stringify(out.learned)) p.push("learned something else than CPython");
    if (!close(ref.syncs, out.syncs)) p.push("syncs differ from CPython");
    if (ref.moved && m && (ref.moved.threshold_db !== m.threshold_db || !close(ref.moved.syncs, m.syncs))) {
      p.push("the moved phone differs from CPython");
    }
  }
  return p;
}
