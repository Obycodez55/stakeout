import { expect, test } from "vitest";

import { oggOpus } from "../lib/ogg";

const packet = (size: number) => new Uint8Array(size).fill(7);

/** Reads the pages back, as a demuxer would. */
function pages(file: Uint8Array) {
  const out = [];
  let at = 0;
  while (at < file.length) {
    const view = new DataView(file.buffer, file.byteOffset + at);
    const segments = file[at + 26]!;
    const table = file.subarray(at + 27, at + 27 + segments);
    const size = 27 + segments + table.reduce((a, b) => a + b, 0);
    out.push({
      magic: String.fromCharCode(...file.subarray(at, at + 4)),
      flags: file[at + 5],
      granule: Number(view.getBigUint64(6, true)),
      number: view.getUint32(18, true),
      body: file.subarray(at + 27 + segments, at + size),
    });
    at += size;
  }
  return out;
}

const ascii = (bytes: Uint8Array) => String.fromCharCode(...bytes.subarray(0, 8));

test("starts with a mono OpusHead and ends where the sound ends", () => {
  // 1234 samples at 16 kHz in 20 ms packets, which overrun them.
  const file = oggOpus(
    Array.from({ length: 5 }, () => packet(100)),
    1234,
  );
  const all = pages(file);

  expect(all.every((page) => page.magic === "OggS")).toBe(true);
  expect(all.map((page) => page.number)).toEqual([0, 1, 2]);
  expect(all.map((page) => page.flags)).toEqual([2, 0, 4]);
  expect(ascii(all[0]!.body)).toBe("OpusHead");
  expect(all[0]!.body[9]).toBe(1);
  expect(new DataView(all[0]!.body.buffer, all[0]!.body.byteOffset).getUint16(10, true)).toBe(312);
  expect(ascii(all[1]!.body)).toBe("OpusTags");
  // the encoder's delay, then three 48 kHz samples for each of ours
  expect(all[2]!.granule).toBe(312 + 1234 * 3);
});

test("a long chunk is split over pages, and a long packet over segments", () => {
  const packets = Array.from({ length: 251 }, (_, i) => packet(i === 0 ? 600 : 255));

  const all = pages(oggOpus(packets, 80000)).slice(2);

  expect(all.map((page) => page.granule)).toEqual([48000, 96000, 144000, 192000, 240000, 240312]);
  expect(all.reduce((sum, page) => sum + page.body.length, 0)).toBe(600 + 250 * 255);
  expect(all.at(-1)!.flags).toBe(4);
});

test("refuses packets that don't reach the end of the sound", () => {
  expect(() => oggOpus([packet(10)], 1000)).toThrow();
});
