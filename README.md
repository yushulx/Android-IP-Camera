# Android IP Camera

Turn an Android phone into a private IP camera and watch it from a desktop
monitor on the same local network. The phone captures with Camera2, encodes
H.264 on its hardware encoder, and streams over RTP/UDP. The desktop monitor is
built with Python and PySide6, decodes with PyAV, and lays out every camera in a
grid.

![Desktop monitor](docs/screenshot.png)

This is a ground-up rewrite of the original 2016 sample (raw YUV over TCP +
Java Swing). The old implementation is preserved in the git history.

**Read the walkthrough:** [Turn an Android Phone into a Private IP Camera with H.264 and a Python Monitor](https://www.dynamsoft.com/codepool/making-android-smart-phone-a-remote-ip-camera.html) — the step-by-step article that explains the encoder, the RTP/RTCP layer and the desktop monitor in this repository.

## Architecture

```
Android phone
  Camera2 (preview + encoder surfaces)
    -> MediaCodec H.264 (hardware, 720p30, 2.5 Mbps, no B-frames, SPS/PPS per IDR)
      -> RTP packetizer (FU-A, 1200-byte payloads) -> UDP 5004
                                 ^ RTCP NACK / PLI / APP caps
                                 |
Desktop (Python 3.12+, PySide6, PyAV)  UDP discovery responder on 5005
  UDP server -> per-camera session (reassembly, jitter, NACK/PLI)
    -> H.264 software decode -> latest frame -> Qt grid (30 Hz pull, no queueing)
```

- Automatic discovery: the phone broadcasts a probe to UDP 5005; every desktop
  monitor replies with its IP and media port. Manual IP/port entry is always
  available as a fallback.
- Loss recovery: the desktop NACKs missing RTP packets and requests keyframes
  (PLI); the phone retransmits from a one-second cache.
- Latency: frames are dropped rather than queued; expect roughly 150-250 ms
  glass-to-glass on a clean Wi-Fi LAN.
- Orientation: the encoder stream is always in sensor orientation, and the caps
  message carries the rotation the desktop has to apply. The on-phone preview is
  handled separately: some HALs (MTK) already rotate the preview buffers to the
  display orientation, visible as a transposed SurfaceTexture transform, so the
  preview view is only fitted (never rotated blindly, never resized - a
  TextureView forwards its own size to the camera stream).

See [docs/protocol.md](docs/protocol.md) for the wire format.

## Repository layout

```
android/                    Android app (Kotlin, Gradle, no AndroidX dependencies)
  app/src/main/java/com/dynamsoft/ipcamera/
    MainActivity.kt         UI, IP/port settings, discovery, permissions
    DiscoveryClient.kt      UDP broadcast discovery client
    CameraStreamer.kt       Camera2 capture session and lifecycle
    H264Encoder.kt          MediaCodec hardware encoder
    RtpSender.kt            RTP sender, retransmission cache, RTCP NACK/PLI
    WireProtocol.kt         RTP/RTCP/Annex-B helpers
desktop/
  ipcam_monitor/
    __main__.py             CLI entry point
    server.py               UDP media server and session registry
    session.py              Reassembly, NACK/PLI, PyAV decoder, stats
    discovery.py            Discovery responder
    ui.py                   Qt grid UI, overlays, snapshots
    fake_phone.py           Synthetic H.264 sender for testing
  tests/                    Protocol, discovery, integration, UI tests
docs/protocol.md
```

## Requirements

- Android 7.0+ phone with a back camera, same Wi-Fi/LAN as the desktop.
- Desktop Python 3.10+ (tested with 3.12); Windows, macOS or Linux.
- UDP ports 5004 (media) and 5005 (discovery) reachable between the devices.

## Quick start (desktop)

Windows:

```bat
cd desktop
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
.venv/Scripts/python.exe -m ipcam_monitor
```

macOS / Linux:

```bash
cd desktop
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m ipcam_monitor
```

Options:

| Option | Default | Description |
| --- | --- | --- |
| `--port` | `5004` | UDP media port; the discovery offer advertises it |
| `--discovery-port` | `5005` | UDP discovery port |
| `--no-discovery` | off | Disable the discovery responder |
| `--fullscreen` | off | Start in fullscreen |

The window shows one tile per phone. Double-click a tile to focus it (`Esc`
restores the grid). Press `S` to save JPEG snapshots to `Pictures/IPCamera`
(the full path is shown after saving); `F11` toggles fullscreen. **Remove
Offline** hides tiles of cameras that stopped streaming; it never deletes files.

To try the desktop without a phone (from the `desktop/` directory, using the
interpreter of your virtual environment):

```bash
python -m ipcam_monitor.fake_phone --host 127.0.0.1 --seconds 30
```

## Quick start (Android)

1. Open the `android/` folder in Android Studio (or build from the command
   line with `./gradlew assembleDebug` and an installed Android SDK; the APK is
   written to `app/build/outputs/apk/debug/app-debug.apk`).
2. Install the APK on the phone.
3. Start the desktop monitor first.
4. Open the app: it auto-detects the desktop on the LAN. If discovery is
   blocked (AP isolation, firewall), tap **Detect** again or type the desktop IP
   and port manually. Enable **Start**.

The app streams while it is in the foreground and keeps the screen on. It stops
when the app is backgrounded.

Android defaults: 1280x720 (falls back to 960x540/640x480), 30 fps,
2.5 Mbps, 1 s keyframe interval.

## Performance notes

- One 720p30 stream uses roughly 2.5 Mbps. Software H.264 decoding costs a few
  percent of one modern desktop core per stream; the grid is intended for a
  handful of cameras (about four at 720p on a modern desktop). Measure on your
  hardware.
- Wi-Fi 5 GHz is recommended for multiple cameras. Use the desktop UI stats to
  watch fps and bitrate; `SIGNAL LOST` means no packets for five seconds.

## Development

```bash
cd desktop
pip install -r requirements-dev.txt
pytest
```

The suite includes protocol/discovery unit tests, an end-to-end RTP/H.264
decode test driven by the fake phone sender, and an offscreen UI smoke test.

## Troubleshooting

- **Phone and desktop on different networks**: the devices must share one
  network. Join the same Wi-Fi, or enable USB tethering on the phone and use the
  new USB network adapter on the desktop.
- **No desktop found**: some routers isolate wireless clients or block
  broadcast. Enter the desktop IP manually. Also allow Python through the
  firewall (UDP 5004 and 5005).
- **Black tile / no video**: make sure the phone and desktop are on the same
  subnet, the desktop is started first, and no VPN is capturing the traffic.
- **Stutter or `waiting for keyframe`**: Wi-Fi loss. Move closer to the AP or
  lower the resolution in `CameraStreamer.kt`.
- **Windows firewall prompt**: allow private networks for both ports.

## Security

There is no authentication or encryption. Run this only on a trusted local
network. Do not expose the ports to the internet.

## License

MIT. See [LICENSE](LICENSE).
