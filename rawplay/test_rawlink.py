#!/usr/bin/env python3
# protocol and robustness tests for rawplay/rawlink.c, no emulator needed:
#
#     make -C rawplay rawlink && python3 rawplay/test_rawlink.py
#
# what it proves:
#   * the functionfs descriptor and string blocks are the exact bytes the unit has always
#     enumerated (frozen from the removed livi/usbgadget.py), so the device is unchanged;
#   * against a fake unit, rawlink's LR stream carries ffmpeg's rgb565le output byte for
#     byte: the expected MODE payload, the header layout, and the frame bytes
#     (deterministic source, window 0 so nothing drops);
#   * hostile input cannot kill it: garbage and truncated LI, a unit that goes away
#     mid-stream and comes back, a socket that appears late, an ffmpeg that dies, a huge
#     burst of junk, and SIGTERM (which should end it cleanly);
#   * the icc/swc buttons with a livi binding tap their evdev key on the press edge only,
#     and unmapped buttons are left alone;
#   * against a real headless weston (when it is installed), --wayland captures the
#     compositor's output over weston_capture_v1 into the same rgb565 frames.
import os
import random
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAWLINK = os.path.join(HERE, 'out', 'rawlink')

# frozen from the removed livi/usbgadget.py: the configfs/functionfs device the unit has
# always enumerated. rawlink must keep writing these exact bytes.
DESCRIPTORS = bytes.fromhex(
    '010000003e00000003000000030000000904000002ffffff00070583024000000705040240'
    '00000904000002ffffff000705830200020007050402000200')
STRINGS = bytes.fromhex('02000000100000000000000000000000')

TMP = tempfile.mkdtemp(prefix='rawlink-test-')
PASS, FAIL = [], []


def check(name, ok, detail=''):
    if ok:
        PASS.append(name)
        print(f'  PASS {name}')
    else:
        FAIL.append(name)
        print(f'  FAIL {name}: {detail}')


class FakeUnit(threading.Thread):
    """a unix server standing in for the car: parses LR, records every message, acks
    frames, and can misbehave in the ways the tests need."""

    def __init__(self, path, ack=True, ready=True, garbage=b'', close_every=0,
                 touch=None, touch_burst=b'', knob=None, buttons=(), junk_after=0,
                 touch_after=0.0, caps=0, reset_after=0, stale_after=0,
                 audio_cfg_every=0, caps_conns=None, bogus_ack_after=0,
                 ready_every=0.0):
        super().__init__(daemon=True)
        self.path = path
        self.ack = ack
        self.ready = ready
        self.garbage = garbage
        self.close_every = close_every
        self.touch = touch
        self.touch_burst = touch_burst
        self.knob = knob
        self.buttons = buttons
        self.junk_after = junk_after
        self.touch_after = touch_after
        self.caps = caps
        self.reset_after = reset_after
        self.stale_after = stale_after
        self.audio_cfg_every = audio_cfg_every
        self.caps_conns = caps_conns    # None: advertise caps on every connection
        self.bogus_ack_after = bogus_ack_after
        self.ready_every = ready_every
        self.messages = []              # (type, seq, len, ts, payload)
        self.msg_conns = []             # the accept index that carried each message
        self.bad_pad = []               # (type, len, pad bytes) that were not zero
        self.frames = 0
        self.conns = 0
        self.stop_flag = threading.Event()
        self.listening = threading.Event()
        self.srv = None

    def start_server(self):
        self.start()
        self.listening.wait(2)

    def stop(self):
        self.stop_flag.set()
        try:
            if self.srv:
                self.srv.close()
        except OSError:
            pass
        self.join(timeout=2)

    def run(self):
        self.srv = socket.socket(socket.AF_UNIX)
        if os.path.exists(self.path):
            os.unlink(self.path)
        self.srv.bind(self.path)
        self.srv.listen(2)
        self.srv.settimeout(0.2)
        self.listening.set()
        while not self.stop_flag.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.conns += 1
            try:
                if self.garbage:
                    conn.sendall(self.garbage)
                if self.ready:
                    conn.sendall(b'LI\x05')
                if self.caps and (self.caps_conns is None
                                  or self.conns in self.caps_conns):
                    conn.sendall(b'LI\x0b\x01' + bytes([self.caps]) + b'\x00\x00\x00')
                if self.audio_cfg_every:
                    conn.sendall(b'LI\x09\x01\x02\x40\x1f\x01\x14\x00\x00\x00')
                if self.touch:
                    if self.touch_after:
                        time.sleep(self.touch_after)
                    conn.sendall(b'LI\x01' + struct.pack('<HHB', *self.touch))
                if self.touch_burst:
                    conn.sendall(self.touch_burst)
                if self.knob:
                    conn.sendall(b'LI\x02' + bytes([self.knob & 0xff]))
                for bit, down in self.buttons:
                    conn.sendall(b'LI\x03' + bytes([bit, down]))
                self.serve(conn)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def serve(self, conn):
        buf = b''
        last_ready = time.monotonic()
        conn.settimeout(0.2)
        while not self.stop_flag.is_set():
            if self.ready_every and time.monotonic() - last_ready >= self.ready_every:
                try:
                    conn.sendall(b'LI\x05')
                except OSError:
                    return
                last_ready = time.monotonic()
            try:
                data = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            buf += data
            buf, gone = self.parse(buf, conn)
            if gone:
                return

    def parse(self, buf, conn):
        """returns the unparsed tail and whether the connection should close"""
        while True:
            i = buf.find(b'LR')
            if i < 0:
                return (buf[-1:] if buf.endswith(b'L') else b''), False
            if len(buf) - i < 16:
                return buf[i:], False
            mtype, flags, ln, seq, ts = struct.unpack_from('<BBIII', buf, i + 2)
            if mtype not in (1, 2, 3, 4, 5, 6) or flags != 0 or ln > (1 << 20):
                buf = buf[i + 2:]
                continue
            # every LR message is a whole number of max packets: MODE/AUDIO_CFG are
            # header+payload+pad (512 total, payload at 16), FRAME/BANDS/DELTA/AUDIO
            # have the header padded to 512 before the payload
            if mtype in (1, 3):
                if len(buf) - i < 512:
                    return buf[i:], False
                payload = bytes(buf[i + 16:i + 16 + ln])
                total = 512
            else:
                total = 512 + ((ln + 511) // 512) * 512
                if len(buf) - i < total:
                    return buf[i:], False
                payload = bytes(buf[i + 512:i + 512 + ln])
                pad = bytes(buf[i + 512 + ln:i + total])
                if pad and any(pad):
                    self.bad_pad.append((mtype, ln, pad[:16].hex()))
            self.messages.append((mtype, seq, ln, ts, payload))
            self.msg_conns.append(self.conns)
            if mtype in (2, 5, 6):
                self.frames += 1
                if self.audio_cfg_every and self.frames % self.audio_cfg_every == 0:
                    try:
                        conn.sendall(b'LI\x09\x01\x02\x40\x1f\x01\x14\x00\x00\x00')
                    except OSError:
                        return b'', True
                if self.ack:
                    try:
                        status = b'\x02' if self.stale_after and \
                            self.frames == self.stale_after else b'\x01'
                        conn.sendall(b'LI\x08' + struct.pack('<I', seq) + status)
                        if self.bogus_ack_after and self.frames == self.bogus_ack_after:
                            # the empty SENT slot sentinel as an ack sequence: it must not
                            # be matched against a used slot and logged as a drawn frame
                            conn.sendall(b'LI\x08' + struct.pack('<I', 0xffffffff) + b'\x01')
                    except OSError:
                        return b'', True
                if self.reset_after and self.frames == self.reset_after:
                    try:
                        conn.sendall(b'LI\x0c')
                    except OSError:
                        return b'', True
                if self.junk_after and self.frames == self.junk_after:
                    try:
                        conn.sendall(bytes(random.getrandbits(8) for _ in range(4096))
                                     + b'LI\x01\x00')
                    except OSError:
                        return b'', True
                if self.close_every and self.frames % self.close_every == 0:
                    return b'', True
            buf = buf[i + total:]

    def mode_payload(self):
        for m in self.messages:
            if m[0] == 1:
                return m[4]
        return None

    def frame_payloads(self):
        return {m[1]: m[4] for m in self.messages if m[0] == 2}


def run_c(args, env=None, timeout=10, signal_after=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.Popen([RAWLINK, 'stream'] + args, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=e)
    if signal_after is not None:
        time.sleep(signal_after)
        p.send_signal(signal.SIGTERM)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return p.returncode, out, err, True
    return p.returncode, out, err, False


def test_descriptors():
    print('descriptors')
    r = subprocess.run([RAWLINK, 'gadget', '--dump-descriptors'],
                       capture_output=True, text=True, check=True)
    got = dict(line.split(' ', 1) for line in r.stdout.splitlines())
    check('descriptors match the frozen device bytes',
          got['descriptors'] == DESCRIPTORS.hex(), got.get('descriptors'))
    check('strings match the frozen device bytes',
          got['strings'] == STRINGS.hex(), got.get('strings'))


def make_source():
    path = os.path.join(TMP, 'source.y4m')
    if not os.path.exists(path):
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                        '-f', 'lavfi', '-i', 'testsrc2=s=64x48:r=10', '-frames:v', '12',
                        '-pix_fmt', 'yuv420p', path], check=True)
    return path


def reference_frames(src, width, height):
    """ffmpeg's own rgb565le output for the deterministic source: the exact bytes the
    sender must put in FRAME payloads."""
    r = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', src,
                        '-pix_fmt', 'rgb565le', '-f', 'rawvideo', '-'],
                       capture_output=True, check=True)
    flen = width * height * 2
    return [r.stdout[i:i + flen] for i in range(0, len(r.stdout), flen)]


def test_protocol():
    print('protocol bytes vs ffmpeg (64x48, deterministic file, window 0)')
    src = make_source()
    sock = os.path.join(TMP, 'c.sock')
    args = ['--usb', '--file', src, '--fps', '10', '--width', '64', '--height', '48',
            '--window', '0', '--seconds', '2']

    unit = FakeUnit(sock)
    unit.start_server()
    rc, out, err, timedout = run_c([sock] + args, timeout=15)
    unit.stop()
    check('rawlink stream exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')

    mode = unit.mode_payload()
    check('MODE format is chunked rgb565', mode == struct.pack('<4I', 64, 48, 128, 0x101),
          str(mode))

    mode_msg = next((m for m in unit.messages if m[0] == 1), None)
    check('MODE header (magic/type/flags/len) right', mode_msg and mode_msg[:3] == (1, 0, 16),
          str(mode_msg))

    frames = unit.frame_payloads()
    got = [frames[s] for s in sorted(frames)]
    check('enough frames to compare', len(got) >= 10, f'got={len(got)}')
    check('frame seqs strictly increasing', all(b > a for a, b in zip(sorted(frames),
                                                                      sorted(frames)[1:])))
    check('all frame lengths right', all(len(v) == 64 * 48 * 2 for v in got))
    # the source loops (-stream_loop -1) and the sender drops source frames while one is
    # still going out, so walk forward through the reference, wrapping at the loop
    expected = reference_frames(src, 64, 48)
    e, matched = 0, 0
    for payload in got:
        for _ in range(len(expected)):
            hit = expected[e] == payload
            e = (e + 1) % len(expected)
            if hit:
                matched += 1
                break
    check('every frame payload is ffmpeg rgb565le byte-for-byte', matched == len(got),
          f'{matched}/{len(got)} matched')


def test_caps_bands():
    print('changed-row caps (static test card)')
    sock = os.path.join(TMP, 'bands.sock')
    unit = FakeUnit(sock, caps=1)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '30', '--window', '2', '--seconds', '2'],
                                   timeout=10)
    unit.stop()
    types = [m[0] for m in unit.messages]
    check('caps bands run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('first picture is raw, then band maps', 2 in types and 5 in types, str(types[:8]))
    bands = [m for m in unit.messages if m[0] == 5]
    check('a static card sends an empty band map',
          bands and bands[-1][2] == 512 and bands[-1][4][:2] == b'\x00\x00',
          str((bands[-1][2], bands[-1][4][:4])) if bands else 'no bands')


def apply_partial(frame, mtype, payload, width, height):
    """rebuild the picture a BANDS/DELTA message describes, the same way the unit does."""
    stride = width * 2
    if mtype == 2:
        return payload
    out = bytearray(frame)
    if mtype == 5:
        count = struct.unpack_from('<H', payload, 0)[0]
        off = 512
        for i in range(count):
            y, rows = struct.unpack_from('<HH', payload, 4 + i * 4)
            n = rows * stride
            out[y * stride:y * stride + n] = payload[off:off + n]
            off += n
        return bytes(out)
    if mtype == 6:
        count, = struct.unpack_from('<H', payload, 0)
        off = 4
        for _ in range(count):
            y, x, n = struct.unpack_from('<HHH', payload, off)
            off += 8
            assert x % 2 == 0 and n % 2 == 0
            out[y * stride + x * 2:y * stride + (x + n) * 2] = payload[off:off + n * 2]
            off += n * 2
        return bytes(out)
    raise AssertionError(f'not a picture type {mtype}')


def test_caps_delta():
    print('changed-pixel caps (deterministic moving source)')
    src = make_source()
    sock = os.path.join(TMP, 'delta.sock')
    unit = FakeUnit(sock, caps=3)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--usb', '--file', src, '--fps', '60',
                                    '--width', '64', '--height', '48', '--window', '0',
                                    '--seconds', '2', '--no-bands'], timeout=15)
    unit.stop()
    pictures = [m for m in unit.messages if m[0] in (2, 5, 6)]
    types = [m[0] for m in pictures]
    check('caps delta run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('first picture is raw, then delta updates',
          2 in types and 6 in types and 5 not in types, str(types[:8]))
    check('delta payloads fit the protocol bound',
          all(m[2] <= 262144 and m[2] >= 4 for m in pictures if m[0] == 6))
    frame = None
    rebuilt = []
    for mtype, seq, ln, ts, payload in pictures:
        frame = apply_partial(frame, mtype, payload, 64, 48)
        rebuilt.append(frame)
    expected = reference_frames(src, 64, 48)
    e, matched = 0, 0
    for payload in rebuilt:
        for _ in range(len(expected)):
            hit = expected[e] == payload
            e = (e + 1) % len(expected)
            if hit:
                matched += 1
                break
    check('every delta rebuilds the reference picture byte-for-byte',
          matched == len(rebuilt), f'{matched}/{len(rebuilt)} matched')


def test_caps_delta_static():
    print('changed-pixel caps on a static card')
    sock = os.path.join(TMP, 'dstatic.sock')
    unit = FakeUnit(sock, caps=3)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '60', '--window', '2', '--seconds', '2',
                                    '--no-bands'], timeout=10)
    unit.stop()
    deltas = [m for m in unit.messages if m[0] == 6]
    check('a static card sends empty delta updates',
          rc == 0 and not timedout and deltas and
          all(m[2] >= 4 and m[2] % 512 == 0 and m[4][:2] == b'\x00\x00' and
              not any(m[4]) for m in deltas),
          f'rc={rc} deltas={[(m[2], m[4][:2]) for m in deltas[:3]]} err={err[-200:]!r}')


def test_panel_rate_prefers_rows():
    print('panel-rate caps never use the scatter delta')
    src = make_source()
    sock = os.path.join(TMP, 'panel.sock')
    unit = FakeUnit(sock, caps=3)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--usb', '--file', src, '--fps', '24',
                                    '--width', '64', '--height', '48', '--window', '2',
                                    '--seconds', '2'], timeout=10)
    unit.stop()
    pictures = [m for m in unit.messages if m[0] in (2, 5, 6)]
    types = [m[0] for m in pictures]
    check('panel-rate run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('a 24 fps stream never sends delta', 6 not in types, str(types[:8]))
    check('a 24 fps stream starts raw and uses changed rows',
          2 in types and 5 in types, str(types[:8]))
    frame = None
    rebuilt = []
    for mtype, seq, ln, ts, payload in pictures:
        frame = apply_partial(frame, mtype, payload, 64, 48)
        rebuilt.append(frame)
    expected = reference_frames(src, 64, 48)
    e, matched = 0, 0
    for payload in rebuilt:
        for _ in range(len(expected)):
            hit = expected[e] == payload
            e = (e + 1) % len(expected)
            if hit:
                matched += 1
                break
    check('every panel-rate picture rebuilds the source byte-for-byte',
          matched == len(rebuilt), f'{matched}/{len(rebuilt)} matched')


def test_panel_rate_full_refresh():
    print('panel-rate periodic full picture')
    sock = os.path.join(TMP, 'pfull.sock')
    unit = FakeUnit(sock, caps=1)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '24', '--window', '2', '--seconds', '2.6'],
                                   timeout=10)
    unit.stop()
    raws = [m for m in unit.messages if m[0] == 2]
    check('panel-rate run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('a panel-rate stream refreshes the whole picture at least twice',
          len(raws) >= 2, f'{len(raws)} full pictures')


def test_unit_reset():
    print('unit reset discards the previous picture base')
    src = make_source()
    sock = os.path.join(TMP, 'reset.sock')
    unit = FakeUnit(sock, caps=3, reset_after=4)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--usb', '--file', src, '--fps', '60',
                                    '--width', '64', '--height', '48', '--window', '2',
                                    '--seconds', '1', '--no-bands'], timeout=10)
    unit.stop()
    pictures = [m for m in unit.messages if m[0] in (2, 5, 6)]
    types = [m[0] for m in pictures]
    raws = [m for m in pictures if m[0] == 2]
    check('reset run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('LI_RESET forces a new full picture', len(raws) >= 2, str(types[:10]))


def test_stale_ack():
    print('a stale partial update is repaired with a full picture')
    src = make_source()
    sock = os.path.join(TMP, 'stale.sock')
    unit = FakeUnit(sock, caps=3, stale_after=4)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--usb', '--file', src, '--fps', '60',
                                    '--width', '64', '--height', '48', '--window', '2',
                                    '--seconds', '1', '--no-bands'], timeout=10)
    unit.stop()
    pictures = [m for m in unit.messages if m[0] in (2, 5, 6)]
    types = [m[0] for m in pictures]
    raws = [m for m in pictures if m[0] == 2]
    check('stale-ack run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('a stale ack forces a new full picture', len(raws) >= 2, str(types[:10]))


def test_stale_full_ack():
    print('a stale whole picture is repaired with another whole picture')
    sock = os.path.join(TMP, 'stale-full.sock')
    # the first picture is a FRAME; acked stale it was never displayed, so the next
    # partial update cannot be built against it. without the reset the sender kept
    # diffing against a picture the panel never had.
    unit = FakeUnit(sock, caps=3, stale_after=1)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '60', '--window', '2', '--seconds', '1',
                                    '--no-bands'], timeout=10)
    unit.stop()
    pictures = [m for m in unit.messages if m[0] in (2, 5, 6)]
    check('stale-full run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    # the sender may already have the next (partial) picture in flight when the stale
    # ack arrives; what matters is that the ack clears the base and a full picture comes
    # without waiting for the once-a-second refresh.
    check('a stale full picture is followed by another full picture',
          len(pictures) >= 2 and pictures[0][0] == 2
          and any(m[0] == 2 for m in pictures[1:4]),
          str([m[0] for m in pictures[:6]]))


def test_bogus_ack_seq():
    print('the empty ack-slot sentinel is not a frame sequence')
    sock = os.path.join(TMP, 'bogus.sock')
    events = os.path.join(TMP, 'bogus.log')
    if os.path.exists(events):
        os.unlink(events)
    unit = FakeUnit(sock, bogus_ack_after=3)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '20', '--window', '2', '--seconds', '1',
                                    '--events', events], timeout=10)
    unit.stop()
    text = open(events).read() if os.path.exists(events) else ''
    check('bogus-ack run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('an ack for 0xffffffff is not logged as a drawn frame',
          'drawn 4294967295' not in text, text[-300:])


def test_frame_padding_geometry():
    print('whole-packet frame padding for a non-512-byte frame')
    # 100x50 rgb565 is 10000 bytes: the message needs 240 bytes of zero pad to stay
    # maxpacket aligned. the payload always started at 512, but the pad was read past
    # the end of the capture buffer and carried heap bytes to the unit (asan found the
    # overread); a receiver scanning a pad with 'LR' in it would resync inside a picture.
    sock = os.path.join(TMP, 'pad.sock')
    unit = FakeUnit(sock)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '100', '--height', '50',
                                    '--fps', '15', '--window', '2', '--seconds', '1'],
                                   timeout=10)
    unit.stop()
    frames = [m for m in unit.messages if m[0] == 2]
    check('non-512-byte frame run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('frame padding is zero, not heap bytes', frames and not unit.bad_pad,
          f'bad={unit.bad_pad[:3]} frames={len(frames)}')


def test_caps_reset_on_reconnect():
    print('a reconnect does not reuse the previous unit caps')
    sock = os.path.join(TMP, 'caps-re.sock')
    # first connection advertises bands/delta, the second is an older unit that does
    # not. sending it LR_BANDS leaves the sender waiting for an ack it cannot make.
    unit = FakeUnit(sock, caps=3, caps_conns={1}, close_every=4)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '60', '--window', '2', '--seconds', '2.5'],
                                   timeout=12)
    unit.stop()
    second = [m[0] for m, c in zip(unit.messages, unit.msg_conns) if c == 2]
    check('caps-reconnect run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('the second connection is sent whole pictures only',
          unit.conns >= 2 and second and 5 not in second and 6 not in second,
          f'conns={unit.conns} types={second[:10]}')


def test_ack_watchdog():
    print('a lost picture ack is recovered while ready heartbeats continue')
    sock = os.path.join(TMP, 'ackdog.sock')
    # the unit is alive (ready every 0.5 s) but never acks a picture. the old watchdog
    # looked at the last LI message, which the heartbeats kept fresh, so the window
    # stayed full forever; the reset must key on credit progress instead.
    unit = FakeUnit(sock, ack=False, ready_every=0.5)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '7', '--window', '2'],
                                   timeout=15)
    unit.stop()
    check('ack-watchdog run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('the watchdog resets on stalled acks despite LI heartbeats',
          b'no acks for 5 s' in err, err[-300:])
    check('the sender keeps sending after the reset', unit.frames >= 3,
          f'{unit.frames} pictures')


def test_audio_cfg_heartbeat():
    print('audio config is repeated with the unit heartbeat')
    sock = os.path.join(TMP, 'acfg.sock')
    unit = FakeUnit(sock, audio_cfg_every=5)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '64', '--height', '48',
                                    '--fps', '30', '--seconds', '2', '--audio-test'],
                                   timeout=10)
    unit.stop()
    cfgs = [m for m in unit.messages if m[0] == 3]
    pcm = [m for m in unit.messages if m[0] == 4]
    check('audio-heartbeat run exited cleanly', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout} err={err[-200:]!r}')
    check('LR_AUDIO_CFG is repeated, not just sent once', len(cfgs) >= 3,
          f'{len(cfgs)} configs')
    check('downstream PCM follows the repeated config', len(pcm) > 0, f'{len(pcm)} chunks')


def test_no_chunked():
    print('--no-chunked mode word')
    sock = os.path.join(TMP, 'nc.sock')
    unit = FakeUnit(sock)
    unit.start_server()
    run_c([sock, '--test', '--width', '32', '--height', '24', '--fps', '10',
           '--seconds', '1', '--no-chunked'], timeout=10)
    unit.stop()
    check('format word is plain rgb565 without bit 8',
          unit.mode_payload() == struct.pack('<4I', 32, 24, 64, 1),
          str(unit.mode_payload()))


def test_hostile_li():
    print('hostile LI data')
    sock = os.path.join(TMP, 'bad.sock')
    junk = (b'\x00' * 5000 + b'LI' + b'\x01\x02' + b'LI\xff\xff\xff\xff'
            + b'L' + bytes(random.getrandbits(8) for _ in range(1000)))
    unit = FakeUnit(sock, garbage=junk, junk_after=3)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '2', '--stats'],
                                   timeout=10)
    unit.stop()
    check('survives garbage and truncated LI', rc == 0 and not timedout and unit.frames > 8,
          f'rc={rc} frames={unit.frames} err={err[-200:]!r}')


def test_reconnect():
    print('unit disconnect and reconnect')
    sock = os.path.join(TMP, 're.sock')
    unit = FakeUnit(sock, close_every=4)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '3'], timeout=12)
    unit.stop()
    check('keeps streaming across disconnects',
          rc == 0 and not timedout and unit.conns >= 2 and unit.frames > 8,
          f'rc={rc} conns={unit.conns} frames={unit.frames}')
    check('logged the reconnect', b'went away, reconnecting' in err and b' up' in err,
          err[-300:])


def test_late_socket():
    print('socket appears late')
    sock = os.path.join(TMP, 'late.sock')
    for stale in (sock,):
        if os.path.exists(stale):
            os.unlink(stale)
    p = subprocess.Popen([RAWLINK, 'stream', sock, '--test', '--width', '32',
                          '--height', '24', '--fps', '15', '--seconds', '3'],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.8)
    alive = p.poll() is None
    unit = FakeUnit(sock)
    unit.start_server()
    out, err = p.communicate(timeout=10)
    unit.stop()
    check('waits for a socket that is not there yet',
          alive and p.returncode == 0 and unit.frames > 4 and b'waiting for' in err,
          f'alive={alive} rc={p.returncode} frames={unit.frames} err={err[-200:]!r}')


def test_ffmpeg_death():
    print('ffmpeg pipe closes')
    bindir = os.path.join(TMP, 'bin')
    os.makedirs(bindir, exist_ok=True)
    fake = os.path.join(bindir, 'ffmpeg')
    with open(fake, 'w') as f:
        f.write('#!/bin/sh\n'
                'for i in 1 2 3 4 5; do\n'
                '  dd if=/dev/zero bs=$((32*24*2)) count=1 2>/dev/null\n'
                '  sleep 0.05\n'
                'done\n'
                'exit 0\n')
    os.chmod(fake, 0o755)
    sock = os.path.join(TMP, 'ff.sock')
    unit = FakeUnit(sock)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--seconds', '2'],
                                   env={'PATH': bindir + os.pathsep + os.environ['PATH']},
                                   timeout=10)
    unit.stop()
    check('restarts ffmpeg and keeps streaming',
          rc == 0 and not timedout and b'restarting ffmpeg' in err and unit.frames > 8,
          f'rc={rc} frames={unit.frames} err={err[-300:]!r}')


def test_signals():
    print('signals')
    sock = os.path.join(TMP, 'term.sock')
    unit = FakeUnit(sock)
    unit.start_server()
    p = subprocess.Popen([RAWLINK, 'stream', sock, '--test', '--width', '32',
                          '--height', '24', '--fps', '15', '--seconds', '30'],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.8)
    p.send_signal(signal.SIGHUP)
    time.sleep(0.4)
    alive = p.poll() is None
    p.send_signal(signal.SIGTERM)
    try:
        out, err = p.communicate(timeout=5)
        timedout = False
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        timedout = True
    unit.stop()
    check('SIGHUP is ignored, SIGTERM exits cleanly',
          alive and p.returncode == 0 and not timedout and b'rawstream:' in out,
          f'alive={alive} rc={p.returncode} timedout={timedout} out={out[-200:]!r}')


def test_events():
    print('events log')
    sock = os.path.join(TMP, 'ev.sock')
    events = os.path.join(TMP, 'events.log')
    if os.path.exists(events):
        os.unlink(events)
    unit = FakeUnit(sock, touch=(123, 45, 1), knob=1)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '1.5', '--events', events,
                                    '--no-inject'], timeout=10)
    unit.stop()
    text = open(events).read() if os.path.exists(events) else ''
    check('touch and drawn events are written',
          rc == 0 and 'touch 123 45 1' in text and 'drawn ' in text,
          f'rc={rc} events={text!r}')


def test_button_keys():
    print('panel buttons tap their livi keys')
    # the icc/swc bits with a livi binding, plus one that has none: the mapped bits log the
    # evdev key code they tap on the press edge, the release and the unmapped bit must not
    keys = {25: '14', 28: '35', 29: '48', 30: '49', 46: '47', 48: '49'}
    seq = []
    for bit in list(keys) + [27]:
        seq += [(bit, 1), (bit, 0)]
    sock = os.path.join(TMP, 'btn.sock')
    events = os.path.join(TMP, 'btn.log')
    if os.path.exists(events):
        os.unlink(events)
    unit = FakeUnit(sock, buttons=seq)
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '1.5', '--events', events,
                                    '--no-inject'], timeout=10)
    unit.stop()
    text = open(events).read() if os.path.exists(events) else ''
    ok = rc == 0 and not timedout
    for bit, key in keys.items():
        ok = ok and f'button {bit} 1 key {key}' in text
        ok = ok and f'button {bit} 0 key' not in text
    ok = ok and 'button 27 1\n' in text and 'button 27 1 key' not in text
    check('buttons 25/28/29/30/46/48 tap on the press edge only', ok,
          f'rc={rc} timedout={timedout} events={text!r}')


def test_injection_retry():
    print('input injection retries what appears after startup')
    # the appliance boot race: rawlink binds the gadget before weston exists, so the
    # weston-touch socket can be missing at init. injection must stay enabled and find the
    # socket when it appears, not stay dead for the process.
    sock = os.path.join(TMP, 'inj.sock')
    tsock = os.path.join(TMP, 'inj-touch.sock')
    if os.path.exists(tsock):
        os.unlink(tsock)
    open(tsock, 'w').close()            # stale file: access() sees it, connect cannot
    unit = FakeUnit(sock, touch=(123, 45, 1), touch_after=0.8)
    unit.start_server()
    p = subprocess.Popen([RAWLINK, 'stream', sock, '--test', '--width', '32',
                          '--height', '24', '--fps', '15', '--seconds', '2.5'],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=dict(os.environ, LIVI_TOUCH_SOCK=tsock))
    time.sleep(0.3)
    os.unlink(tsock)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(tsock)
    srv.listen(1)
    srv.settimeout(5)
    cmds = b''
    try:
        conn, _ = srv.accept()
        conn.settimeout(2)
        while b'u' not in cmds:
            chunk = conn.recv(256)
            if not chunk:
                break
            cmds += chunk
        conn.close()
    except (socket.timeout, OSError):
        pass
    srv.close()
    try:
        out, err = p.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
    unit.stop()
    check('touch lands on the weston-touch socket that appeared after startup',
          b'd 123 45\n' in cmds, f'cmds={cmds!r} err={err[-200:]!r}')


def test_touch_replay():
    print('queued touch burst coalesced')
    # the touch driver hands a fresh reader the samples from before it opened as one run,
    # delivered with the next touch; only the newest of the run is a real position
    burst = b''.join(b'LI\x01' + struct.pack('<HHB', x, 45, 1) for x in range(0, 120, 10))
    args = ['--test', '--width', '32', '--height', '24', '--fps', '15', '--seconds', '1.5',
            '--no-inject']
    sock = os.path.join(TMP, 'replay.sock')
    events = os.path.join(TMP, 'replay.log')
    if os.path.exists(events):
        os.unlink(events)
    unit = FakeUnit(sock, touch_burst=burst)
    unit.start_server()
    rc, out, err, timedout = run_c([sock] + args + ['--events', events], timeout=10)
    unit.stop()
    text = open(events).read() if os.path.exists(events) else ''
    touches = [line.split() for line in text.splitlines()
               if line.split()[1:2] == ['touch']]
    check('only the newest sample of a touch run is injected',
          rc == 0 and not timedout and len(touches) == 1
          and touches[0][2:5] == ['110', '45', '1'],
          f'rc={rc} timedout={timedout} touches={touches[:3]}')


def test_wayland_capture():
    print('wayland capture (headless weston)')
    weston = shutil.which('weston')
    if not weston:
        print('  SKIP weston is not installed')
        return
    rt = tempfile.mkdtemp(prefix='livi-wl-')
    wsock = 'wayland-test'
    wlog = os.path.join(TMP, 'weston-cap.log')
    w = subprocess.Popen([weston, '--backend=headless', '--renderer=pixman',
                          '--width', '64', '--height', '48', '--refresh-rate', '0',
                          '--fake-seat', '--debug', '--shell=kiosk',
                          '--socket', wsock, '-i', '0'],
                         stdout=open(wlog, 'w'), stderr=subprocess.STDOUT,
                         env=dict(os.environ, XDG_RUNTIME_DIR=rt), start_new_session=True)
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not os.path.exists(os.path.join(rt, wsock)):
            if w.poll() is not None:
                break
            time.sleep(0.1)
        if w.poll() is not None or not os.path.exists(os.path.join(rt, wsock)):
            print('  SKIP weston headless cannot start on this host')
            return
        sock = os.path.join(TMP, 'wl.sock')
        unit = FakeUnit(sock)
        unit.start_server()
        rc, out, err, timedout = run_c([sock, '--wayland', wsock, '--width', '64',
                                        '--height', '48', '--fps', '20', '--seconds', '2',
                                        '--no-inject'],
                                       env={'XDG_RUNTIME_DIR': rt}, timeout=12)
        unit.stop()
        check('captures frames over weston_capture_v1',
              rc == 0 and not timedout and unit.frames >= 10,
              f'rc={rc} timedout={timedout} frames={unit.frames} err={err[-300:]!r}')
        check('frames are the requested size',
              all(len(v) == 64 * 48 * 2 for v in unit.frame_payloads().values()),
              'a frame has the wrong length')
    finally:
        w.terminate()
        try:
            w.wait(timeout=5)
        except subprocess.TimeoutExpired:
            w.kill()
            w.wait()
        shutil.rmtree(rt, ignore_errors=True)


def test_junk_flood():
    print('junk flood')
    sock = os.path.join(TMP, 'flood.sock')
    unit = FakeUnit(sock, ack=False, garbage=os.urandom(1 << 20))
    unit.start_server()
    rc, out, err, timedout = run_c([sock, '--test', '--width', '32', '--height', '24',
                                    '--fps', '15', '--seconds', '2'],
                                   timeout=10)
    unit.stop()
    check('1 MB of junk does not kill it', rc == 0 and not timedout,
          f'rc={rc} timedout={timedout}')


def test_gadget_bridge():
    print('gadget bridge against fifos (no usb device controller)')
    r = subprocess.run(['make', '-s', '-C', HERE, 'test-gadget'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        check('test_gadget builds', False, r.stderr[-300:])
        return
    r = subprocess.run([os.path.join(HERE, 'out', 'test_gadget')],
                       capture_output=True, text=True, timeout=60)
    check('maxpacket framing, ep2 forwarding, enable cycle, client loss',
          r.returncode == 0, (r.stdout + r.stderr)[-300:])


def main():
    if not os.path.exists(RAWLINK):
        print(f'rawlink not built: run make -C {HERE} rawlink')
        return 2
    test_descriptors()
    test_gadget_bridge()
    test_protocol()
    test_caps_bands()
    test_caps_delta()
    test_caps_delta_static()
    test_panel_rate_prefers_rows()
    test_panel_rate_full_refresh()
    test_unit_reset()
    test_stale_ack()
    test_stale_full_ack()
    test_bogus_ack_seq()
    test_frame_padding_geometry()
    test_caps_reset_on_reconnect()
    test_ack_watchdog()
    test_audio_cfg_heartbeat()
    test_no_chunked()
    test_hostile_li()
    test_reconnect()
    test_late_socket()
    test_ffmpeg_death()
    test_signals()
    test_events()
    test_button_keys()
    test_injection_retry()
    test_touch_replay()
    test_wayland_capture()
    test_junk_flood()
    print(f'\n{len(PASS)} passed, {len(FAIL)} failed')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
