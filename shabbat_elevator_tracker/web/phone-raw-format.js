// The files of the raw recording (phone-raw-worker.js): WAV headers and a plain ZIP around them.
// No browser APIs here, so node tests it (tests/web/raw-format.test.mjs).

export const WAV_HEADER = 44;

/** The header of a 16-bit mono PCM WAV with this many bytes of samples. */
export function wavHeader(rate, dataBytes) {
  const b = new Uint8Array(WAV_HEADER);
  const v = new DataView(b.buffer);
  const text = (at, s) => { for (let i = 0; i < s.length; i++) b[at + i] = s.charCodeAt(i); };
  text(0, "RIFF"); v.setUint32(4, 36 + dataBytes, true);
  text(8, "WAVEfmt "); v.setUint32(16, 16, true);
  v.setUint16(20, 1, true); v.setUint16(22, 1, true); // PCM, mono
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true);
  v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  text(36, "data"); v.setUint32(40, dataBytes, true);
  return b;
}

/** What a header of ours says ({rate, dataBytes}), or null when it is not one. */
export function readWavHeader(b) {
  if (b.length < WAV_HEADER) return null;
  const tag = (at) => String.fromCharCode(...b.subarray(at, at + 4));
  if (tag(0) !== "RIFF" || tag(8) !== "WAVE" || tag(36) !== "data") return null;
  const v = new DataView(b.buffer, b.byteOffset, b.byteLength);
  const rate = v.getUint32(24, true);
  return rate ? { rate, dataBytes: v.getUint32(40, true) } : null;
}

/** The whole samples in a file of this size, in bytes (a cut write can leave half of one). */
export const wholeBytes = (fileSize) => Math.max(0, fileSize - WAV_HEADER) & ~1;

const CRC = new Uint32Array(256);
for (let n = 0; n < 256; n++) {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  CRC[n] = c >>> 0;
}

/** CRC-32 of the bytes, continuing from `crc` (0 to start). */
export function crc32(bytes, crc = 0) {
  let c = ~crc;
  for (let i = 0; i < bytes.length; i++) c = CRC[(c ^ bytes[i]) & 255] ^ (c >>> 8);
  return ~c >>> 0;
}

/** Split files into zips of at most maxBytes each (always at least one file), in their order. */
export function groupFiles(files, maxBytes) {
  const out = [];
  let sum = 0;
  for (const f of files) {
    if (!out.length || sum + f.size > maxBytes) { out.push([]); sum = 0; }
    out[out.length - 1].push(f);
    sum += f.size;
  }
  return out;
}

/** A ZIP without compression, as parts for a Blob: the bodies are passed through, so files stay
 *  on the disk and are never held in memory. entries: {name, size, crc, body, ms (epoch)}. */
export function zipParts(entries) {
  const parts = [], central = [];
  let at = 0;
  const put = (p, n) => { parts.push(p); at += n; };
  for (const e of entries) {
    const name = new TextEncoder().encode(e.name);
    const d = new Date(Math.max(e.ms, Date.UTC(1980, 0, 2)));
    const time = (d.getHours() << 11) | (d.getMinutes() << 5) | (d.getSeconds() >> 1);
    const date = ((d.getFullYear() - 1980) << 9) | ((d.getMonth() + 1) << 5) | d.getDate();
    const start = at;
    // the fields the local and the central header share
    const common = (v, o) => {
      v.setUint16(o, 20, true); // version needed
      v.setUint16(o + 2, 0x0800, true); // UTF-8 names
      v.setUint16(o + 4, 0, true); // stored
      v.setUint16(o + 6, time, true); v.setUint16(o + 8, date, true);
      v.setUint32(o + 10, e.crc, true);
      v.setUint32(o + 14, e.size, true); v.setUint32(o + 18, e.size, true);
      v.setUint16(o + 22, name.length, true);
    };
    const local = new Uint8Array(30 + name.length);
    const lv = new DataView(local.buffer);
    lv.setUint32(0, 0x04034b50, true); common(lv, 4); local.set(name, 30);
    put(local, local.length);
    put(e.body, e.size);
    const c = new Uint8Array(46 + name.length);
    const cv = new DataView(c.buffer);
    cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 20, true); common(cv, 6);
    cv.setUint32(42, start, true); c.set(name, 46);
    central.push(c);
  }
  const dirAt = at;
  for (const c of central) put(c, c.length);
  const end = new Uint8Array(22);
  const ev = new DataView(end.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(8, central.length, true); ev.setUint16(10, central.length, true);
  ev.setUint32(12, at - dirAt, true); ev.setUint32(16, dirAt, true);
  parts.push(end);
  return parts;
}
