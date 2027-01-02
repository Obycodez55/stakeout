import { oggOpus } from "./ogg";

// Enough silence after the sound that the encoder's delay can't leave its end unencoded.
const PADDING = 320;

/** 16 kHz mono sound as a self-contained Ogg Opus file. */
export async function encodeChunk(pcm: Int16Array): Promise<Uint8Array<ArrayBuffer>> {
  const packets: Uint8Array[] = [];
  let failed: DOMException | null = null;
  const encoder = new AudioEncoder({
    output: (chunk) => {
      const packet = new Uint8Array(chunk.byteLength);
      chunk.copyTo(packet);
      packets.push(packet);
    },
    error: (error) => (failed = error),
  });
  encoder.configure({ codec: "opus", sampleRate: 16000, numberOfChannels: 1, bitrate: 64000 });
  const data = new Int16Array(pcm.length + PADDING);
  data.set(pcm);
  const sound = new AudioData({
    format: "s16",
    sampleRate: 16000,
    numberOfChannels: 1,
    numberOfFrames: data.length,
    timestamp: 0,
    data,
  });
  encoder.encode(sound);
  sound.close();
  await encoder.flush();
  encoder.close();
  if (failed) throw failed;
  return oggOpus(packets, pcm.length);
}
