# `/v1/ingest`

One WebSocket per browser. Close codes:

| Code | Meaning |
|---|---|
| 4001 | No valid token: none within 5 s, or a later one that isn't this browser's |
| 4002 | The token expired |
| 4003 | The browser was disconnected in Settings |
| 4004 | The same browser connected again |

Text messages are JSON: `schemas/ingest_client_message.schema.json` and `schemas/ingest_server_message.schema.json`. Ignore a `type` you don't know.

## Audio chunk (binary message, browser to API)

A 25-byte header, then the audio. Integers are big-endian.

| Bytes | Field | |
|---|---|---|
| 0 | `version` | `1` |
| 1–16 | `capture_id` | the UUID's 16 bytes |
| 17–20 | `seq` | unsigned; see below |
| 21–24 | `samples` | the chunk's duration in 16 kHz samples, 1 to 80000 |
| 25– | audio | a self-contained Ogg Opus file, mono, at most 65536 bytes |

- A chunk is 80,000 samples (5 s); only the last one of a session may be shorter. The file must decode to exactly `samples` at 16 kHz, so set the Ogg end position.
- `seq` counts 5 s steps of the session's sound: chunk `seq` starts `seq × 5` s after chunk 0. A browser that stops sending for a while skips the numbers of the time it missed. A chunk sent again keeps its `seq`.
- Each chunk gets an `ack` once published, or a `refused`. Keep it until then, and send unanswered ones again after reconnecting.
- A chunk that would end more than 60 s ahead of the stream's clock is refused as `ahead_of_clock`, so `seq` can't run ahead of real time. If it keeps happening, stop and start a new session.
