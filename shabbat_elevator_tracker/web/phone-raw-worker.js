// Phone mode, the raw recording (off unless started by hand, see phone-raw.js): writes what the
// microphone hears to this browser's private files (OPFS) as 16-bit mono WAVs, named like the
// server's recorder names them (<epoch ms of the first sample>.wav), so `replay` and `calibrate`
// read them as they are.
// A worker of its own, so a tracker that crashes or restarts does not touch the recording. What
// can be lost is small: a file closes every SEGMENT_SECONDS, an open one is flushed with a
// correct header every FLUSH_SECONDS, and one cut short is repaired at the next start.

import { crc32, groupFiles, readWavHeader, WAV_HEADER, wavHeader, wholeBytes, zipParts } from "./phone-raw-format.js";

const SEGMENT_SECONDS = 600;
const FLUSH_SECONDS = 5;
const RETRY_SECONDS = 10; // after a write that failed
const SPACE_CHECK_MS = 60000;
const MIN_FREE = 300e6; // stop here: the tracker needs its own storage
const ZIP_MAX = 1e9;
const NAME = /^(\d{12,14})\.wav$/;

let dir = null;
let on = false;
let cur = null; // the open file: {name, h (sync handle), rate, bytes, flushed}
const files = new Map(); // name -> {name, ms, rate, bytes (of samples)}
let error = "";
let full = false;
let retryAt = 0;
let free = null;
let spaceAt = 0;

const post = (m) => self.postMessage(m);

function status() {
  const all = [...files.values()].filter((f) => f.bytes > 0);
  post({
    type: "status", on, error, full, free, files: all.length,
    bytes: all.reduce((n, f) => n + f.bytes, 0),
    seconds: all.reduce((n, f) => n + f.bytes / 2 / f.rate, 0),
  });
}

async function checkSpace() {
  spaceAt = Date.now();
  try {
    const e = await navigator.storage.estimate();
    free = Math.max(0, e.quota - e.usage);
  } catch { free = null; }
  return free === null || free > MIN_FREE;
}

async function open(name) {
  dir = await (await navigator.storage.getDirectory()).getDirectoryHandle(name, { create: true });
  const found = [];
  for await (const [n, h] of dir.entries()) if (h.kind === "file" && NAME.test(n)) found.push([n, h]);
  for (const [n, fh] of found) {
    let h;
    try { h = await fh.createSyncAccessHandle(); } catch { continue; } // another tab records into it
    let empty = false;
    try {
      const b = new Uint8Array(WAV_HEADER);
      h.read(b, { at: 0 });
      const head = readWavHeader(b);
      const bytes = wholeBytes(h.getSize());
      if (!head || !bytes) empty = true;
      else {
        if (head.dataBytes !== bytes) { // cut short: the header is older than the sound
          h.truncate(WAV_HEADER + bytes);
          h.write(wavHeader(head.rate, bytes), { at: 0 });
          h.flush();
        }
        files.set(n, { name: n, ms: Number(NAME.exec(n)[1]), rate: head.rate, bytes });
      }
    } finally { h.close(); }
    if (empty) await dir.removeEntry(n).catch(() => {});
  }
  await checkSpace();
}

function flush() {
  if (!cur) return;
  cur.h.write(wavHeader(cur.rate, cur.bytes), { at: 0 });
  cur.h.flush();
  cur.flushed = cur.bytes;
}

function closeFile() {
  if (!cur) return;
  const c = cur;
  try {
    c.h.truncate(WAV_HEADER + c.bytes);
    flush();
  } finally {
    cur = null;
    c.h.close();
  }
}

async function openFile(tFirst, rate) {
  let ms = Math.round(tFirst * 1000);
  while (files.has(`${ms}.wav`)) ms++;
  const name = `${ms}.wav`;
  const h = await (await dir.getFileHandle(name, { create: true })).createSyncAccessHandle();
  cur = { name, h, rate, bytes: 0, flushed: 0 };
  h.truncate(0);
  write(wavHeader(rate, 0), 0);
  files.set(name, { name, ms, rate, bytes: 0 });
}

function write(bytes, at) {
  if (cur.h.write(bytes, { at }) !== bytes.byteLength) throw new DOMException("the storage is full", "QuotaExceededError");
}

async function audio({ pcm, tFirst, newSession, rate }) {
  if (!on || !dir) return;
  try {
    if (cur && (newSession || cur.rate !== rate || cur.bytes >= SEGMENT_SECONDS * rate * 2)) closeFile();
    if (tFirst < retryAt) return;
    if (Date.now() - spaceAt > SPACE_CHECK_MS && !(await checkSpace())) {
      stopFull();
      return;
    }
    const opened = !cur;
    if (opened) await openFile(tFirst, rate);
    write(new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength), WAV_HEADER + cur.bytes);
    cur.bytes += pcm.byteLength;
    files.get(cur.name).bytes = cur.bytes;
    if (cur.bytes - cur.flushed >= FLUSH_SECONDS * rate * 2 || opened) {
      flush();
      error = "";
      status();
    }
  } catch (e) {
    try { closeFile(); } catch { /* repaired at the next start */ }
    if (e && e.name === "QuotaExceededError") { stopFull(); return; }
    error = String(e && e.message || e);
    retryAt = tFirst + RETRY_SECONDS; // then a new file
    status();
  }
}

function stopFull() {
  on = false;
  full = true;
  try { closeFile(); } catch { /* repaired at the next start */ }
  status();
}

/** The recording as zips (Blobs over the files on the disk). The open file is closed first; the
 *  next sound goes on in a new one, with no gap. */
async function zips(info) {
  closeFile();
  const list = [...files.values()].filter((f) => f.bytes > 0).sort((a, b) => a.ms - b.ms)
    .map((f) => ({ ...f, size: f.bytes + WAV_HEADER }));
  const out = [];
  for (const group of groupFiles(list, ZIP_MAX)) {
    const entries = [];
    for (const f of group) {
      const body = await (await dir.getFileHandle(f.name)).getFile();
      let crc = 0;
      const r = body.stream().getReader();
      for (;;) {
        const { done, value } = await r.read();
        if (done) break;
        crc = crc32(value, crc);
      }
      entries.push({ name: f.name, size: body.size, crc, body, ms: f.ms });
    }
    const note = new TextEncoder().encode(JSON.stringify({
      ...info, files: group.map((f) => ({ name: f.name, start: new Date(f.ms).toISOString(), seconds: f.bytes / 2 / f.rate, sample_rate: f.rate })),
    }, null, 2) + "\n");
    // (named by the first file: several zips can be unpacked into one folder)
    entries.push({ name: `${group[0].ms}-info.json`, size: note.length, crc: crc32(note), body: note, ms: Date.now() });
    out.push({ ms: group[0].ms, blob: new Blob(zipParts(entries), { type: "application/zip" }) });
  }
  return out;
}

async function handle(m) {
  switch (m.type) {
    case "open": await open(m.dir); on = !!m.on; status(); break;
    case "start":
      if (!dir) throw new Error(error || "no storage for files");
      error = ""; retryAt = 0;
      full = !(await checkSpace());
      on = !full;
      status();
      break;
    case "stop": on = false; closeFile(); status(); break;
    case "audio": await audio(m); break;
    case "close_file": closeFile(); status(); break; // the page may be frozen or closed next
    case "zips": post({ type: "reply", id: m.id, zips: await zips(m.info) }); status(); break;
    case "delete":
      on = false;
      closeFile();
      for (const n of [...files.keys()]) { await dir.removeEntry(n); files.delete(n); }
      full = false; error = "";
      await checkSpace();
      post({ type: "reply", id: m.id });
      status();
      break;
  }
}

// one at a time, in order: opening a file waits, and the sound must not overtake it
let chain = Promise.resolve();
self.onmessage = (ev) => {
  const m = ev.data;
  chain = chain.then(() => handle(m)).catch((e) => {
    error = String(e && e.message || e);
    if (m.id !== undefined) post({ type: "reply", id: m.id, error });
    status();
  });
};
