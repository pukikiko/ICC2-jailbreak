# rawplay — raw uncompressed usb video/touch for ICC2!

rawplay sends uncompressed RGB565 frames, in the panel's own size and format, over the
composite livi gadget's vendor interface, with touch/knob/button coming back on the same
wire. The unit end is `rawplay/rawplay.c` + `common/raw-usb.c`; the host end is `rawplay/rawlink.c`.
This document is the reference for the protocol, the device and panel facts, the usb
behaviour and the performance of that path, plus how to build and run it (section 5).

Where the pieces live:

* `rawplay/rawplay.c`, `common/raw-usb.c`, `common/raw-usb.h`, `rawplay/rawplay.sh` — the unit player,
  built by the top-level Makefile (`make out/rawplay`).
* `rawplay/rawlink.c` — the host: the raw sender, and FunctionFS + mass storage on a real
  car, in one binary (`stream`, `gadget`, `run`).
* the ICC2 SDK's `fb.c` / the ICC2 SDK's `input.c` — the shared panel mapping and touch input.
* `rawplay/bench.py` — the benchmark harness; `rawplay/test_rawlink.py` tests the host.
* `rawplay/deploy/buildroot/` — the Buildroot appliance (Orange Pi Zero 2W and a qemu
  aarch64 `virt` board) running the LIVI + rawlink stack, including the PCM5102A
  local-audio image variant (`rawplay/deploy/buildroot/README.md`).

Everything claimed here was verified in this repo, on the emulated i.MX31, under
`--icount 2` where performance is concerned.

## 1. The device and the panel

### 1.1 The composite gadget

Two implementations of the same physical device exist:

| | real car | emulator |
|---|---|---|
| gadget | `rawplay/rawlink.c` (Linux configfs) | qemu `hw/usb/dev-livi.c` (`usb-livi`) |
| vendor function | FunctionFS `ffs.livi` | vendor endpoint pair on a chardev |
| mass storage | `mass_storage.0` (configfs) | stock qemu MSD core |

Composition:

* **One configuration**, `bDeviceClass = 0x00` (per-interface classes; QNX's `io-usb` then
  reports each interface to its class driver separately).
* **Interface 0 — vendor**: `0xff/0xff/0xff`, two **bulk** endpoints, `0x83` IN (host→unit)
  and `0x04` OUT (unit→host). Full-speed descriptors use 64-byte max packets, the
  high-speed set uses 512. No isochronous endpoints, no alternate settings.
* **Interface 1 — mass storage**: `08/06/50` (SCSI transparent, bulk-only), bulk `0x81`
  IN / `0x02` OUT, mounted by `devb-umass` as `/fs/usb0` (the homebrew stick).
* IDs `1209:1cc2`, one config, `MaxPower 250`. The vendor interface is found by class,
  not by number, because FunctionFS rewrites placeholder numbers at bind time.

On the unit there is **no kernel driver**: the player links `libusbdi.so.2`, attaches the
vendor interface, opens both bulk pipes and treats them as a byte stream (`common/livi-usb.c`,
and `common/raw-usb.c` for rawplay).

### 1.2 The panel and the IPU

Measured by running `out/gfprobe` on the emulated unit (`qemu/tests/snap.py`,
`upload` + `sh /tmp/gfprobe`), plus the shipped-stack analysis behind it:

* The panel is the **SDC background plane** (IPU IDMAC channel 14), **800x480 RGB565
  (16 bpp)**, stride 1600 bytes. `gfprobe` reads `sdc bg fmt 0x1e0831fa` (bpp code 2 = 16).
  the ICC2 SDK's `fb.c` maps it: it reads the channel-14 parameter words out of the IPU IMA memory
  (`0x53fc0000`) and `mmap_device_memory()`s the physical address at
  `PROT_READ|PROT_WRITE|PROT_NOCACHE`.
* The SDC **foreground plane** (channel 15) is `devg-imx31`'s layer 1, a client overlay
  above the background. On the emulator, `gf_surface_create_layer()` on layer 1 returns a
  mapped RGB565 surface and filling it covers the HMI; layer 0 is the HMI's own layer and
  layer 2 does not attach. `rawplay` uses layer 1 for the video. On a car where the
  reversing-camera pipeline owns that plane, the layer helper cannot attach it and the
  player falls back to stopping the HMI (section 2.3).
* **YUV: not reachable.** The IPU's CSC block is loaded (`csc 0x0005000f …`,
  `sdc_com_conf` bit 5 set) but every plane is programmed RGB565 and the client layer path
  advertises only RGB (`imx31_formats = {2,3,4}`). There is no memory-to-memory CSC API;
  the only YUV path is CSI capture (`gf_vcap_*`), not a memory source. **YUV420 planar and
  YUV422 packed are both unusable through the shipped QNX graphics stack**, regardless of
  what the silicon can do.
* **Scaling: not available on this path.** The SDC foreground is a positioned window with
  global alpha and a colour key, not a scaler; there is no client API for it anyway. The
  emulator's IPU model implements no CSC and no scaling either (RGB16/24/32 only,
  `qemu/qemu/hw/display/imx31_ipu.c`).
* **Zero-copy**: the video surface is `mmap_device_memory`'d by rawplay from the physical
  address the layer helper publishes, and the bulk-in urbs can point straight into it.
  `usbd_alloc()` gives DMA-safe buffers for USB; whether USB can DMA straight into that
  mapping is section 2.3.

### 1.3 Bandwidth at 800x480

Raw RGB565, the native scanout format, is 768 000 bytes/frame:

| fps | bytes/s | bitrate |
|---|---|---|
| 15 | 11.52 MB/s | 92.2 Mbit/s |
| 30 | 23.04 MB/s | 184.3 Mbit/s |
| 60 | 46.08 MB/s | 368.6 Mbit/s |

* Full speed USB (stock `force_fs`): ~1 MB/s bulk → **~1.4 fps of raw 16 bpp. Raw video
  cannot work on a stock unit over the full-speed port.** The player therefore checks the
  negotiated bulk-in max packet before streaming: if it is 64 rather than 512, it returns
  exit code 75 and `rawplay.sh` runs `apps/usbhs.sh` (restart `io-usb` without `force_fs`)
  and starts the player once more. That covers `startsys.sh` and a stock media restart
  putting `force_fs` back after boot.
* High speed USB: ~35–45 MB/s of bulk in practice → 30 fps comfortable, 60 fps near the
  wire limit. The jailbroken boot path already brings the port up without `force_fs`
  (`docs/homebrew.md`, `usb/homebrew/apps/usbhs.sh`), and the emulator is high speed
  only and has no wire cost at all.
* YUV422 packed would be the same 16 bpp; YUV420 planar would be 12 bpp but is *not
  reachable* (section 1.2). RGB565 written straight to the scanout buffer is the optimum:
  byte-identical to what the panel displays, so the unit does no conversion.
* At 30 fps the emulator's bottleneck is the guest CPU (what `--icount 2` models), not the
  link. In the raw path the guest CPU never touches a pixel; its per-frame work is URB
  handling and one ack.

## 2. Design

### 2.1 Gadget: the shape and why

The kernel-visible gadget is deliberately plain: one configuration, FunctionFS vendor
interface (class `0xff`, two bulk endpoints) + mass storage function, same IDs, same
enumeration as section 1.1. Justification:

* bulk FunctionFS is the lowest-latency path this QNX stack can use (the unit only speaks
  `libusbdi` bulk); a custom kernel gadget function would add a kernel module on the host
  and change nothing about the UDC/DMA path the bytes take.
* keeping mass storage on the same configuration is a hard requirement and is proven:
  `devb-umass` mounts `/fs/usb0` while the vendor interface streams.
* FunctionFS descriptor rewriting means the unit finds the interface by class, so the
  protocol on the wire can change without any enumeration change.

`rawplay/rawlink.c`'s `gadget` role is that entry point: it writes the same configfs setup
and descriptor bytes the device has always had (`--name`, `--ffs-mount` and `--sock` let
several instances run side by side). Nothing in the kernel or qemu changes; qemu's
`usb-livi` pipes bytes and is protocol-agnostic.

### 2.2 Wire protocol: `LR` raw framing + the existing `LI` upstream

Downstream uses its own magic so a receiver can resync mid-stream and unrelated traffic on
a shared link can be discarded without parsing:

```text
offset  size  field
0       2     magic 'L','R'
2       1     type        1 = MODE, 2 = FRAME
3       1     flags       reserved, 0
4       4     len         payload bytes after the header (u32 LE)
8       4     seq         frame sequence (u32 LE)
12      4     ts_ms       host monotonic milliseconds (u32 LE)
16      ...   payload     MODE: starts here, then zero pad to 512. FRAME: starts at 512
                          (the header is zero padded to one max packet, see below)
```

* **MODE** payload (16 B): `width, height, stride, format` (all u32 LE; format 1 =
  RGB565LE, rows top-to-bottom, no padding). Sent at start and answered to every reader
  heartbeat, so a reader that starts or resyncs mid-stream gets the current geometry. The
  receiver validates `width*2 == stride` and `stride*height` fits its buffer. The 16-byte
  message is padded to 512 so the *next* message starts on a maxpacket boundary.
* **FRAME** payload: exactly `stride*height` bytes (768 000 for 800x480). This is the
  scanout image, byte for byte; the receiver writes it straight into the display mapping.
* **messages are maxpacket-aligned**: MODE is padded to 512 bytes total, and a FRAME's
  16-byte header is followed by 496 zero bytes before the payload, so its payload starts at
  offset 512 and the whole message is `512 + stride*height` — a whole number of 512-byte
  packets. The receiver reads every message as whole maxpackets and its ack does not depend
  on the first bytes of the *next* message any more. With the old layouts a frame ended
  mid-packet (or a 32-byte MODE left the next read straddling two messages), the last bytes
  went through a 512-byte read that could only complete once the next frame started
  arriving — which pinned every ack to the next frame (a frame period of latency at 60 fps)
  and deadlocked the link when the host's window held only one frame. Host and receiver
  must be the same build: this is a wire change.
* seq/ts let the receiver count drops and lets the host compute latency without a shared
  clock.

Upstream reuses the fixed `LI` messages (touch 8 B, knob 4 B, button 5 B, ready 3 B) and
adds:

```text
'L','I', 8, seq(u32 LE), status(u8)     total 8 bytes
status bit 0 = displayed, bit 1 = stale-dropped, bit 2 = a full picture is needed
```

Bit 2 covers a picture that nothing can be diffed against: after the HMI window the
overlay helper attaches a fresh surface, so the host's last picture is not on the panel and
the next update must be a whole frame.

This single message carries both flow-control credit (any consumed frame) and the latency
sample (displayed frames only). At 30 fps it costs 240 B/s.

A fresh unit session sends `LI_RESET` (type 12, 3 B) before its first `LI_READY`. The host
forgets the previous picture and sends a whole frame first; without it a player restart
inside the 3 s heartbeat guard could get a delta built against the previous session's base,
leaving the old menu on an otherwise blank panel. Old hosts skip the unknown type and keep
working.

The unit itself tracks the sequence number of the picture on the panel. A changed-row or
changed-pixel update is built against the immediately preceding picture message, so it can
only be applied when its seq is `panel_seq + 1`; anything else (startup, a whole picture
the unit skipped, a failed transfer, an HMI window) is read and acked stale with ack bit 2
("a full picture is needed") instead of being painted onto the wrong base. This is what
keeps a reader that starts or resyncs mid-stream from showing the first second distorted,
and it lets the sender keep two pictures in flight with a speculative diff base: if the
chain broke, the next partial is refused and repaired with a whole picture instead of
leaving a mixed panel until the periodic refresh.

#### Changed-row and changed-pixel pictures (2026-11/12)

Two optional downstream encodings cut the wire time without changing the panel format. A
unit advertises them in `LI_CAPS` (type 11, 8 B: `magic,type,ver,flags,reserved[3]`, flags
bit 0 = bands, bit 1 = delta), sent next to every `LI_READY`. A host that does not know
the type skips its two magic bytes and resyncs, and a unit that does not send it gets
whole raw frames, so old hosts, old units and the frozen `test_rawlink.py` fixtures keep
working. The sender forgets the caps on every reader reset and link loss; a reconnected
older unit (or player) gets whole pictures until its first `LI_CAPS`, instead of being
sent an encoding it never advertised.

* **`LR_BANDS` (type 5)** carries only rows that changed since the last sent picture. The
  payload is one 512-byte map (`u16 count, u16 reserved`, then `count * {u16 y, u16 rows}`,
  at most 64 runs) followed by each run's raw RGB565 rows in order. Runs are aligned to 8
  rows, so every run is a whole number of maxpackets and each one DMAs straight into the
  scanout mapping at `y*stride`; an unchanged picture is an empty map (1024 B total) and
  still produces the normal frame/ack/latency sample.
* **`LR_DELTA` (type 6)** carries only the pixels that changed since the last sent picture,
  for content that moves in small regions. The payload is `u16 count, u16 zero`, then
  `count * {u16 y, u16 x, u16 pixels, u16 zero, rgb565 pixels}`. Runs are folded over
  unchanged gaps of up to 8 pixels and every run has an even `x` and an even length, so the
  unit copies whole 32-bit words straight into the scanout row at `x`. The payload is
  zero-padded to a whole maxpacket itself, so it is one bulk-in request with none of the
  sub-packet tail that used to cost a USB round trip per update. It is bounded to 256 KB;
  a picture that would need more is sent whole instead.
* The sender picks the correct form per captured picture: raw when both partial encodings
  are fragmented or would save less than an eighth of the wire. At the panel's own rate
  (**configured source `--fps` up to 30**) delta is not used at all (the sender does not
  even build the scatter map): bands are sent when they save an eighth, otherwise a whole
  frame. Whole changed rows are zero-copy DMA and a scroll/page transition does not ghost
  on the single-buffered panel; the scatter decode is a high-rate encoding. Above 30 fps the selection is cheapest-wire (bands when within
  a quarter of delta's bytes, otherwise delta), which is what the 60/240 fps benchmarks
  exercise. `--no-bands` and
  `--no-delta` in `rawlink` turn either off for an A/B. If a picture is acked stale (whole
  or partial), the sender forces a complete picture next; a periodic full picture (at
  least once a second) repairs anything a dropped update could have left behind.
* The unit decodes a delta run by run and acks only after every run is written, so the
  latency sample still means "on the panel". On the appliance the whole
  message is queued in the socket at once (a 4 MB `SO_SNDBUF`): a message split across two
  socket writes made the unit read the header, wait for the rest, and pay a USB turnaround
  for a message that should have completed in one request.

#### Audio on the same wire

Audio uses two more message types in each direction. The formats are fixed on purpose:
the car side is **PCM16LE, 44100 Hz, stereo, 20 ms chunks**, and the microphone side is
**PCM U8, 8000 Hz, mono, 20 ms chunks**.

```text
downstream (host -> unit):
  LR_AUDIO_CFG  type 3, payload 16 B: format(u32), rate(u32), channels(u32), chunk_ms(u32)
  LR_AUDIO      type 4, payload 3528 B: one 20 ms s16le stereo chunk, zero padded to the
                next 512-byte boundary (56 B), so the next header starts on a packet edge

upstream (unit -> host):
  LI_AUDIO_CFG  'L','I', 9, ver(u8), format(u8), rate(u16 LE), channels(u8), chunk_ms(u8),
                reserved[3]                                            total 12 B
  LI_AUDIO      'L','I',10, len(u16 LE), seq(u32 LE), ts_ms(u32 LE), PCM[len]
                                                                        total 13 + len B
```

* `LR_AUDIO_CFG` is sent after the unit says it supports audio, in the one-second
  `LI_AUDIO_CFG` heartbeat, and again whenever the reader resets. The unit opens playback
  on the first message and treats a repeat as a no-op: flushing the ring on every
  heartbeat used to discard up to a full prebuffer once a second. Repeating the config
  with the heartbeat is deliberate: if the unit's PCM device was not ready when the first
  one arrived (a player started very early), a later heartbeat still opens it instead of
  leaving the session silent until the player is restarted. `LR_AUDIO` chunks are
  then interleaved with `FRAME` messages. The host prioritises a queued audio message
  over the next video frame at every message boundary, but a frame already in flight
  completes first.
* The unit advertises its microphone format with `LI_AUDIO_CFG` in the same one-second
  heartbeat as `LI_READY`. The host answers with `LR_AUDIO_CFG`; this is the handshake
  that keeps an old host and a new unit from sending audio at each other. A host may send
  the config for the **microphone only** (`rawlink --audio-out` without `--audio`): it
  then sends no `LR_AUDIO`, and the unit plays silence while its capture path runs. The
  PCM5102A appliance image uses this so playback stays local and the car keeps the mic.
* `LI_AUDIO` chunks are written with the ordinary upstream writer, after touch/acks/ready.
  The writer keeps a small queue (32 chunks) and the unit drops the oldest only if the
  bulk-out pipe falls far behind, which keeps call latency bounded without losing the
  panel.
* 20 ms chunks are a compromise: 10 ms costs more headers and more wakeups, 40 ms adds
  call latency. The unit opens the PCM device on the host's audio handshake and keeps it
  running for the whole session (silence when no PCM is arriving), so the codec never
  stops and no window can close it. It starts playback with four chunks (80 ms) in a
  256 KB ring and raises that one chunk at a time to six (120 ms) only after an underrun;
  500 clean chunks lower it again. A 240 ms soft cap keeps a slow codec clock or a drifting
  host clock from growing the queue toward the 1.45 s the 256 KB ring could hold. The
  device itself uses a two-fragment ring of the same 20 ms chunks, so the codec adds
  40 ms instead of the old 80 ms. The host keeps at most six 20 ms chunks queued
  downstream (120 ms; the old 64 allowed more than a second of voice delay on a slow
  link). This bound is only reached when the link is behind: it delays the burst and plays
  it instead of dropping it, which is what the old three-chunk bound did on a saturated
  24 fps link. A late voice chunk is still dropped rather than played after the queue is
  full, matching the video's newest-wins policy. The appliance requests
  `parec --latency-msec=60 --process-time-msec=20` from the default sink's monitor, so
  the PulseAudio side does not add its few-hundred-ms default.

At 24 fps a raw video stream is ~18.44 MB/s. The audio adds 3528 + 512 + 56 = 4096 B every
20 ms, or **204.8 KB/s / 1.64 Mbit/s**. The microphone is 160 B + 13 B every 20 ms, or
**8.65 KB/s / 69 kbit/s**. With bands the video often drops to a few MB/s, so the
H618's measured ~18.8 MB/s bulk limit stops setting the frame time; the appliance still
captures at 24 fps because that is the panel's negotiated projection rate and keeps the
two-frame window empty (a full raw frame at 30 fps would queue and add ~16 ms of ack
latency). One measured 800x480 General-page scroll at 24 fps sent 8.98 MB in 4.0 s on the
safe rows path (**2.25 MB/s / 18.4 Mbit/s**, about 12% of the link) versus 1.81 MB
(0.45 MB/s) for the delta that ghosts; the once-a-second full picture adds at most
0.77 MB/s on average.

### 2.3 Unit receiver: `rawplay`

* **Display**: `fb_open()` (unchanged, the ICC2 SDK's `fb.c`) maps the SDC background plane at
  800x480/stride 1600/RGB565. The receiver pre-clears it to the app background and never
  converts or scales a pixel.
* **Video path, zero-copy (`--direct`)**: the frame payload bulk URBs are pointed
  **directly at the mapped panel buffer** (`fb.pixels + offset`), so the USB controller's
  DMA writes the new frame into the scanout buffer; the unit CPU copies nothing. The padded
  `LR` header (512 B) and every other protocol message are read through the staging ring;
  they cannot live in the scanout image. Frames are streamed in URBs up to 256 KB (the
  `--urb` default; up to 1 MB), 4 in flight; the maxpacket padding means a 768 000-byte
  frame is exactly three of them and no sub-packet tail URB. This is what the emulator runs
  (`--direct`) and what the stick's `rawplay.sh`, the HMI CarPlay plate and the homebrew
  menu rows select by default. The launcher also rewrites a stale `buttons.txt` carplay
  line from `--stage` to `--direct`, so the HMI plate cannot silently fall back to the
  one-copy path. `rawplay` logs `video path direct` or `video path staged` at startup.
  The player falls back to the staging ring automatically if the stack refuses the
  mapping; see section 3.
* **Video path, fallback (one copy)**: read into a `usbd_alloc` staging buffer and
  `memcpy()` into the panel mapping. This is announced loudly on the console and in
  `--stats`; it is not a silent fallback. It is still decode-free and conversion-free.
  `rawplay.sh --stage` selects it explicitly; a bare `rawplay --usb` also still starts
  staged, while the launcher and menu always pass `--direct`.
* **Newest-wins**: the host keeps at most two unacked frames in flight, so no more than
  that can queue ahead; a frame that is already superseded (another complete header is
  pending by the time the receiver is ready) is consumed and acked as `stale-dropped`
  without display. No queue is ever built in userspace.
* **Touch**: the ICC2 SDK's `input.c` unchanged — `/dev/devi/touch0` and `/dev/ipc/0` feed the same
  lock-free rings; the main loop sends the same `LI` messages. No evdev/X roundtrip exists
  anywhere on this path and none is added. The input thread is woken by the producer's
  post (`input_wait_event`), not by a poll interval: a sample leaves within the loop's own
  few instructions of arriving. It forwards at most one touch sample per pass: press/move
  samples coalesce to the newest position and a release is sent only for a press the host
  was told about. `--poll-us` only sets a lost-wakeup timeout. The driver reports a sample
  every millisecond while a finger is down and replays the samples queued before the
  player opened as one burst with the next touch, so without that the replayed history (the
  launch tap) reaches the host as a flood of moves and phantom clicks.
* **Audio**: `rawplay` opens QNX PCM `card 0 / device 0` through the audio plugin API,
  asks for s16le/44100/stereo, and writes whole driver fragments from a ring. It opens the
  device on the host's `LR_AUDIO_CFG` and keeps it open for the whole session: when no PCM
  is arriving the playback thread writes silence, so the codec never stops and an HMI
  window cannot silence it. The device is driven with a two-fragment ring of the wire's
  20 ms chunks (40 ms of hardware buffering) and the application ring starts at 80 ms of
  PCM, growing to 120 ms only after an underrun. It forces the ACM's **USB source request
  by default** (`--acm-mode 9`): the ACM/HMI source table maps HMI source event 10 (USB)
  to v850 event 5/data 9, which unmutes the ICC's stereo path. Mode 11 is the HMI's AM-AS
  request and the real car shows AUX/AM-AS, not USB. `--acm-mode -1` leaves the source
  alone for a car that prefers the ACM's own USB selection when the PCM device opens. A
  dedicated thread writes silence when the ring is dry, so the codec never stops; an
  underrun is recovered with `snd_pcm_channel_prepare` and the stream keeps going. The
  microphone is captured as the codec's native s16/stereo 44.1/48 kHz, mixed to mono,
  resampled to 8 kHz and converted to u8 in the unit, then sent upstream. A plugin
  u8/8000 capture is kept as a fallback for hardware that refuses the native format.
  `--no-audio` disables both directions even if the host offers them.
* **Timing/acks**: each consumed frame sends `LI type 8` with the displayed/stale bit; the
  host's latency sample is send-time → displayed-ack. Bands DMA straight into the scanout
  rows; a delta message is decoded run by run (32-bit copies into the uncached panel) and
  only acked once every run is on the panel, so the sample still measures the display, not
  just the transfer.
* **Heartbeat and mode refresh**: a `ready` heartbeat goes out every second, and the host
  answers it with the MODE message, so a reader that starts or resyncs mid-stream is told
  the current geometry without a separate handshake.
* **Outbound queue, not blocking writes**: no thread writes the bulk-out pipe directly.
  Touch/knob/button and acks/ready are queued and one writer thread drains input first,
  then the newest ack, then the ready flag (`rawplay/rawplay.c` writer_thread). The writer
  sleeps on an event posted by whoever queues and wakes immediately, so an ack goes out the
  moment its frame lands (the host's latency sample is send-to-ack) instead of after a
  fixed tick. This keeps touch responsive at a low frame rate: a touch never waits behind
  an in-flight ack, and an ack never stalls the loop that has to keep reading frames. A
  full queue drops the touch or the obsolete credit, never blocks.
* **Exit/UI**: during streaming the panel is the video and there is no on-screen exit: the
  player is a homebrew session, and the car takes it back the way it takes any homebrew
  back - the panel's power button (or audio off with the ignition off) closes the command's
  process group through the car guard the launcher/menu arm around it (`common/hmictl.c`,
  see `docs/homebrew.md`). Status/errors print to the console and are drawn on the panel
  only while no frames are flowing. `rawplay.sh` pauses `buttons`; the HMI keeps running.
* **HMI windows with `--hmi`**: the HMI keeps drawing into the panel background while a
  small helper process owns layer 1 above it for the video. Two things open a window: a
  climate fascia key (`HMI_WINDOW_MS` = 1 s after the last key, a held key holds it open)
  and reverse gear, which is a state rather than an edge, so the window stays up for as
  long as the gear is engaged and closes when it is not (a brief shift through reverse
  still gets the minimum 1 s). A day/night switch does **not** open one: the HMI is already
  running, so it can apply the new theme offscreen while the video stays up. While the
  window is open the player **keeps reading the link**: `LR_AUDIO` chunks are played
  exactly as during the video, and a video message is read into the scratch ring and acked
  stale without ever touching the panel mapping, so audio never stops and the HMI's bar
  is not painted over. The host's two-frame window stays fed by the stale acks, so PCM
  interleaved behind a picture is never held. The layer helper is killed on window open
  (io-display disables layer 1 on client death, so the HMI's own background and climate
  bar are visible with the HMI still running) and a fresh helper attaches layer 1 after
  the window; that attach, and the `buttons` restart, run in the background while the main
  loop still drains audio. A fresh layer process is deliberate: reattaching layer 1 inside
  the long-lived player after the HMI has used the display can leave the layer hidden.
  The climate bar is raised by a `buttons` event, so the player brings the frozen `buttons`
  service back for the window the way the session resume does: SIGKILL it by pid and let
  `ham` start a clean one, never a SIGCONT (which would replay every panel event queued
  during the video as one burst), then SIGSTOP the fresh process when the window closes.
  The main loop owns every stop/resume so no in-flight bulk-in can land in the panel buffer
  while the HMI draws; like the layer attach, the slower `buttons` recovery is a worker
  thread precisely so it cannot drain the PCM ring at the start of a window. `rawplay.sh`
  always passes the flag.
* **The button and vehicle readers are self-healing**: `/dev/ipc/0` is a monitor
  connection that can go quiet or fail after an HMI stop/resume, and the panel then stays
  deaf for the rest of the run while the `buttons` service and the HMI keep working. the
  panel reader in the ICC2 SDK's `input.c` reopens the monitor after a read error or 5 s
  without a frame and keeps the previous bitmap, so the first frame after the gap still
  reports what changed (the climate/reverse windows restart `buttons` and can leave the
  panel monitor quiet for about 1-2.5 s, so that is not a live link). the player's own
  `vehicle.state`/`vehicle.config` reader does the same 5 s reopen, and asks for the
  current state when the monitor opens so a player started while reverse is already
  engaged knows without waiting for a gear change.
* **A hidden HMI must not accumulate `buttons` events**: with the panel behind the video
  every panel event `buttons` sends blocks in its queue and the whole backlog replays as
  one burst when the HMI becomes visible (volume jumps, menus open by themselves).
  `rawplay.sh` and the launcher/menu SIGSTOP `buttons` for the session and SIGKILL the
  frozen process on the way out, so its `ham` guard starts a clean one and the queued frames
  die with the old connection. The
  kill names the pids a `slay -p buttons` listed, never the process name: a name-based slay
  scans `/proc` and can catch the fresh `ham` respawn before it has registered, after which
  nothing restarts it and the panel stays deaf in the HMI (no source, no power, no volume
  knob) even though homebrew still sees it. A pid alone is not proof of life even when it is
  killed by pid - a respawn can die in that registration window too - so after the kill the
  resume confirms the process survives a settle and starts one itself when nothing does, the
  same three-round way `common/hmictl.c` does (and `stickwatch.sh` from outside a session).
  The resumed HMI only ever sees the current panel state. The one exception is a climate
  window: `buttons` is restarted for it (SIGKILL by pid and a fresh `ham` process, so the
  queued backlog dies with the old connection, not a SIGCONT that would replay it) and
  SIGSTOPped again when it closes, still under the session's pause marker, so the session
  resume kills it as usual.

### 2.4 Host: `rawplay/rawlink`

`rawplay/rawlink.c` is one binary with three roles — `stream` (the sender), `gadget` (the
configfs/FunctionFS bridge) and `run` (both, the real-car appliance mode). It speaks the
wire protocol byte for byte (MODE/FRAME fields and framing, `LI` parsing, window/ready/ack
handling).

* Source set: `--wayland` (the live headless weston session, the appliance source),
  `--test` (moving red box + static blue box at `(20,380)`), `--motion`, `--file`. The
  synthetic sources are ffmpeg, which outputs `-pix_fmt rgb565le -f rawvideo -` at the
  requested fps; frames are read whole (768 000 B). `--wayland` needs no ffmpeg, no X
  server and no window capture: see the capture note below.
* **Wayland capture**: `--wayland NAME` connects to weston's socket and creates a
  `weston_capture_v1` source for the output (the protocol's framebuffer source). The
  compositor captures into a client `wl_shm` buffer on every repaint, and a capture thread
  converts the XRGB8888/ARGB8888 pixels to the panel's RGB565LE and pushes whole frames
  into the same pipe the ffmpeg sources use, so the sender loop is unchanged. The weston
  output is run with `--refresh-rate 0`, which makes it repaint *only* when a capture is
  requested; the thread paces captures at `--fps`, so no compositor cpu is spent on frames
  the unit cannot take. `weston_capture_v1` is a privileged protocol: weston refuses every
  shot with `unauthorized` unless an authority allows it, and the appliance's weston runs
  with `--debug` (its allow-all screenshot authority; a single-user kiosk). The connection
  is retried and the source rebuilt if weston restarts, and a size other than the wire
  geometry, an unsupported format or a disappearing output all log and retry visibly.
  A GL-rendered session can deliver bottom-up frames on drivers without
  `GL_ANGLE_pack_reverse_row_order` (weston's async capture path flips based on that
  extension, not on the real y orientation; NVIDIA is the common case), so `--flip`
  reverses the rows in the conversion. Pixman sessions never need it.
  The repo carries the vendored `weston-output-capture.xml` (`rawplay/protocol/`) and
  generates the client glue with `wayland-scanner` at build time.
* Sends `MODE` at start (and again whenever a reader heartbeat arrives), then one picture
  message per captured frame with `--fps` pacing — a whole `FRAME`, an `LR_BANDS` row run
  set, or an `LR_DELTA` pixel run set, whichever is cheapest for that picture. A window of
  `--window 2` frames is kept unacked (keeps one frame on the wire while one displays).
  Open loop `--window 0` is available for the drop-stale test.
* Parses `LI` upstream: touch and the panel keys are injected into the host session
  through the `weston-touch` module's unix socket, so they are real `wl_touch`/wayland
  keyboard events with no X server and no XTest (`weston-touch.c` 'd/m/u/c' and 'k').
  Injection is enabled even when the socket is not there yet (the appliance boots rawlink
  before weston) and the connect is retried on use, so a touch that arrives after weston
  comes up still lands. Knob messages are consumed and left alone: livi has no default
  binding for them. The panel buttons that livi has default key bindings for are tapped on
  the press edge as **linux evdev key codes**, from the ipc channel 6 bit the unit sends
  (docs/v850-ipc-protocol.md, `iccbuttons/iccbuttons.c`): **back / home (25) → evdev 14
  `Backspace` back**, **menu (28) → evdev 35 `H` home**, **seek down (29) → evdev 48 `B`
  previous**, **seek up (30) → evdev 49 `N` next**, **swc phone (46) → evdev 47 `V` voice
  assistant**, **swc seek (48) → evdev 49 `N` next**. The press edge only: a release is
  the other half of the same tap, and tapping it again would fire the livi action twice.
  Buttons with no binding are ignored, and nothing in the unit's own handling changes (it
  sees the same bitmap it always has). Type 8 feeds the window and the latency statistics.
  `--events` writes a machine-readable log for the benchmark harness: `touch`, `button`
  (with the `key N` an evdev-coded press taps), and `drawn` lines. A stale
  `/tmp/livi-touch.sock` (weston gone, file left behind) is reconnected on use rather than
  disabling injection.
* **The socket is written non-blocking, newest-wins.** A slow guest must never sit the
  read loop in a 768 KB `sendall` while acks and touches wait behind it: at most the
  window's frames are buffered, and a frame captured while that is full is dropped at the
  source (counted in the stats as `dropped`). The panel always gets the newest picture and
  input stays immediate regardless of frame rate. `--window 0` is bounded the same way.
* **`run` mode moves a whole frame per pipe fill and a quarter of one per FunctionFS
  write.** FunctionFS allows exactly one bulk-in request per endpoint and a synchronous
  `write()` blocks until it completes, so the per-write userspace wakeup lands between
  every chunk. Without audio the video pipe is 1 MB (a whole 768 KB frame fits, so the
  sender keeps the endpoint fed while it captures the next frame) and the bridge
  reads/writes in 256 KB chunks (three remotes instead of twelve per frame). With audio
  the pipe is 256 KB: at most one 256 KB ffs request plus the sender's next fill can sit
  in front of a PCM message, instead of most of a frame. This is what keeps a phone that
  idles in deep CPU states from painting the panel line by line; see section 3.
* A fresh reader's first heartbeat resets the latency window and discards acks for frames
  that were queued before the reader existed, so a one or two second startup wait no
  longer shows up forever as `latency ... max` in `--stats`.
* A run of `LI` touch messages in one read is coalesced to its newest sample before
  injection (a different message or the end of the read flushes it): a replayed queue or
  the driver's once-a-millisecond stream can no longer move the host pointer through stale
  positions and presses. `rawplay/rawlink.c` (`touch_flush`) implements that policy and
  `rawplay/test_rawlink.py` checks it.
* **The capture itself must not buffer.** the wayland source always has at most one frame
  in the in-flight capture task and one in the pipe: the thread waits for `complete`,
  converts and writes it, and only then asks for the next repaint, so there is no queue to
  build lag. The weston session is run with `--refresh-rate 0` (repaint only on capture),
  which is what makes the capture the sole clock: no compositor work happens between
  frames, and `--fps` paces the whole chain. The synthetic ffmpeg sources are paced by
  ffmpeg (`-re`, `-framerate`/`-r`) and default to 30 fps.
* No encoding, no bitrate, no VBV, no keyframes: the host writes each captured frame once.
* **A host that does not fall over**: a lost unix socket is retried, a dead ffmpeg pipe is
  respawned, malformed `LI` messages are skipped, and the gadget is rebound if functionfs
  unbinds -- including while a `stream` client is connected, where the bridge thread
  services the rebind because the accept loop is blocked in that connection. The ack
  watchdog counts progress of the credit window, not any `LI` message, so a lost picture
  ack cannot be hidden behind the unit's ready heartbeats. The only clean exits are
  `--seconds` and a signal.

### 2.4.1 Host audio pipeline

`rawlink` has two independent audio paths:

* **Downstream** (`--audio`, `--audio-in PATH`, `--audio-cmd CMD`, or `--audio-test`):
  it reads raw s16le/44100/stereo from a FIFO or from a child process's stdout, cuts it
  into 20 ms chunks, and sends `LR_AUDIO_CFG` + `LR_AUDIO` after the unit advertises
  `LI_AUDIO_CFG`. The default appliance wrapper uses the default sink's monitor, so it
  works both with a DAC card and with the null-sink fallback:

  ```sh
  --audio --audio-cmd 'sink=$(pactl get-default-sink);
      exec parec --device="$sink.monitor" --format=s16le --rate=44100 --channels=2 --raw'
  ```

* **Upstream** (`--audio-out PATH`): `LI_AUDIO` payloads are written to a FIFO. On the
  appliance `livi-pulse` loads `module-pipe-source source_name=livi-car-mic file=/run/livi-audio/car-mic
  format=u8 rate=8000 channels=1`; that source is the default, so LIVI's phone/assistant
  uplink opens the car microphone without any LIVI-Lite change. `--audio-out` no longer
  implies `--audio`: on its own it keeps the `LI_AUDIO_CFG` handshake and the
  microphone uplink but never sends downstream PCM. The PCM5102A appliance image uses
  that microphone-only mode (LIVI's playback stays on the local DAC), while the default
  image forwards the default sink as above.

`--audio-test` generates a 1 kHz downstream tone and is what the tests use; `--audio-in`
loops a raw file at EOF. The PC client has matching `--audio`, `--audio-dump FILE`,
`--mic`, `--mic-test` and `--mic-dump FILE` options, so the whole path can be exercised
without a car or a capture device.

`parec` is used for the default-sink monitor instead of `module-pipe-sink`: a pipe sink
fed by PulseAudio renders as fast as its reader drains it and fills the rest with
silence, which made a short tone disappear into a burst of silence. The monitor tap is
the same PCM the DAC/null sink actually plays and is paced by PulseAudio.



* **YUV→RGB conversion and scaling on the IPU**: not reachable through the shipped QNX
  stack (section 1.2). The host does the conversion (it is free there — the source is
  already RGB) and sends exactly the panel's format at exactly its size; the unit's CPU is
  spared entirely, which is the optimisation that matters under `--icount 2`.
* **Isochronous endpoints**: not used. Bulk with 2 frames of window is simpler, has no
  reserved bandwidth, and the ACK-driven window already bounds latency.
* **Double-buffered scanout / vsync-synchronised flips**: unavailable: the SDC foreground
  overlay cannot be programmed and the background plane has a single driver-owned buffer,
  so the frame is written into the visible buffer in place (progressive display, possible
  tearing at frame boundaries). A double-buffered extension is future work (section 6).

## 3. USB transport notes (emulator and hardware)

These are the transport facts that shaped rawplay; they apply to any application on the
gadget's vendor interface.

* **qemu's EHCI does not retire the remaining qTDs of a multi-qTD bulk-IN URB** when the
  device returns a short packet, so the guest reads in **16 KB URBs (one qTD)**, 4 in
  flight. On real hardware this bug does not exist, but 16 KB URBs are harmless there.
* **qemu's `usb-livi` buffers only 64 KB** toward the device and has no pacing; the unix
  socket backpressures the host. A 768 KB raw frame must therefore be **streamed in
  chunks**, not delivered atomically. The ring is now 1 MB (`LIVI_BUF`) and
  `CHR_READ_BUF_LEN` is 64 KB, otherwise a frame is delivered through the qemu main loop a
  sliver at a time while the guest waits.
* **`usb-livi` has a `chunked` property**: when set, the vendor bulk-in endpoint naks
  until a whole request fits in its ring instead of returning a short packet, which is
  what functionfs does on real hardware. `hmi.py --livi-usb` sets it, fresh boot and hotplug.
  Without it the zero-copy path sees short
  completions, and rawplay announces the fallback and switches to the staging ring after
  the second short completion rather than compacting a whole frame.
* **Every bulk-in request is a whole number of max packets** (512 high speed). The device
  sends maxpacket-sized packets and does not know the host's request size; a request that
  is not a multiple of the maxpacket makes the host drop the tail of the last packet and
  the ehci side error the transfer (`USBD_STATUS_CMP_ERR`/IO on every read). qemu's
  `chunked=on` model honours request sizes, so this only shows up on hardware. The
  maxpacket-padded FRAME header (section 2.2) means the receiver never needs a sub-packet
  tail read for a frame at all; a short read that does carry a tail keeps the overshoot in
  `rxbuf` for the next read.
* **A bulk-in error is recovered, not fatal.** The QNX stack can hand back a completion
  with `USBD_STATUS_CMP_ERR` under load (seen at 120 fps in the emulator, and as the
  every-read error on a real car). The bytes of that transfer are gone, so rawplay drops
  the frame it was reading (acks it stale, so the host's window moves on) and scans for
  the next `LR` header. The urbs that were still in flight belong to the abandoned frame,
  so they are tagged: the next read consumes their completions without copying
  (`abandon_read`/`rx_drop`) instead of waiting for them or letting a late completion land
  in the wrong place. Recovery is therefore immediate; a halted pipe is reset in the
  completion path once nothing is in flight. Before this, the read waited on bytes that had
  already been consumed and the link died with "usb read failed" once the quiet timeout
  expired.
* **Do not abort urbs on this stack.** A read timeout followed by `usbd_abort_pipe()` can
  segfault the completion thread (exit 139) when the stack never hands the cancelled urb
  back. The transport therefore never aborts: it waits for the gadget or for the removal
  callback (`dead`). This also means no startup flush is needed; the host window bounds
  the pre-ack queue to two frames.
* **URB size is the guest-CPU lever.** 16 KB urbs cost a guest round trip each: 47
  urbs/frame measured ~44 ms/frame of guest time. 256 KB urbs (3 per frame, last sized to
  the remainder) give **~4.1 ms/frame** in direct mode at host speed. `--urb` sets the
  size (default 262144, min 512, max 1048576 — the staging ring slots stay 256 KB, so a
  larger urb only changes how the direct path splits a frame; one whole frame per urb was
  no faster than three 256 KB ones, and 16384 made no difference to the old real-car direct
  stall). The same lever applies to small protocol payloads: at `--icount 2` a 64 KB URB
  costs 9-12 ms/frame while 256 KB URBs cost ~2 ms, which is why a delta payload is padded
  to whole maxpackets (one request) and never split into a sub-packet tail.
* **A message split across two socket writes is two USB transfers.** qemu's chardev hands
  the device whatever the socket read returned. If the unit sees the 512-byte header
  first, it reads the header, then waits for the payload in a second bulk-in request; each
  request has a fixed turnaround on this stack and the small message becomes tens of
  milliseconds under icount. The sender therefore asks for a 4 MB `SO_SNDBUF` and queues a
  whole delta/band message in one non-blocking write (`partial 0` in its stats). The
  run-mode pipe is already 1 MB.
* **The zero-copy path used to stall on real hardware after the first few frames.** The
  host's bulk-in reads stopped completing while the gadget's write blocked; `--urb 16384`
  stalled the same way, so it was not the urb size. The 2026-11 cause was that direct mode
  was applied to **every** read after MODE, including headers, AUDIO_CFG payloads and
  audio, whose destinations are stack/static buffers and not DMA-safe. With audio
  interleaved the stream slipped and the unit parsed an AUDIO_CFG payload as MODE
  (`host mode 1x44100...`), then exited. `raw_usb_read_direct()` is now used only for the
  panel payload; every protocol read stays on the `usbd_alloc` staging ring even when
  direct is selected. In a 20 s real-car run direct drew 290/290 frames at 14.4 fps and
  51.5 ms/frame, 0 stale and 0 errors, while staged drew 158/158 at 7.9 fps and
  81.3 ms/frame (section 4). The player binary still defaults to staged when run bare;
  `rawplay.sh` and the launcher/menu pass `--direct` by default and the path falls back
  automatically if the stack refuses it.
* On a real car the gadget is unchanged: functionfs already delivers request-sized
  transfers because the bridge writes whole chunks, and the wire, not qemu's ring, is the
  limit.
* **FunctionFS is stop-and-wait with one request per endpoint.** `f_fs.c`'s synchronous
  `write()` path queues the endpoint's single `usb_request` and waits for its completion
  before the writer can queue the next one; the gap is USB transfer + completion IRQ +
  userspace wakeup. At 64 KB a chunk is ~1.4 ms of high-speed wire time, so on a host that
  leaves deep CPU idle slowly (a phone with the screen off, `cpu-power-collapse` at a
  270 µs exit latency) the gap dominates and the link crawls; the panel paints a frame
  line by line. The bridge moves 256 KB per write over a 1 MB pipe. If a host
  still caps out, the next step is native AIO (`io_submit`) on ep1, which lets
  several requests be outstanding at once — synchronous writes cannot.

## 4. Performance

`rawplay/bench.py` is the only source for numbers. It runs the raw pipeline end to end over
the gadget, checks the test pattern's screendump pixels and the mass-storage mount, uses
QMP clicks for touch, and can record the panel to a video. `--climate` (snapshot resume,
not `--boot`) presses a climate key while the video runs and checks the HMI window: one
open/close pair on the console for the HMI and one for the restarted/stopped `buttons`
service (the climate bar is raised by a buttons event), a displayed-frame ack gap of about
a second, the panel changing to the HMI and back, and no window for a non-climate key.
`--vehicle` (also snapshot resume) drives day/night and gear through the emulator's v850.
A day/night switch must leave the video up now that the HMI themes itself in the background;
a gear change to reverse brings the HMI back and it stays past the window's deadline until
the gear leaves reverse, and the video resumes after it.
`--direct` runs the zero-copy path the table above was measured on; without it the
benchmark runs the staged default, which is what a real unit uses, so compare builds under
the same flags. A
host-speed (no icount) mode exists for iteration; the `--icount 2` numbers are the ones
that count.

Why `--icount 2`: by default qemu runs the cpu as fast as the host allows, so the emulator
is faster than the real 532 MHz chip and the fps counter is optimistic. `--icount N` ties
the guest clock to instructions executed at 2^N ns each, which makes the guest perceive a
fixed speed no matter the host:

* N=1 is about 500 mips, N=2 about 250 (closest to the real arm11's effective throughput),
  N=3 about 125.
* it is deterministic and the whole emulator then runs slower than real time.
* it is still optimistic: qemu models neither the cache nor the 133 MHz sdram, and those
  stalls dominate real arm11 performance. Treat it as an upper bound, not a measurement.

Representative numbers, `--boot --icount 2`, one fresh boot per run, motion source at
60 fps, 10 guest seconds, six QMP clicks for touch, no other emulator running. "before"
is the same harness on the build before the 2026-10 work (host and unit from that tree);
"after" is the current one:

| path | build | wall frames/s | rawplay guest fps (source) | ms/frame | latency avg / p95 / max | touch round-trip |
|---|---|---|---|---|---|---|
| `--direct` | before | 58.9 | 97.9 (60.0) | 9.9 | 20.9 / 24.1 / 41.7 ms | 66.6 ms |
| `--direct` | after | 59.0 | 92.4 (60.0) | 1.5 | 4.0 / 5.2 / 26.7 ms | 52.5 ms |
| `--stage` | before | 58.1 | 101.2 (60.0) | 9.7 | 21.3 / 25.1 / 59.9 ms | 70.3 ms |
| `--stage` | after | 58.4 | 90.5 (60.0) | 3.6 | 8.4 / 10.9 / 49.8 ms | 52.6 ms |

The direct rows are the emulator's zero-copy path; the staged rows are what a real unit
runs (section 3). The latency column is the host's send-to-ack sample (the `drawn`
events): the ack leaves the unit the moment the frame lands, so it is the time the bytes
spend on the wire plus the read, not a poll or a display interval. The after build's ack
no longer waits for the first bytes of the next frame — every `LR` message is padded to
whole 512-byte packets (section 2.2) — which is what took the 60 fps latency from about a
frame period to a few milliseconds. The touch round trip includes the QMP injection, so
the unit-side time is smaller than the number printed.

At `--icount 3` (half the guest clock again) the same direct case shows where the old
build starts to pay for the per-ack wait and its guest work:

| build | wall frames/s | rawplay guest fps | ms/frame | latency avg / p95 / max | touch round-trip |
|---|---|---|---|---|---|
| before | 37.1 | 51.2 | 18.9 | 19.2 / 21.1 / 39.9 ms | 37.5 ms |
| after | 38.9 | 53.6 | 1.8 | 3.2 / 4.6 / 27.4 ms | 32.2 ms |

Latency stays at about a frame period for the before build while the after build stays at
a few milliseconds, and at this clock the before build's ~19 ms/frame of guest work starts
to bind the wall rate, which is where the after build's lower per-frame cost turns into
frames (+4.9%). Both `--icount 3` runs failed the mass-storage mount check at boot (the
stick enumeration times out at that clock; the vendor interface, the pipeline and the
checks that matter here are unaffected and identical on both builds).

The host read loop never blocks on the video socket, so even when a source is ahead of the
panel only the newest frame is sent and a touch is injected the moment it arrives.
`--window 2` (plus the one frame being flushed) bounds what the panel can lag by, and a
fresh reader resets the latency window. `--window 1` was tried and dropped: with one frame
unacked the reader's next bulk-in urb sits unanswered across the whole ack round trip, and
under `--icount 2` the emulator's endpoint errors that long naking transfer (the reader
recovers and resyncs, but every frame pays for it). The guest's own fps number moves with
the icount clock and host load; rawplay's stats print the source cadence next to it
(`fps (source N)`) so it is clear the panel is showing every frame the host sent. A frame
rate that still looks low is the source's, not the pipeline's: 768 KB/frame at 15 fps is
92 Mbit/s.

### Changed rows and bounded audio (2026-11)

The 2026-11 sender no longer copies a captured picture into a second transmit buffer: the
capture lands in a whole-frame buffer with the 512-byte LR header reserved in front, and a
raw frame goes from there to the socket/pipe in place. It also chooses the cheapest picture
form the unit advertised, and keeps the audio queue shallow. A/B against
`ff7da0966dccba721a1ce315711d893955c3a9a1` on the same harness, one fresh boot per run:

| run | build | frames | wall fps | guest fps | ms/frame | latency avg / p95 / max | touch |
|---|---|---|---|---|---|---|---|
| `--boot --icount 2`, motion 60, 10 s, `--direct` | ff7da09 | 945 | 52.4 | 94.4 | 1.9 | 5.1 / 8.4 / 112.7 ms | 59.9 ms |
| same | current raw | 972 | 52.1 | 97.2 | 1.9 | 5.8 / 8.7 / 121.8 ms | 60.9 ms |
| `--boot --icount 2`, test card 60, 10 s, `--direct` | current bands | 896 | 52.5 | 89.5 | 0.6 | 3.0 / 5.4 / 111.6 ms | 53.7 ms |
| host speed, motion 60, 8 s, `--direct` | ff7da09 | 398 | 47.3 | 49.7 | 4.1 | 7.9 / 31.2 / 80.7 ms | 35.4 ms |
| same | current raw | 453 | 53.9 | 56.6 | 3.8 | 7.8 / 30.9 / 96.3 ms | 50.3 ms |

Run-to-run host noise is a few frames and several tenths of a millisecond on this harness
(the windows VM sharing the machine is part of it); the host-speed row and the static-card
row show the pipeline changes clearly, while the 60 fps icount row is pinned near the
emulator's own ~52 fps delivery ceiling in both builds. The test card is static, so the
bands path sends a 1 KB empty map per frame after the first picture: the panel still gets
a frame/ack cadence and the 0.6 ms/frame guest cost shows what a mostly static UI pays.

The audio path follows the same rule: six 20 ms chunks may wait downstream (120 ms worst
case behind a slow link), the unit starts at four chunks (80 ms) and only grows to six
after an underrun, and the codec ring is two 20 ms fragments. In the emulator audio test
the host sent 451 chunks with 0 drops through a 9 s run; the socket audio test still
checks the downstream tone and the byte-exact microphone loopback. The appliance's
`parec` now asks the default sink's monitor for 60 ms latency / 20 ms process time
instead of PulseAudio's multi-hundred-ms default.

#### Full-rate video and audio (2026-11)

A 24 fps full-screen picture is one 768 512-byte message on a link measured at
18.8 MB/s, so a frame owns the wire for about 41 ms. That is a bandwidth/ordering limit,
not the unit cpu: under `--icount 2`, `--direct` costs about 1.4 ms of guest time per raw
frame, far below the 41 ms frame period.

The old run-mode pipe could hold most of a frame in front of a PCM message, and the
three-chunk queue plus the unit's 60 ms start sat exactly on the resulting delay, so a
scheduling hiccup dropped voice and the unit played a gap. The fix keeps the one-message
video path (so video fps and ack latency are unchanged) and gives audio the margins:

* the host audio queue is six 20 ms chunks (120 ms), so a burst is delayed and played
  instead of dropped;
* with audio the run-mode video pipe is 256 KB, so at most one 256 KB ffs request plus the
  sender's next fill can sit in front of PCM, not most of a frame;
* the unit starts playback at four chunks (80 ms), which covers one full-frame wait plus
  the pipe, and still grows to six only after an underrun;
* if the audio queue does reach its bound, the sender drops the next video frame at the
  source rather than dropping PCM.

`bench.py --boot --icount 2 --source motion --fps 24 --audio --direct --seconds 10`,
fresh boots, old = tag `1.4.0`:

| build | source frames | guest fps | latency avg | median | p95 |
|---|---:|---:|---:|---:|---:|
| 1.4.0, 3 runs | 284-303 | 28.4-30.3 | 4.5-4.6 ms | 3.7-3.8 ms | 6.2-6.4 ms |
| this build, 4 runs | 282-307 | 28.1-30.7 | 4.7-5.4 ms* | 3.7-4.0 ms | 6.6-7.1 ms |

\* the 5.4 average is one run with a single 224 ms startup outlier; its median was 3.7
and p95 6.7 ms. Fps and median latency are inside the same run-to-run spread, and the
no-audio 60 fps case is also unchanged (`--icount 2`, motion 60): 1.4.0 88.8 guest fps /
4.3 ms avg, this build 91.5 / 4.0 ms. A socket sink paced at 18.8 MB/s with full-screen
motion plus `--audio-test` shows a ~64 ms maximum PCM gap; the unit's 80 ms start covers
that rather than playing a gap. On the appliance, `rawlink` stats' `drops` and the unit's
`under` counter (both printed) are the field check.

#### Changed-pixel updates and whole-message writes (2026-12)

The sender now picks the cheapest picture form per captured frame (raw, changed rows or
changed pixels) and queues each message with one socket write; the unit keeps the raw
zero-copy DMA path for complete pictures, decodes a delta run-by-run with 32-bit copies,
and acks only after the runs are on the panel. A fresh overlay surface after an HMI window
is signalled with ack status bit 2, so the host sends a whole picture next instead of
diffing against a surface that no longer holds it. A 4 MB socket send buffer keeps one
delta/band message from being split across two reads; that split was worth tens of
milliseconds per frame under `--icount`.

Same harness, one fresh boot per run, source `motion`, 10 guest seconds, one run per cell.
"old" is the build at the start of this work, "new" is this one. Under `--icount` the
guest clock and the wall clock diverge, so `frames` and guest fps move with how long the
guest takes to reach its deadline; **wall fps is the delivered throughput**.

| run | build | frames | wall fps | guest fps | ms/frame | latency avg / p95 / max | touch |
|---|---|---:|---:|---:|---:|---|---:|
| i2, 60 fps, direct | old | 922 | 51.9 | 92.1 | 2.0 | 4.9 / 5.4 / 388.8 ms | 57.0 ms |
| i2, 60 fps, direct | new | 872 | 52.7 | 87.1 | 1.3 | 3.6 / 4.7 / 70.3 ms | 53.5 ms |
| i2, 60 fps, staged | old | 929 | 52.0 | 92.9 | 3.8 | 9.0 / 11.7 / 181.6 ms | 54.9 ms |
| i2, 60 fps, staged | new | 900 | 53.0 | 89.9 | 1.2 | 3.3 / 4.3 / 23.1 ms | 53.6 ms |
| i2, 240 fps, direct | old | 4739 | 196.5 | 473.9 | 1.5 | 5.4 / 9.4 / 83.9 ms | 80.6 ms |
| i2, 240 fps, direct | new | 3849 | 210.4 | 384.8 | 0.8 | 2.9 / 4.0 / 42.4 ms | 68.0 ms |
| i3, 60 fps, direct | old | 522 | 53.4 | 52.1 | 1.7 | 3.3 / 4.1 / 21.7 ms | 30.5 ms |
| i3, 60 fps, direct | new | 447 | 48.9 | 44.6 | 2.1 | 3.7 / 5.9 / 176.6 ms | 32.2 ms |
| i3, 240 fps, direct | old | 2847 | 210.6 | 284.6 | 1.7 | 3.3 / 5.0 / 126.4 ms | 48.1 ms |
| i3, 240 fps, direct | new | 2042 | 204.3 | 204.2 | 1.8 | 2.4 / 3.1 / 46.5 ms | 33.5 ms |

The 240 fps rows are a stress test far above the panel's rate: the emulator's gadget has
no wire cost, so the raw path is not bandwidth limited there. The new path still raises
delivered throughput (210.4 vs 196.5 wall fps) and cuts latency, but the bigger win is at
the panel's rate. The i3/60 direct row is the one case where the scatter decode costs more
guest time than the raw DMA it replaces (1.7 vs 2.1 ms/frame); see the wire-capped row
below, which is the real-car case.

The emulator's `usb-livi` has no wire cost, while a real high-speed port carries about
35-45 MB/s. `bench.py --link-mb 30` puts a 30 MB/s token bucket between `rawlink` and qemu
(same boots and source, upstream untouched), which is the fair A/B for the car:

| run | build | frames | wall fps | guest fps | ms/frame | latency avg / p95 / max | touch | wire |
|---|---|---:|---:|---:|---:|---|---:|---:|
| i2, 60 fps, 30 MB/s | old | 581 | 34.6 | 58.1 | 16.0 | 16.4 / 22.6 / 68.6 ms | 53.6 ms | 26.6 MB/s |
| i2, 60 fps, 30 MB/s | new | 878 | 53.0 | 87.7 | 1.2 | 3.8 / 5.4 / 74.9 ms | 52.8 ms | 3.7 MB/s |
| i3, 60 fps, 30 MB/s | old | 302 | 31.7 | 30.1 | 29.2 | 17.5 / 22.1 / 345.9 ms | 32.4 ms | 26.8 MB/s |
| i3, 60 fps, 30 MB/s | new | 478 | 52.5 | 47.7 | 2.3 | 2.9 / 6.0 / 37.6 ms | 31.8 ms | 3.7 MB/s |

At the same wire cap the old raw stream settles at 34.6 fps (it cannot carry 768 512-byte
frames at 60 fps through 30 MB/s), while the delta stream uses 3.7 MB/s, stays
source-limited at 53.0 fps and cuts latency by 4.3x. At icount 3, the conservative
stand-in for the real 532 MHz arm11, the gap is 31.7 vs 52.5 fps (+66%) and 17.5 vs
2.9 ms. That is the case the real unit is in. The appliance runs the panel's 24 fps
capture; at 60 fps the raw stream alone would need 46 MB/s, so the delta path is what
makes a 60 fps panel rate possible at all.

#### Touch latency

The unit's touch path was already event driven: `input.c` posts the queue, `rawplay`'s
input thread wakes on the semaphore, and the writer drains input before acks. Instrumenting
the handoff showed the queue + OUT write costs **0.0 ms** of guest time, so there is no
rawplay-side queueing to remove. The ~52 ms at icount 2 is the devi-tsc2007 driver's
multi-sample acceptance (two X/Y pairs per press, 1 ms sample delay, 21 ms release timer)
plus the emulated TSC2007/QMP injection; that is below rawplay.

Video load is the part rawplay can affect. At 240 fps full-frame motion the old stream kept
the OUT endpoint and qemu main loop busy enough that a touch waited behind acks and frame
traffic: 8 clicks averaged 77.6 ms (median 79.0). The delta stream is ~3.7 MB/s and the
writer batches queued acks, so the same load now averages 60.1 ms (median 56.8), 22% lower.
At the panel's 60 fps the two builds are the same within noise (53.4 vs 52.2 ms; medians
52.6 vs 52.5). An 8-click A/B at i2, `--source test --fps 60`, is the source for both rows.

### Direct zero-copy on the real car (2026-11)

The table below used `--acm-mode -1`; the current default is `--acm-mode 9` (USB).

Two 20 s field runs on the same unit and appliance, 800x480 RGB565, with the debug stick
and the ACM source left alone (`--acm-mode -1`):

| path | frames | drawn | stale | fps | ms/frame | source | errors | drop in/ack/mic |
|---|---|---|---|---|---|---|---|---|
| `--direct` | 290 | 290 | 0 | 14.4 | 51.5 | 14.9 | 0 | 15/0/0 |
| staged | 158 | 158 | 0 | 7.9 | 81.3 | 8.8 | 0 | 7/0/0 |

The source rate was the host's capture cadence, not the wire limit; direct matched it and
was the faster path. These are field measurements, not `bench.py`. The old direct build on
the same unit stalled after 3 frames and then exited on a MODE parsed from the AUDIO_CFG
payload; section 3 has the cause and the fix.

### The HMI overlay helper (2026-11)

Keeping the HMI running moved display ownership out of the player: a helper process owns
layer 1 and publishes the surface address, and the player still writes each frame straight
into that mapping. The frame path itself did not change. An A/B against the previous
`rawplay` (same `bench.py` and flags; the host-speed rows use the snapshot, the icount rows
a fresh boot) measured:

| run | build | frames | guest fps | ms/frame | latency avg / p95 | touch |
|---|---|---|---|---|---|---|
| `--stage`, 30 fps, 10 s | before | 298 | 29.7 | 5.8 | 9.1 / 36.7 ms | 41.8 ms |
| `--stage`, 30 fps, 10 s | overlay helper | 293 | 29.3 | 6.1 | 9.1 / 35.4 ms | 35.3 ms |
| `--stage`, 60 fps, 10 s | before | 544 | 54.2 | 6.1 | 10.3 / 44.1 ms | 45.7 ms |
| `--stage`, 60 fps, 10 s | overlay helper | 525 | 52.4 | 6.1 | 10.5 / 44.7 ms | 35.8 ms |
| `--direct`, 60 fps, 10 s (3 runs) | before | 550–567 | 55.0–56.7 | 3.1–3.7 | 7.0–7.5 / 29.2–37.4 ms | 36.1–40.0 ms |
| `--direct`, 60 fps, 10 s (3 runs) | overlay helper | 557–561 | 55.7–56.0 | 3.4–3.7 | 7.4–7.6 / 33.6–37.3 ms | 35.8–37.1 ms |
| `--boot --icount 2`, `--direct`, 30 fps, 8 s | before | 352 | 44.0 | 2.0 | 5.9 / 9.5 ms | 55.3 ms |
| `--boot --icount 2`, `--direct`, 30 fps, 8 s | overlay helper | 344 | 42.9 | 2.1 | 5.7 / 8.0 ms | 52.9 ms |

The spread is host noise, not a frame-path regression: the direct 60 fps runs overlap, and
the two icount runs differ by one tenth of a millisecond per frame. The helper build keeps
the HMI running (the previous build stopped it), so a small amount of extra guest work is
expected; the measured pipeline cost stays inside that spread.

### The wayland-capture change (2026-10)

The sender's capture source changed from ffmpeg `x11grab` on an Xvnc-backed weston to the
in-process `weston_capture_v1` client on a headless weston. Nothing on the unit changed
(`rawplay.c` was not touched), so the two checks are the unit-side `bench.py` A/B and a
host-only capture A/B.

`bench.py --boot --icount 2 --seconds 10 --source motion --fps 60 --direct`, one fresh
boot per build, old = the pre-change rawlink, new = this one:

| build | frames | guest fps | ms/frame | latency avg/p95/max | touch |
|---|---|---|---|---|---|
| old (x11grab) | 1061 | 106.1 | 1.6 | 4.9 / 6.9 / 32.1 ms | 59.9 ms |
| new (wayland) | 1103 | 110.2 | 1.5 | 5.1 / 7.7 / 37.1 ms | 66.7 ms |

The differences are run-to-run host noise (the README table's `after` row, measured on the
same harness in an earlier session, shows the same spread); the per-frame guest work is
identical (1.5 vs 1.6 ms).

The host capture A/B fixes the content (an animating `weston-simple-shm` in a kiosk
session) and the sink (a fake unit that acks every frame), and measures a 10 s / 8 s run
at 30 / 60 fps:

| chain | source fps held | latency avg/p95 | rawlink cpu | weston cpu | xvnc cpu |
|---|---|---|---|---|---|
| old: Xvnc + weston x11 + x11grab | 27.9 / 57.7 | 0.45 / 0.85 ms | 0.41 / 0.61 s | 0.20 / 0.17 s | 0.11 / 0.10 s |
| new: headless weston + capture | 30.0 / 60.0 | 0.40 / 1.05 ms | 0.37 / 0.59 s | 0.14 / 0.20 s | - |

The new path holds the requested cadence (x11grab tops out just under it on this host),
drops the X server's cpu entirely, and has the same or slightly lower total chain cost;
latency is unchanged within the ack loop's resolution.

The emulator's numbers are an upper bound: it is high speed with no wire cost, while a
stock unit's `force_fs` port cannot carry 768 KB/frame at all, and real hardware has
cache/sdram stalls qemu does not model.

## 5. Build, run and test

### Build

* Unit code: `make out/rawplay`.
* C host: `make -C rawplay rawlink` (`rawplay/out/rawlink`), then
  `python3 rawplay/test_rawlink.py`
  (descriptors against the frozen device bytes, protocol bytes vs ffmpeg, changed-row and
  changed-pixel reconstruction byte-for-byte, hostile `LI`, reconnects, a dead ffmpeg,
  SIGTERM, the gadget bridge `rawplay/test_gadget.c` against fifos, the repeated
  audio-config heartbeat, zero frame padding for a geometry that is not a whole maxpacket,
  caps not leaking across a reconnect, and the
  `weston_capture_v1` path against a real headless weston when it is installed). Needs wayland-client and `wayland-scanner` at build time (`wayland-dev`);
  there is no X11 dependency anywhere. `make -C rawplay` also builds the
  `weston-touch.so` module the session loads (weston-devel).
* Unit protocol in the emulator: `python3 rawplay/test_rawplay_qemu.py` (add `--stage` for
  the staging ring, `--no-audio` to check that the player then stops offering the audio
  handshake). It resumes the `started` snapshot, uploads `out/rawplay`, drives it
  with scripted LR messages as the host and checks the LI acks: the handshake, a partial
  before a whole picture (stale + bit 2, not painted), full/bands/delta reconstruction
  against a QMP screendump, a partial whose base seq is not the previous picture (refused
  and repaired), the climate HMI window (updates stale, then bit 2 and normal partials
  after the fresh layer), and the same from the staged transport.
* Audio loopback, no usb: `make out/rawplay && make -C rawplay rawlink linux-client`, then
  `python3 rawplay/test_audio.py`. It runs rawplay-linux against `rawlink stream --test`,
  checks the 1 kHz downstream s16/44.1 stereo tone and the 440 Hz u8/8k mic loopback are
  byte-for-byte the expected 20 ms chunks, that video keeps flowing, and that a
  playback-only client (no `--mic`) still negotiates the downstream stream.
* Audio in the emulator: `python3 rawplay/test_audio_qemu.py` (downstream, qemu wav
  backend) or `AUDIO_QEMU_PA=1 python3 rawplay/test_audio_qemu.py` (PulseAudio null sink
  plus a pipe-source mic tone). It resumes the `started` snapshot, hotplugs usb-livi,
  uploads the new rawplay, and checks the codec output and the upstream mic chunks.
* Real-car gadget runs need the homebrew stick image: `python3 mkusb.py` ->
  `usb.img` (uses `guestfish` if present, falls back to `mtools`).

### Emulator

The display end is **LIVI-Lite** in the virtual wayland session (`rawplay/livi.sh`):
weston's headless backend, kiosk shell, repaint-on-capture, no X server. qemu's `usb-livi`
uses request-sized bulk transfers (`chunked=on`), which is what makes the zero-copy path
work. `livi.sh` runs `/opt/livi/livi-core` (or a source build via `LIVI_CORE`/`LIVI_ROOT`);
the default renderer is pixman, which the appliance runs. On a GPU host
`LIVI_WESTON_RENDERER=gl ./livi.sh start` also works; NVIDIA's GL capture is bottom-up, so
pass rawlink `--flip` there:

    rawplay/livi.sh
    make -C rawplay rawlink
    cd qemu && ./hmi.py --livi-usb              # --icount 2: fresh boot, no --loadvm
    # host, in another shell (hmi.py prints the exact socket path; $XDG_RUNTIME_DIR is
    # where livi.sh put wayland-livi):
    rawplay/out/rawlink stream qemu/usb.<pid>.sock --usb \
        --wayland "$XDG_RUNTIME_DIR/wayland-livi" --stats
    # at the car prompt (start the sender first, rawplay waits 15 s for video):
    upload ../out/rawplay ../rawplay/rawplay.sh
    sh /tmp/rawplay.sh 0 --stats --direct

To run the emulator as the **car end of the physical appliance** (the appliance's real
USB gadget, not the qemu `usb-livi` chardev sender), use the bridge mode:

    python3 rawplay/run_emu_appliance.py
    # VNC on 127.0.0.1:5901; stop with kill $(cat /tmp/emu-appliance.pid)

It claims the physical `1209:1cc2` vendor interface with libusb, relays its bulk endpoints
to qemu's `usb-livi` chardev, resumes the `started` snapshot, attaches `usb.img` as the
stick, and runs `rawplay.sh 0 --direct` from it (`/fs/usb0/homebrew/apps`), so the player
under test is the one the stick carries. `EMU_AUDIO=pa` plays the codec output on the host;
the default writes `/tmp/emu-appliance.wav`. `EMU_VNC=` disables the VNC display.

Raw pipeline alone (fast iteration on the `started` snapshot; the usb stack may need a
restart, which `bench.py` does):

    cd qemu && python3 ../rawplay/bench.py --seconds 8 --source test
    # or under the arm11 stand-in, which requires a fresh boot:
    python3 ../rawplay/bench.py --boot --icount 2 --seconds 8 --source test

`--rawplay PATH` benches another build against the one in `out` (the file must be named
`rawplay`, the unit runs `/tmp/rawplay`), and writes `rawplay/out/bench-result-<label>.json`
next to the printed summary. `--no-bands` and `--no-delta` turn the corresponding partial
update off, so raw and each encoding can be compared under the same source.

`--link-mb N` inserts a rate-limited unix-socket relay between `rawlink` and qemu's
`usb-livi` and caps the downstream direction at N MB/s (upstream acks/touch are untouched).
qemu's gadget has no wire cost, so a raw 60 fps stream can run in the emulator at 46 MB/s
while a real high-speed port tops out around 35-45 MB/s; `--link-mb 30` makes the
emulator pay that wire time and is the fair A/B for a bandwidth-limited car. The relay adds
no code to the unit or the sender.

`rawlink stream|run --no-bands|--no-delta` are the corresponding debug switches. The unit
needs no option: it advertises both encodings in `LI_CAPS` and accepts whichever form the
host chooses.

`--video out.mp4` records the emulated panel (QMP `screendump`) and writes a real-time
video with each captured frame held until the next capture:

    python3 rawplay/bench.py --boot --icount 2 --seconds 10 --source motion --fps 30 \
        --clicks 0 --video rawplay/out/rawplay-run.mp4

Constraints and pitfalls:

* `--icount` requires `--boot`; a non-icount save state must never be resumed under icount.
* `snap.qcow2` is locked by any running qemu: run one emulator at a time, or point
  `SNAPSHOTS` at a copy. QMP accepts a single client; the harness holds it.
* Per-process sockets (`usb.<pid>.sock`, `qmp.<pid>.sock`, ...) make back-to-back runs
  safe; `rawplay/out/` log names are fixed, so serialize benchmark runs.
* Fast visual bench on the snapshot: `cd qemu && python3 tests/snap.py 'upload
  ../out/gfprobe' 'sh /tmp/gfprobe'` (headless, writes `tests/out/sheet.png`).
* to quit the player, `slay rawplay` from another shell; on a car the panel's power button
  ends the session through the car guard.

### Real car

Put the player on the stick image the gadget carries, then stream the virtual wayland
session to the unit; the unit runs it off `/fs/usb0`, nothing is written to it. The port
must be high speed (the jailbroken `io-usb` restart,
`usb/homebrew/apps/usbhs.sh`): the stock `force_fs` port cannot carry 768 KB/frame.

    make -C rawplay rawlink
    make stick                  # copies the player into usb/ and packs usb.img
    rawplay/livi.sh
    sudo rawplay/out/rawlink run --wayland "$XDG_RUNTIME_DIR/wayland-livi" --stats
    # or the two-process split (the gadget needs root for configfs):
    sudo rawplay/out/rawlink gadget --stick usb.img --sock /tmp/livi-raw.sock
    rawplay/out/rawlink stream /tmp/livi-raw.sock --usb \
        --wayland "$XDG_RUNTIME_DIR/wayland-livi" --stats

    # on the unit
    /fs/usb0/homebrew/apps/rawplay.sh 0 --stats --direct

The appliance's `livi-pulse` loads the `livi-car-mic` pipe source and the
`rawlink-wait` wrapper feeds `rawlink` the default sink's monitor. To test both directions
through the real USB link, on the PC:

    sudo env SDL_AUDIODRIVER=dummy rawplay/out/rawplay-linux --usb --headless \
        --audio --audio-dump /tmp/rx.s16 --mic-test --mic-dump /tmp/mic.u8 --seconds 10

and on the appliance, play a known WAV into the default sink and record the mic source:

    export PULSE_SERVER=unix:/run/pulse/native
    parec --device=livi-car-mic --format=u8 --rate=8000 --channels=1 --raw > /tmp/mic.u8 &
    paplay --device=livi-null /tmp/tone-1k.wav

`/tmp/rx.s16` should be s16le/44100/stereo with the tone, `/tmp/mic.u8` should be
u8/8000/mono with the PC's `--mic-test` tone, and the video should stay at ~24 fps.

`rawplay/out/rawlink gadget` is the configfs gadget (functionfs vendor interface + mass
storage, the descriptor bytes the device has always enumerated); `--sock` defaults to
`/tmp/livi-raw.sock`, `--stick` to `usb.img`. The mass storage function still mounts at
`/fs/usb0`.

The unit player is `rawplay --usb [seconds] [--stats] [--direct] [--stage] [--hmi]
[--urb BYTES] [--poll-us US]`. A bare player defaults to staged (read into a usbd_alloc
ring and memcpy to the panel); `rawplay.sh`, the HMI CarPlay plate and the homebrew menu
rows pass `--direct`, which is the zero-copy path that now works on the real unit too:
the frame payload DMAs into the panel mapping while headers, MODE, audio and padding stay on
the staging ring (section 3). The header is validated against the protocol
(reserved byte, known type, mode length, frame length) because raw pixels have no start
code to resync on. Reads are bounded (15 s before the first byte, 5 s once streaming), so
a dead link always ends the run instead of hanging. A bulk-in error mid-frame is not fatal
any more: the frame is dropped and acked stale and the reader resumes at the next header
(section 3). Touches go out as the same `LI` messages; there is no on-screen exit, so the
panel's power button (the car guard around the homebrew session) is what ends a run. A
heartbeat goes out every second and the mode message is refreshed after each one.

To test the gadget with a PC standing in for the car, `rawplay/rawplay-linux.c` is
the same unit end for generic linux (`make -C rawplay linux-client`, needs
libusb-1.0 and sdl2): `rawplay-linux --usb` opens 1209:1cc2 as the USB host, finds
the `0xff` vendor interface by class (whatever its number and endpoint addresses
are) and shows the video in an SDL window with the mouse/keys going back as the
same `LI` messages; `--sock PATH` instead listens for `rawlink stream PATH` so
the sender and the protocol can be exercised with no USB hardware at all.
`--headless` parses, acks and stats without a window, and `--dump DIR` saves
frames as ppm for the pixel checks. `--audio[-dump]` and `--mic[-test|-dump]` use the
same LR/LI audio messages as the car: 20 ms s16le/44100/stereo down, u8/8000/mono up.
`--audio` alone still sends the `LI_AUDIO_CFG` heartbeat (with no chunks behind it),
because that message is the handshake rawlink gates both audio directions on.

On USB the aligned framing needs two details: every bulk-in request is a full buffer
(a request smaller than an already-queued message makes the device babble and libusb
returns `OVERFLOW`), and a timed-out transfer keeps the bytes that did arrive (the
maxpacket-aligned stream has no short packet after a message, so waiting for one would
deadlock a small frame behind the sender's ack window). The parser also keeps a partly
read header across a timeout, so splitting one transfer cannot make it resync inside a
picture. `test_audio.py` covers both audio directions over the socket, and the same
client runs over the real gadget with the `--usb` recipe above.

### Conventions

* C style: no tabs, 4 spaces, `/* */` comments that explain *why*; `rawplay/rawplay.c` and
  `mediaplayer/mediaplayer.c` are the reference. Keep 32-bit QNX APCS assumptions
  (the ICC2 SDK's `qnx.h`, `usbdi.h` are hand-written prototypes; add names only if the stub
  exports them).
* Do not add a software fallback silently: print it and record it in the docs.
* Performance claims only from `rawplay/bench.py`, with the mode (`--icount 2` vs host speed)
  stated. The emulator is an upper bound, not a measurement.
* The panel is 800x480 RGB565; there is no `/dev/fb` (see section 1.2).

## 6. Follow-ups / future work

* Double-buffered scanout (flip at IPU EOF) to remove tearing without a copy; needs a
  DMA-capable second buffer plus either a physical-address API for `usbd_alloc` memory or
  a driver-provided second panel buffer.
* Evaluate making `--direct` the bare player default as well (staged stays the fallback)
  after longer runs and more units; the launcher and menu already use it.
* Revisit IPU YUV/CSC if a later QNX graphics driver exposes the foreground layer.
