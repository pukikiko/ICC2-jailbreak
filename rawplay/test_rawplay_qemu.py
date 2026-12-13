#!/usr/bin/env python3
# unit-side protocol test in the ICC2 emulator: rawplay runs in the guest against the
# usb-livi chardev and this script is the host, so the exact LR messages the real sender
# would put on the wire can be scripted and the LI acks checked:
#
#     make out/rawplay
#     python3 rawplay/test_rawplay_qemu.py [--stage]
#
# it checks:
#   * the fresh-unit handshake (LI_RESET, LI_READY, LI_AUDIO_CFG, LI_CAPS bands|delta);
#   * a bands update that arrives before any whole picture is not painted: it is acked
#     stale with bit 2 ("a full picture is needed"), which is what stops a reader that
#     starts mid-stream from showing the first second distorted;
#   * whole frames, changed-row runs and changed-pixel runs land on the emulated panel at
#     the right rows (a qmp screendump inspects the pixels), and an empty band map is a
#     normal frame/ack;
#   * a climate window (HMI back) invalidates the unit's picture: updates during the
#     window are stale and the first frame after the layer returns asks for a full picture
#     with ack bit 2, then the next partial is displayed normally.
import argparse, os, socket, struct, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
RAWPLAY = os.path.join(REPO, 'out', 'rawplay')
ICC2 = os.environ.get('ICC2_DIR', os.path.join(REPO, '..', 'ICC2'))
sys.path.insert(0, os.path.join(ICC2, 'qemu'))

import hmi, qmp, upload, v850                                     # noqa: E402
from guest import (GDB_SOCKET, QMP_SOCKET, SER5_SOCKET, UART3_SOCKET,   # noqa: E402
                   USB_SOCKET, resume)

W, H = 800, 480
STRIDE = W * 2
FRAME = STRIDE * H
GREEN = 0x07E0
BLUE = 0x001F
RED = 0xF800
CONSOLE = '/tmp/icc-rawplay-console.log'
HOST_LOG = '/tmp/icc-rawplay-host.log'
SHOTS = ['/tmp/icc-rawplay-shot1.ppm', '/tmp/icc-rawplay-shot2.ppm',
         '/tmp/icc-rawplay-shot3.ppm']

PASS, FAIL = [], []


def check(name, ok, detail=''):
    if ok:
        PASS.append(name)
        print(f'  PASS {name}')
    else:
        FAIL.append(name)
        print(f'  FAIL {name}: {detail}')


def lr_msg(typ, seq, payload, flat=False):
    """one maxpacket-aligned LR message. MODE/AUDIO_CFG keep the payload in the first
    packet; FRAME/BANDS/DELTA/AUDIO pad the 16-byte header to one packet first."""
    h = struct.pack('<2sBBIII', b'LR', typ, 0, len(payload), seq,
                    int(time.monotonic() * 1000) & 0xffffffff)
    if flat:
        return h + payload + bytes(512 - 16 - len(payload))
    return h + bytes(512 - 16) + payload + bytes((512 - len(payload) % 512) % 512)


def mode_msg():
    return lr_msg(1, 0, struct.pack('<4I', W, H, STRIDE, 0x101), flat=True)


def frame_msg(seq, color):
    return lr_msg(2, seq, struct.pack('<H', color) * (W * H))


def bands_msg(seq, runs):
    """runs: [(y, rows, color)]; the map packet then the raw rows."""
    m = bytearray(512)
    m[0] = len(runs)
    data = bytearray()
    for i, (y, rows, color) in enumerate(runs):
        struct.pack_into('<HH', m, 4 + i * 4, y, rows)
        data += struct.pack('<H', color) * (W * rows)
    return lr_msg(5, seq, bytes(m) + bytes(data))


def delta_msg(seq, segs):
    """segs: [(y, x, pixels, color)]; each x and pixel count is even."""
    p = bytearray(struct.pack('<HH', len(segs), 0))
    for y, x, n, color in segs:
        p += struct.pack('<HHHH', y, x, n, 0)
        p += struct.pack('<H', color) * n
    return lr_msg(6, seq, bytes(p))


class Host(threading.Thread):
    """the scripted sender and LI reader on the qemu chardev socket."""

    NEED = {1: 8, 2: 4, 3: 5, 5: 3, 8: 8, 9: 12, 11: 8, 12: 3}

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self.sock = None
        self.stop = threading.Event()
        self.acks = {}
        self.types = []
        self.log = []

    def connect(self, timeout=20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX)
                s.connect(self.path)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
                s.settimeout(0.2)
                self.sock = s
                self.start()
                return True
            except OSError:
                try:
                    s.close()
                except OSError:
                    pass
                time.sleep(0.2)
        return False

    def run(self):
        buf = b''
        while not self.stop.is_set():
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            buf += data
            while True:
                i = buf.find(b'LI')
                if i < 0:
                    buf = b'L' if buf.endswith(b'L') else b''
                    break
                buf = buf[i:]
                if len(buf) < 3:
                    break
                t = buf[2]
                need = self.NEED.get(t)
                if t == 10:
                    if len(buf) < 13:
                        break
                    need = 13 + (buf[3] | buf[4] << 8)
                if need is None:
                    buf = buf[2:]
                    continue
                if len(buf) < need:
                    break
                m = bytes(buf[:need])
                buf = buf[need:]
                self.types.append(t)
                if t == 8:
                    seq = struct.unpack_from('<I', m, 3)[0]
                    self.acks[seq] = m[7]
                elif t in (5, 9, 11, 12):
                    self.log.append((t, m))

    def send(self, msg, name=''):
        self.sock.sendall(msg)

    def wait_type(self, typ, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if typ in self.types:
                return True
            time.sleep(0.01)
        return False

    def wait_ack(self, seq, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if seq in self.acks:
                return self.acks[seq]
            time.sleep(0.01)
        return None


def shot(q, path):
    q.cmd('screendump', filename=path)
    from PIL import Image
    return Image.open(path).convert('RGB')


def color_count(im, rgb, tol=40):
    w, h = im.size
    n = 0
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            r, g, b = im.getpixel((x, y))
            if abs(r - rgb[0]) <= tol and abs(g - rgb[1]) <= tol and abs(b - rgb[2]) <= tol:
                n += 1
    return n


def color_bbox(im, rgb, tol=40):
    w, h = im.size
    xs, ys = [], []
    for y in range(h):
        for x in range(w):
            r, g, b = im.getpixel((x, y))
            if abs(r - rgb[0]) <= tol and abs(g - rgb[1]) <= tol and abs(b - rgb[2]) <= tol:
                xs.append(x)
                ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--stage', action='store_true',
                    help='run the staged transport instead of --direct')
    ap.add_argument('--no-audio', action='store_true',
                    help='also check that --no-audio suppresses the LI_AUDIO_CFG offer')
    args = ap.parse_args()
    if not os.path.exists(RAWPLAY):
        raise SystemExit(f'missing {RAWPLAY}; run make out/rawplay')
    for p in (CONSOLE, HOST_LOG, USB_SOCKET, QMP_SOCKET, UART3_SOCKET, SER5_SOCKET,
              GDB_SOCKET, *SHOTS):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass

    extra = ['-display', 'none', '-qmp', f'unix:{QMP_SOCKET},server=on,wait=off',
             '-drive', f'if=none,id=stick,format=raw,read-only=on,file={REPO}/usb.img',
             '-chardev', f'socket,id=liviusb,path={USB_SOCKET},server=on,wait=off']
    g = None
    host = None
    try:
        print('resuming the started snapshot')
        g = resume('started', extra, log=open(CONSOLE, 'w'))
        micro = v850.V850(v850.connect(UART3_SOCKET), lambda m: None)
        micro.uploader = lambda paths: upload.upload(GDB_SOCKET, paths)
        q = qmp.Qmp(QMP_SOCKET)
        time.sleep(2)

        print('plugging the livi gadget')
        hmi.plug_livi_usb(q)
        hmi.run(g, hmi.USB_START, timeout=60)

        print('uploading rawplay')
        v850.command(micro, f'upload {RAWPLAY}')
        time.sleep(8)
        hmi.run(g, 'ls -l /tmp/rawplay; cksum /tmp/rawplay', timeout=20)
        time.sleep(1)

        path = '--stage' if args.stage else '--direct'
        audio = ' --no-audio' if args.no_audio else ''

        def run_unit():
            try:
                hmi.run(g, f'/tmp/rawplay --usb --hmi {path}{audio} --stats 22', timeout=40)
            except Exception:                         # qemu stops under the reader at exit
                pass

        unit = threading.Thread(target=run_unit, daemon=True)
        unit.start()

        host = Host(USB_SOCKET)
        if not host.connect():
            raise SystemExit('never connected to the usb-livi chardev')
        check('the unit handshake arrives', host.wait_type(5) and host.wait_type(12)
              and host.wait_type(11), f'types {host.types[:12]}')
        if args.no_audio:
            check('--no-audio does not offer the audio handshake', 9 not in host.types,
                  f'types {host.types[:12]}')
        else:
            check('the unit offers the audio handshake', host.wait_type(9),
                  f'types {host.types[:12]}')
        caps = next((m for t, m in host.log if t == 11), b'')
        check('LI_CAPS advertises bands and delta',
              len(caps) >= 5 and caps[4] & 3 == 3, caps.hex())
        hand = host.types[:8]
        check('LI_RESET comes before the first LI_READY',
              12 in hand and 5 in hand and hand.index(12) < hand.index(5), str(hand))

        host.send(mode_msg())
        time.sleep(0.2)

        # a partial before any whole picture must be refused, not painted onto a blank
        # panel: stale + bit 2
        host.send(bands_msg(10, [(0, 8, GREEN)]))
        st = host.wait_ack(10)
        check('bands before a whole picture is stale and asks for a full picture',
              st == 6, f'status {st}')
        im = shot(q, SHOTS[0])
        check('the refused band was not painted',
              color_count(im, (0, 252, 0)) < 500,
              f'{color_count(im, (0, 252, 0))} green samples')

        host.send(frame_msg(11, GREEN))
        check('a whole picture is displayed', host.wait_ack(11) == 1, str(host.acks.get(11)))

        host.send(bands_msg(12, [(100, 8, BLUE)]))
        st = host.wait_ack(12)
        check('a changed-row run is displayed', st == 1, f'status {st}')
        im = shot(q, SHOTS[1])
        box = color_bbox(im, (0, 0, 248))
        check('the band lands on the right rows', box is not None and 95 <= box[1] <= 110
              and box[3] - box[1] >= 5, str(box))
        check('the rest of the whole picture is still there',
              color_count(im, (0, 252, 0)) > 1000,
              f'{color_count(im, (0, 252, 0))} green samples')

        host.send(delta_msg(13, [(200, 10, 20, RED)]))
        st = host.wait_ack(13)
        check('a changed-pixel run is displayed', st == 1, f'status {st}')
        im = shot(q, SHOTS[2])
        box = color_bbox(im, (248, 0, 0))
        check('the delta lands at the right pixels', box is not None and 8 <= box[0] <= 24
              and 195 <= box[1] <= 210 and box[3] - box[1] <= 8, str(box))

        host.send(bands_msg(14, []))
        check('an empty band map is a normal frame', host.wait_ack(14) == 1,
              str(host.acks.get(14)))

        # a partial is built against the immediately previous picture message. a gap
        # (the sender's previous picture was skipped) cannot be applied; it must be
        # refused with "a full picture is needed", and the full repairs the base.
        host.send(bands_msg(16, [(400, 8, RED)]))
        st = host.wait_ack(16)
        check('a partial with the wrong base picture is refused', st == 6, f'status {st}')
        host.send(frame_msg(17, GREEN))
        check('a whole picture repairs the refused base', host.wait_ack(17) == 1,
              str(host.acks.get(17)))
        host.send(bands_msg(18, [(400, 8, BLUE)]))
        check('partials resume after the repair', host.wait_ack(18) == 1,
              str(host.acks.get(18)))

        # an HMI window: the layer is gone, so updates are stale; after the fresh layer
        # attaches the unit must ask for a whole picture (bit 2) again.
        v850.command(micro, 'key ac')
        probe = 100
        opened = False
        deadline = time.time() + 6.0
        while time.time() < deadline:
            host.send(bands_msg(probe, []))
            st = host.wait_ack(probe, timeout=1.5)
            if st is not None and st & 2:
                opened = True
                break
            probe += 1
            time.sleep(0.1)
        check('a climate key opens an HMI window (updates go stale)', opened,
              f'last {host.acks.get(probe)}')
        host.send(bands_msg(probe + 1, [(300, 8, RED)]))
        st = host.wait_ack(probe + 1, timeout=2.0)
        check('an update during the window is stale', st is not None and st & 2, f'status {st}')
        host.send(frame_msg(probe + 2, BLUE))
        st = host.wait_ack(probe + 2, timeout=2.0)
        check('a whole picture during the window is stale', st is not None and st & 2,
              f'status {st}')

        need_full = None
        seq = probe + 3
        deadline = time.time() + 8.0
        while time.time() < deadline:
            host.send(frame_msg(seq, GREEN))
            st = host.wait_ack(seq, timeout=2.0)
            if st is not None and st & 4:
                need_full = (seq, st)
                break
            seq += 1
            time.sleep(0.25)
        check('the fresh layer asks for a full picture (ack bit 2)', need_full is not None,
              f'last {host.acks.get(seq)}')
        if need_full:
            seq = need_full[0] + 1
            host.send(frame_msg(seq, GREEN))
            check('the next whole picture is displayed', host.wait_ack(seq) == 1,
                  str(host.acks.get(seq)))
            host.send(bands_msg(seq + 1, [(300, 8, BLUE)]))
            check('partial updates resume after the window',
                  host.wait_ack(seq + 1) == 1, str(host.acks.get(seq + 1)))

        ok = (host.types.count(12) >= 1 and host.types.count(5) >= 1
              and 10 in host.acks and 11 in host.acks)
        check('the unit stream stayed up through the checks', ok,
              f'acks {sorted(host.acks)[:12]}')
    finally:
        if host:
            host.stop.set()
            try:
                if host.sock:
                    host.sock.close()
            except OSError:
                pass
        if g:
            g.terminate(force=True)
        for p in (USB_SOCKET, QMP_SOCKET, UART3_SOCKET, SER5_SOCKET, GDB_SOCKET):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass

    print(f'\n{len(PASS)} passed, {len(FAIL)} failed')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
