# NZXT Kraken 2023 Elite — LCD protocol notes

Reverse-engineered from [liquidctl][]'s `KrakenZ3` driver (`liquidctl/driver/kraken3.py`,
v1.16.0) while working out why the panel kept flashing back to its stock screen.
This is what `keeper.py` implements directly.

Device: `1e71:300c`, 640x640 panel. liquidctl's own device table calls this one
`"NZXT Kraken 2023 Elite (broken)"`.

[liquidctl]: https://github.com/liquidctl/liquidctl

## Transports

Two interfaces are in play, and both must be driven by the same process:

| Interface | Use |
| --- | --- |
| USB HID, 64-byte reports | every command and reply below |
| USB bulk, endpoint `0x02` | image payloads only |

Writes are 64 bytes, zero-padded. Replies are 64 bytes; for commands that
report success, **byte 14 is `0x01` on success**.

**A reply's prefix is the request's prefix with the first byte incremented**,
and the second byte unchanged: `30 01` → `31 01`, `36 01` → `37 01`,
`38 01` → `39 01`, `74 01` → `75 01`. Every command is acknowledged, including
ones there is no reason to read.

### Reads must be filtered, not just drained

Two things put reports in the queue that are not the answer to your last
command:

1. **The device reports status unprompted.** Initialisation sends
   `70 02 01 B8 <interval>`, which asks it to push a `75 01` roughly twice a
   second, forever. (liquidctl's `_get_status_directly` reads one *without
   writing anything* — that only works because they arrive on their own.)
2. **Any command whose reply you skip** leaves it queued behind you.

So `hid.clear_enqueued_reports()` before a sequence is necessary but *not
sufficient* — it only protects the first command. A status report can land
between any two commands in the middle of a sequence. Reading whatever comes
back next then tests byte 14 of the wrong report, and in a `75 01` that byte
is pump RPM, so it passes the success check about half the time.

Read until the prefix matches. This is the single most common cause of
"the LCD upload randomly fails".

## Commands

| Bytes | Meaning | Reply |
| --- | --- | --- |
| `30 01` | query LCD info | `31 01`; brightness at `0x18`, orientation at `0x1A` |
| `30 02 01 <bright> 00 00 01 <orient>` | set brightness / orientation | `31 02` |
| `30 04 <bucket>` | query bucket | `31 04`; bucket record (below) |
| `32 01 <bucket> <asset> <addr:2> <size:2> 01` | allocate bucket | `33 01`; ok at byte 14 |
| `32 02 <bucket>` | delete bucket | `33 02`; ok at byte 14 |
| `36 01 <bucket>` | begin asset transfer | `37 01` |
| `36 02` | end asset transfer | `37 02` |
| `36 03` | prepare for bucket operations | `37 03` |
| `38 01 <mode> <bucket>` | select what the panel displays | `39 01`; ok at byte 14 |
| `72 <cid:3> <duty × 40>` | speed profile | `73 <cid[0]>` |
| `74 01` | status | `75 01`; see below |

Note `36 02`: liquidctl's bucket path fires it without reading the reply
(`_send_data`) while its framebuffer path reads it (`_send_2023_data_fw2`), so
it *is* acknowledged. Skipping that read leaves a `37 02` in the queue for the
`38 01` that immediately follows it.

`<mode>` for `38 01` is `0x02` for the firmware's built-in liquid-temperature
screen, `0x04` for a user image out of a bucket.

`<asset>` in the allocate command is the bucket index plus one.

### Asset memory and buckets

The panel stores images in **16 buckets** carved out of ~24320 KiB of asset
memory. A bucket is an (address, size) pair in 1 KiB blocks, both of which the
host chooses. Addresses are little-endian 16-bit block numbers.

A bucket record returned by `30 04` is:

```
bytes  0..13   fixed preamble
byte     14    bucket index      ─┐
byte     15    asset index        │  all zero when the
byte     16    0x02               │  bucket is unoccupied
bytes  17..18  start block (LE)   │
bytes  19..20  size in blocks (LE)│
byte     21    0x01               │
byte     22    in-use flag       ─┘
```

Allocation **persists** until the bucket is deleted, and a bucket that still
holds data will not be re-allocated — liquidctl deletes one before every
`32 01`, and deletes it *twice* if it held data (`_prepare_bucket`). So
`32 01` is a cut-once operation, not a per-transfer preamble: issuing it
before each frame either wastes a round trip or fails outright.

### Uploading an image

```
32 01 <bucket> <bucket+1> <addr> <size> 01     allocate (once per bucket)
36 01 <bucket>                                 begin
      → bulk 0x02: 20-byte header
      → bulk 0x02: pixel data
36 02                                          end
38 01 04 <bucket>                              display it
```

Into an already-allocated bucket, the last four lines are the whole frame.

The bulk header is 20 bytes:

```
12 FA 01 E8 AB CD EF 98 76 54 32 10   magic
02 00 00 00                           asset type: 02 still, 01 animated GIF
<length:4>                            payload length, little-endian
```

Pixels are **raw 32-bit, `R G B 00`** — the fourth byte is padding, not alpha —
row-major from the top left, 640 × 640 × 4 = 1 638 400 bytes. There is no
compression, so one frame plus its header occupies `ceil(1638420 / 1024)` =
**1601 blocks**.

The host is responsible for rotation: resize to 640x640, then rotate by
`-90 × orientation` before packing.

### Status (`74 01`)

```
byte  15   liquid temp, whole °C   (15..16 == FF FF means firmware fault)
byte  16   liquid temp, tenths
bytes 17..18  pump RPM  (little-endian)
byte  19   pump duty %
bytes 23..24  fan RPM   (little-endian)
byte  25   fan duty %
```

### Speed profile (`72`)

`72 <cid> <duty × 40>` — one duty per °C from 20 to 59 inclusive. A fixed
speed is just a flat curve. Channel ids on this model:

| Channel | cid | min | max |
| --- | --- | --- | --- |
| pump | `01 01 00` | 20 | 100 |
| fan | `02 01 01` | 0 | 100 |

## The two behaviours that cause visible glitches

**The firmware reverts.** Roughly ten seconds after the last display command,
the panel drops back to its built-in liquid-temperature screen. Something has
to talk to it periodically or the custom image will not stay up.

Re-sending the whole frame to beat that timer is the obvious fix and the wrong
one — it is 1.6 MB and a full bucket dance every few seconds. Re-selecting the
bucket that is *already* on screen (`38 01 04 <current>`) resets the timer, is
visually a no-op, and costs one round trip.

**A bucket being written is a bucket being displayed.** Nothing in the
protocol double-buffers for you. If you upload into the bucket the panel is
reading from, the panel shows the upload happening; if the transfer fails
half-way, it keeps showing the wreckage.

Allocating two buckets and alternating — write into the one that is off
screen, then flip with a single `38 01` — makes both problems disappear. A
failed transfer becomes invisible rather than a flash of garbage, because the
frame on screen was never touched.

## Why not liquidctl's `set_screen()`

`set_screen(channel, "static", path)` is built for one-shot CLI use and
rediscovers everything on every call:

1. `30 01` + reply — re-read brightness/orientation
2. `36 03`
3. **`30 04` × 16** — query every bucket to find a free one
4. `32 02` once or twice — delete it
5. `32 01` — allocate it
6. `36 01`, bulk header, bulk data, `36 02`
7. `38 01` — display it

That is ~24 USB round trips per frame, on top of reading and decoding the
image from a file. It also picks a *different* bucket each time and switches to
it, which is exactly the write-to-the-visible-buffer case above.

`keeper.py` does steps 1–5 once at startup, then spends 3 round trips per
frame and 1 per keepalive.
