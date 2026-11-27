"""Synthetic H.264 RTP sender used for testing without an Android phone.

It renders a moving pattern, encodes it with libx264 (via PyAV) and sends the
same wire format the Android app produces.
"""

from __future__ import annotations

import argparse
import random
import socket
import time
from fractions import Fraction

import av
import numpy as np

from . import protocol as proto


def encoder_available() -> bool:
    try:
        av.Codec("libx264", "w")
        return True
    except Exception:  # noqa: BLE001 - PyAV raises different errors per build
        return False


def make_pattern(width: int, height: int, index: int) -> np.ndarray:
    frame = np.empty((height, width, 3), dtype=np.uint8)
    frame[..., 0] = np.linspace(20, 220, width, dtype=np.uint8)[None, :]
    frame[..., 1] = np.linspace(10, 120, height, dtype=np.uint8)[:, None]
    frame[..., 2] = 60
    box = max(24, height // 6)
    cx = int(index * max(2, width // 240)) % max(1, width - box)
    cy = int(height / 2 - box / 2 + (height / 4) * np.sin(index / 12))
    cy = max(0, min(height - box, cy))
    frame[cy : cy + box, cx : cx + box] = (255, 255, 255)
    bar_width = int((index % 120) / 120 * width)
    frame[height - 16 :, : max(1, bar_width)] = (0, 220, 0)
    return frame


class FakePhone:
    def __init__(
        self,
        host: str,
        port: int,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        bitrate: int = 2_500_000,
        name: str = "Fake Phone",
    ):
        self.host = host
        self.port = port
        self.width = width
        self.height = height
        self.fps = fps
        self.bitrate = bitrate
        self.name = name
        self._codec = self._create_encoder()

    def _create_encoder(self) -> av.CodecContext:
        codec = av.CodecContext.create("libx264", "w")
        codec.width = self.width
        codec.height = self.height
        codec.pix_fmt = "yuv420p"
        codec.time_base = Fraction(1, self.fps)
        codec.framerate = Fraction(self.fps, 1)
        codec.bit_rate = self.bitrate
        codec.gop_size = self.fps
        codec.max_b_frames = 0
        codec.options = {"preset": "ultrafast", "tune": "zerolatency"}
        codec.open()
        return codec

    def run(self, seconds: float = 10.0) -> tuple[int, int]:
        address = (self.host, self.port)
        socket_ = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        socket_.connect(address)
        ssrc = random.getrandbits(32)
        sequence = random.getrandbits(16)
        caps = {
            "app": proto.APP_NAME,
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "rotation": 0,
            "fps": self.fps,
        }
        socket_.send(proto.build_caps(ssrc, caps))
        start = time.monotonic()
        frames = 0
        total_bytes = 0
        try:
            while time.monotonic() - start < seconds:
                target = start + frames / self.fps
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                rgb = make_pattern(self.width, self.height, frames)
                video_frame = av.VideoFrame.from_ndarray(rgb, format="rgb24")
                video_frame = video_frame.reformat(format="yuv420p")
                video_frame.pts = frames
                timestamp = (frames * 90000 // self.fps) & 0xFFFFFFFF
                for packet in self._codec.encode(video_frame):
                    nalus = proto.split_annex_b(bytes(packet))
                    if not nalus:
                        continue
                    datagrams, sequence = proto.packetize_access_unit(
                        nalus, sequence, timestamp, ssrc
                    )
                    for datagram in datagrams:
                        socket_.send(datagram)
                        total_bytes += len(datagram)
                if frames % self.fps == 0:
                    socket_.send(proto.build_caps(ssrc, caps))
                frames += 1
        finally:
            socket_.close()
        return frames, total_bytes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ipcam-fake-phone",
        description="Send a synthetic H.264 stream to an IP Camera monitor.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=proto.DEFAULT_MEDIA_PORT)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--bitrate", type=int, default=2_500_000)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--name", default="Fake Phone")
    args = parser.parse_args(argv)
    if not encoder_available():
        print("libx264 is not available in this PyAV build")
        return 1
    phone = FakePhone(
        host=args.host,
        port=args.port,
        width=args.width,
        height=args.height,
        fps=args.fps,
        bitrate=args.bitrate,
        name=args.name,
    )
    print(f"Sending {args.width}x{args.height}@{args.fps} to {args.host}:{args.port}")
    frames, total_bytes = phone.run(args.seconds)
    print(f"Sent {frames} frames ({total_bytes / 1024 / 1024:.1f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
