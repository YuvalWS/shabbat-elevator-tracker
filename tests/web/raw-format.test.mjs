import assert from "node:assert/strict";
import test from "node:test";
import { crc32, groupFiles, readWavHeader, WAV_HEADER, wavHeader, wholeBytes, zipParts } from "../../shabbat_elevator_tracker/web/phone-raw-format.js";

test("a WAV header reads back, and anything else is refused", () => {
  const h = wavHeader(16000, 32000);
  assert.equal(h.length, WAV_HEADER);
  assert.deepEqual(readWavHeader(h), { rate: 16000, dataBytes: 32000 });
  assert.equal(readWavHeader(new Uint8Array(WAV_HEADER)), null);
  assert.equal(readWavHeader(h.subarray(0, 20)), null);
});

test("a cut file keeps its whole samples only", () => {
  assert.equal(wholeBytes(WAV_HEADER + 101), 100);
  assert.equal(wholeBytes(WAV_HEADER), 0);
  assert.equal(wholeBytes(10), 0);
});

test("crc32: the standard check value, also in pieces", () => {
  const b = new TextEncoder().encode("123456789");
  assert.equal(crc32(b), 0xcbf43926);
  assert.equal(crc32(b.subarray(4), crc32(b.subarray(0, 4))), 0xcbf43926);
});

test("files are grouped by size, in order, none dropped", () => {
  const f = [5, 5, 5, 20, 1].map((size, i) => ({ size, i }));
  assert.deepEqual(groupFiles(f, 10).map((g) => g.map((x) => x.i)), [[0, 1], [2], [3], [4]]);
  assert.deepEqual(groupFiles([], 10), []);
});

test("the zip's directory points at each file", () => {
  const bodies = ["hello", "", "\u05e9\u05dc"].map((s) => new TextEncoder().encode(s));
  const parts = zipParts(bodies.map((b, i) => ({ name: `${i}.wav`, size: b.length, crc: crc32(b), body: b, ms: 1794005584141 })));
  const z = Buffer.concat(parts.map((p) => Buffer.from(p)));
  const end = z.length - 22;
  assert.equal(z.readUInt32LE(end), 0x06054b50);
  assert.equal(z.readUInt16LE(end + 10), 3);
  let at = z.readUInt32LE(end + 16);
  assert.equal(at + z.readUInt32LE(end + 12), end);
  bodies.forEach((b, i) => {
    assert.equal(z.readUInt32LE(at), 0x02014b50);
    assert.equal(z.readUInt32LE(at + 16), crc32(b));
    const local = z.readUInt32LE(at + 42), n = z.readUInt16LE(local + 26);
    assert.equal(z.toString("utf8", local + 30, local + 30 + n), `${i}.wav`);
    assert.deepEqual(z.subarray(local + 30 + n, local + 30 + n + b.length), Buffer.from(b));
    at += 46 + z.readUInt16LE(at + 28);
  });
});
