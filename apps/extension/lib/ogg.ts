// A WebCodecs encoder gives bare Opus packets, and the API takes an Ogg file that says exactly
// where the sound ends.

// libopus looks 6.5 ms ahead. Chrome's own header gives this in 16 kHz samples, but Ogg Opus
// counts at 48 kHz.
const PRE_SKIP = 312;
const PACKET_SAMPLES = 960;
const PACKETS_PER_PAGE = 50;
const SERIAL = 1;

const FIRST = 2;
const LAST = 4;

const CRC = new Uint32Array(256).map((_, byte) => {
  let value = byte << 24;
  for (let bit = 0; bit < 8; bit++) value = (value << 1) ^ (value & 0x80000000 ? 0x04c11db7 : 0);
  return value >>> 0;
});

function page(packets: Uint8Array[], granule: number, number: number, flags: number): Uint8Array {
  // A packet is a run of 255-byte segments closed by a shorter one.
  const table = packets.flatMap((packet) => [
    ...Array<number>(Math.floor(packet.length / 255)).fill(255),
    packet.length % 255,
  ]);
  const size = packets.reduce((sum, packet) => sum + packet.length, 0);
  const out = new Uint8Array(27 + table.length + size);
  const view = new DataView(out.buffer);
  out.set([0x4f, 0x67, 0x67, 0x53, 0, flags]); // "OggS", version
  view.setBigUint64(6, BigInt(granule), true);
  view.setUint32(14, SERIAL, true);
  view.setUint32(18, number, true);
  out[26] = table.length;
  out.set(table, 27);
  let at = 27 + table.length;
  for (const packet of packets) {
    out.set(packet, at);
    at += packet.length;
  }
  let crc = 0;
  for (const byte of out) crc = ((crc << 8) ^ CRC[(crc >>> 24) ^ byte]!) >>> 0;
  view.setUint32(22, crc, true);
  return out;
}

const text = (value: string) => [...new TextEncoder().encode(value)];
const uint32 = (value: number) => [value, value >> 8, value >> 16, value >> 24];

// version 1, one channel, pre-skip, the input's rate, no gain, the plain channel layout
const HEAD = new Uint8Array([
  ...text("OpusHead"),
  1,
  1,
  PRE_SKIP & 255,
  PRE_SKIP >> 8,
  ...uint32(16000),
  0,
  0,
  0,
]);
const TAGS = new Uint8Array([...text("OpusTags"), ...uint32(8), ...text("stakeout"), ...uint32(0)]);

/** A mono Ogg Opus file of 20 ms `packets`, holding exactly `samples` of 16 kHz sound. */
export function oggOpus(packets: Uint8Array[], samples: number): Uint8Array<ArrayBuffer> {
  const end = PRE_SKIP + samples * 3;
  if (packets.length * PACKET_SAMPLES < end) throw new Error("the packets stop before the sound");
  const pages = [page([HEAD], 0, 0, FIRST), page([TAGS], 0, 1, 0)];
  for (let from = 0; from < packets.length; from += PACKETS_PER_PAGE) {
    const group = packets.slice(from, from + PACKETS_PER_PAGE);
    const last = from + group.length === packets.length;
    const granule = last ? end : (from + group.length) * PACKET_SAMPLES;
    pages.push(page(group, granule, pages.length, last ? LAST : 0));
  }
  const file = new Uint8Array(pages.reduce((sum, each) => sum + each.length, 0));
  let at = 0;
  for (const each of pages) {
    file.set(each, at);
    at += each.length;
  }
  return file;
}
