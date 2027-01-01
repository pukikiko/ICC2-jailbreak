#!/usr/bin/env python3
# host-side audio loopback over the unix-socket transport, no usb and no emulator:
#
#     make out/rawplay && make -C rawplay rawlink linux-client
#     python3 rawplay/test_audio.py
#
# rawlink sends its built-in 1 kHz test tone in the new LR_AUDIO messages while
# rawplay-linux sends a 440 Hz u8/8k microphone tone back as LI_AUDIO. the test
# checks both PCM streams, the video stream, the 20 ms chunking, the exact wire
# formats, and that a playback-only client still negotiates audio.
import os, re, signal, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
RAWLINK = os.path.join(HERE, 'out', 'rawlink')
CLIENT = os.path.join(HERE, 'out', 'rawplay-linux')
SECONDS = 6


def main():
    for p in (RAWLINK, CLIENT):
        if not os.path.exists(p):
            raise SystemExit(f'missing {p}; build with make out/rawplay && '
                             f'make -C rawplay rawlink linux-client')
    tmp = tempfile.mkdtemp(prefix='rawplay-audio-')
    sock = os.path.join(tmp, 'link.sock')
    rx = os.path.join(tmp, 'rx.s16')
    mic_in = os.path.join(tmp, 'mic-tx.u8')
    mic_out = os.path.join(tmp, 'mic-rx.u8')
    cli_log = os.path.join(tmp, 'client.log')
    host_log = os.path.join(tmp, 'host.log')

    cli = subprocess.Popen(
        [CLIENT, '--sock', sock, '--headless', '--audio', '--audio-dump', rx,
         '--mic-test', '--mic-dump', mic_in, '--seconds', str(SECONDS), '--stats'],
        stdout=open(cli_log, 'w'), stderr=subprocess.STDOUT,
        env={**os.environ, 'SDL_AUDIODRIVER': 'dummy'})
    time.sleep(0.4)
    host = subprocess.Popen(
        [RAWLINK, 'stream', sock, '--test', '--audio-test', '--audio-out', mic_out,
         '--seconds', str(SECONDS), '--stats'],
        stdout=open(host_log, 'w'), stderr=subprocess.STDOUT)
    host.wait(timeout=SECONDS + 10)
    cli.wait(timeout=SECONDS + 10)

    ok = True
    def check(name, cond, detail=''):
        nonlocal ok
        print(('PASS ' if cond else 'FAIL ') + name + (': ' + detail if detail else ''))
        ok = ok and cond

    rx_data = open(rx, 'rb').read() if os.path.exists(rx) else b''
    mic_tx = open(mic_in, 'rb').read() if os.path.exists(mic_in) else b''
    mic_rx = open(mic_out, 'rb').read() if os.path.exists(mic_out) else b''

    check('downstream is exact 20 ms s16le chunks',
          len(rx_data) > 0 and len(rx_data) % 3528 == 0, f'{len(rx_data)} bytes')
    if rx_data:
        import struct
        s = struct.unpack('<%dh' % (len(rx_data) // 2), rx_data)
        peak = max(abs(x) for x in s)
        zc = sum(1 for a, b in zip(s, s[1:]) if (a < 0) != (b < 0))
        hz = zc / 2 / (len(rx_data) / 176400)
        check('downstream tone is present', peak > 1000, f'peak {peak}')
        check('downstream is the 1 kHz test tone', 900 <= hz <= 1100, f'{hz:.0f} Hz')

    check('microphone is exact 20 ms u8 chunks',
          len(mic_rx) > 0 and len(mic_rx) % 160 == 0, f'{len(mic_rx)} bytes')
    check('microphone loopback is byte-identical', mic_tx == mic_rx,
          f'{len(mic_tx)} vs {len(mic_rx)}')
    if mic_rx:
        zc = sum(1 for a, b in zip(mic_rx, mic_rx[1:])
                 if (a < 128) != (b < 128))
        hz = zc / 2 / (len(mic_rx) / 8000)
        check('microphone is the 440 Hz test tone', 400 <= hz <= 480, f'{hz:.0f} Hz')

    log = open(cli_log).read()
    check('video kept flowing', re.search(r'\b[1-9][0-9]* frames,', log) is not None)

    # Playback-only: the unit must advertise its audio handshake even when there is no
    # microphone behind it, or rawlink never sends LR_AUDIO_CFG/PCM downstream.
    sock2 = os.path.join(tmp, 'play.sock')
    rx2 = os.path.join(tmp, 'rx-only.s16')
    cli2_log = os.path.join(tmp, 'client-only.log')
    host2_log = os.path.join(tmp, 'host-only.log')
    cli2 = subprocess.Popen(
        [CLIENT, '--sock', sock2, '--headless', '--audio', '--audio-dump', rx2,
         '--seconds', '4', '--stats'],
        stdout=open(cli2_log, 'w'), stderr=subprocess.STDOUT,
        env={**os.environ, 'SDL_AUDIODRIVER': 'dummy'})
    time.sleep(0.4)
    host2 = subprocess.Popen(
        [RAWLINK, 'stream', sock2, '--test', '--audio-test', '--seconds', '3',
         '--stats'], stdout=open(host2_log, 'w'), stderr=subprocess.STDOUT)
    host2.wait(timeout=10)
    cli2.wait(timeout=10)
    rx2_data = open(rx2, 'rb').read() if os.path.exists(rx2) else b''
    check('playback-only client receives downstream PCM',
          len(rx2_data) > 0 and len(rx2_data) % 3528 == 0,
          f'{len(rx2_data)} bytes')
    if rx2_data:
        import struct
        s = struct.unpack('<%dh' % (len(rx2_data) // 2), rx2_data)
        zc = sum(1 for a, b in zip(s, s[1:]) if (a < 0) != (b < 0))
        hz = zc / 2 / (len(rx2_data) / 176400)
        check('playback-only downlink is the 1 kHz test tone', 900 <= hz <= 1100,
              f'{hz:.0f} Hz')

    # Mic-only: --audio-out without --audio keeps the LI_AUDIO handshake and the
    # microphone uplink, but never sends downstream PCM.  The PCM5102A image uses
    # this so the car keeps its microphone while LIVI's playback stays local.
    sock3 = os.path.join(tmp, 'mic-only.sock')
    rx3 = os.path.join(tmp, 'rx-mic-only.s16')
    mic_out3 = os.path.join(tmp, 'mic-only.u8')
    cli3_log = os.path.join(tmp, 'client-mic-only.log')
    host3_log = os.path.join(tmp, 'host-mic-only.log')
    cli3 = subprocess.Popen(
        [CLIENT, '--sock', sock3, '--headless', '--audio', '--audio-dump', rx3,
         '--mic-test', '--seconds', '4', '--stats'],
        stdout=open(cli3_log, 'w'), stderr=subprocess.STDOUT,
        env={**os.environ, 'SDL_AUDIODRIVER': 'dummy'})
    time.sleep(0.4)
    host3 = subprocess.Popen(
        [RAWLINK, 'stream', sock3, '--test', '--audio-out', mic_out3,
         '--seconds', '3', '--stats'],
        stdout=open(host3_log, 'w'), stderr=subprocess.STDOUT)
    host3.wait(timeout=10)
    cli3.wait(timeout=10)
    rx3_data = open(rx3, 'rb').read() if os.path.exists(rx3) else b''
    mic_rx3 = open(mic_out3, 'rb').read() if os.path.exists(mic_out3) else b''
    check('mic-only client sends no downstream PCM', len(rx3_data) == 0,
          f'{len(rx3_data)} bytes')
    check('mic-only client still sends the microphone uplink',
          len(mic_rx3) > 0 and len(mic_rx3) % 160 == 0, f'{len(mic_rx3)} bytes')
    if mic_rx3:
        zc = sum(1 for a, b in zip(mic_rx3, mic_rx3[1:])
                 if (a < 128) != (b < 128))
        hz = zc / 2 / (len(mic_rx3) / 8000)
        check('mic-only uplink is the 440 Hz test tone', 400 <= hz <= 480,
              f'{hz:.0f} Hz')

    if not ok:
        print('\nclient log:\n' + open(cli_log).read())
        print('\nhost log:\n' + open(host_log).read())
        print('\nplayback-only client log:\n' + open(cli2_log).read())
        print('\nplayback-only host log:\n' + open(host2_log).read())
        print('\nmic-only client log:\n' + open(cli3_log).read())
        print('\nmic-only host log:\n' + open(host3_log).read())
    return 0 if ok else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired:
        print('FAIL timeout')
        sys.exit(1)
