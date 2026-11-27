"""Per-camera receive pipeline: RTP reassembly, NACK/PLI recovery, H.264 decode."""

from __future__ import annotations

import queue
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

import av
import numpy as np

from . import protocol as proto

FRAME_TIMEOUT = 0.15
NACK_DELAY = 0.015
NACK_RETRY = 0.04
NACK_ATTEMPTS = 3
NACK_BATCH = 32
MISSING_TTL = 0.30
PLI_MIN_INTERVAL = 0.30
ACTIVE_TIMEOUT = 5.0
STATS_WINDOW = 2.0
MAX_SEQ_JUMP = 20000


class H264Decoder:
    def __init__(self) -> None:
        self._context: av.CodecContext | None = None

    def reset(self) -> None:
        self._context = None

    def decode(self, access_unit: bytes) -> list[np.ndarray]:
        if self._context is None:
            self._context = av.CodecContext.create("h264", "r")
        frames = self._context.decode(av.Packet(access_unit))
        return [frame.to_ndarray(format="rgb24") for frame in frames]


@dataclass
class _MissingPacket:
    first_seen: float
    last_nack: float = 0.0
    attempts: int = 0


@dataclass
class _FrameAssembly:
    timestamp: int
    start_ext: int
    last_ext: int
    created: float
    marker: bool = False
    parts: dict[int, bytes] = field(default_factory=dict)

    def complete(self) -> bool:
        return self.marker and len(self.parts) == self.last_ext - self.start_ext + 1


@dataclass(frozen=True)
class SessionSnapshot:
    key: str
    name: str
    source: str
    active: bool
    awaiting_keyframe: bool
    frame_seq: int
    frame: np.ndarray | None
    width: int
    height: int
    rotation: int
    fps: float
    kbps: float
    lost_frames: int
    last_error: str
    uptime: float


class CameraSession:
    def __init__(
        self,
        key: str,
        send_rtcp: Callable[[bytes], None],
        log=print,
    ):
        self.key = key
        self._send_rtcp = send_rtcp
        self._log = log
        self.address: tuple[str, int] | None = None

        self._queue: queue.Queue[proto.RtpPacket] = queue.Queue(maxsize=1024)
        self._running = False
        self._thread: threading.Thread | None = None
        self._started = time.monotonic()

        self._lock = threading.RLock()
        self._latest_frame: np.ndarray | None = None
        self._frame_seq = 0
        self._name = ""
        self._rotation = 0
        self._fps = 0.0
        self._kbps = 0.0
        self._lost_frames = 0
        self._last_error = ""
        self._await_keyframe = True
        self._last_packet_time = 0.0

        self._ssrc: int | None = None
        self._sender_ssrc = random.getrandbits(32)
        self._highest_ext: int | None = None
        self._next_start_ext: int | None = None
        self._last_decoded_ts = -1
        self._missing: dict[int, _MissingPacket] = {}
        self._frames: dict[int, _FrameAssembly] = {}
        self._decoder = H264Decoder()
        self._decode_errors = 0
        self._decode_times: deque[float] = deque()
        self._byte_times: deque[tuple[float, int]] = deque()
        self._last_pli = 0.0

    # -- public API ---------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name=f"camera-{self.key}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def submit_rtp(self, packet: proto.RtpPacket, address: tuple[str, int]) -> None:
        self.address = address
        try:
            self._queue.put_nowait(packet)
        except queue.Full:
            # The decoder fell behind; drop the oldest packet so the stream
            # stays close to real time.
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(packet)
            except queue.Empty:
                pass

    def apply_caps(self, caps: dict, address: tuple[str, int]) -> None:
        self.address = address
        name = caps.get("name")
        rotation = caps.get("rotation")
        with self._lock:
            if isinstance(name, str) and name.strip():
                self._name = name.strip()[:64]
            if isinstance(rotation, (int, float)):
                self._rotation = int(rotation) % 360

    def snapshot(self) -> SessionSnapshot:
        with self._lock:
            frame = self._latest_frame
            width = frame.shape[1] if frame is not None else 0
            height = frame.shape[0] if frame is not None else 0
            active = (
                self._last_packet_time > 0
                and time.monotonic() - self._last_packet_time < ACTIVE_TIMEOUT
            )
            return SessionSnapshot(
                key=self.key,
                name=self._name or self.key,
                source=self.address[0] if self.address else self.key,
                active=active,
                awaiting_keyframe=self._await_keyframe,
                frame_seq=self._frame_seq,
                frame=frame,
                width=width,
                height=height,
                rotation=self._rotation,
                fps=self._fps,
                kbps=self._kbps,
                lost_frames=self._lost_frames,
                last_error=self._last_error,
                uptime=time.monotonic() - self._started,
            )

    # -- worker -------------------------------------------------------------

    def _run(self) -> None:
        while self._running:
            try:
                packet = self._queue.get(timeout=0.01)
            except queue.Empty:
                packet = None
            now = time.monotonic()
            if packet is not None:
                self._handle_packet(packet, now)
            self._tick(now)

    def _handle_packet(self, packet: proto.RtpPacket, now: float) -> None:
        with self._lock:
            self._last_packet_time = now
            if self._ssrc is None:
                self._ssrc = packet.ssrc
            elif packet.ssrc != self._ssrc:
                self._ssrc = packet.ssrc
                self._reset_stream(now)

        self._byte_times.append((now, len(packet.payload) + 12))
        ext = self._extend(packet.sequence, now)
        if ext is None:
            return
        if self._last_decoded_ts >= 0 and self._is_older_ts(
            packet.timestamp, self._last_decoded_ts
        ):
            return

        frame = self._frames.get(packet.timestamp)
        if frame is None:
            start = self._next_start_ext if self._next_start_ext is not None else ext
            start = min(start, ext)
            frame = _FrameAssembly(
                timestamp=packet.timestamp,
                start_ext=start,
                last_ext=ext,
                created=now,
            )
            self._frames[packet.timestamp] = frame
        if ext < frame.start_ext:
            frame.start_ext = ext
        if ext > frame.last_ext:
            frame.last_ext = ext
        frame.parts[ext] = packet.payload
        if packet.marker:
            frame.marker = True
            # The next access unit starts right after this marker, even if the
            # current frame still waits for retransmissions.
            self._next_start_ext = ext + 1
        if frame.complete():
            self._frames.pop(packet.timestamp, None)
            self._finalize_frame(frame)

    def _extend(self, sequence: int, now: float) -> int | None:
        if self._highest_ext is None:
            self._highest_ext = sequence
            return sequence
        reference = self._highest_ext & 0xFFFF
        delta = ((sequence - reference + 0x8000) & 0xFFFF) - 0x8000
        if abs(delta) > MAX_SEQ_JUMP:
            # Sender restarted its sequence space without changing SSRC.
            self._reset_stream(now)
            self._highest_ext = sequence
            return sequence
        ext = self._highest_ext + delta
        previous_high = self._highest_ext
        if ext > previous_high:
            for lost in range(previous_high + 1, ext):
                self._missing.setdefault(lost, _MissingPacket(now))
            self._highest_ext = ext
        if ext < self._highest_ext - 4096:
            return None  # ancient duplicate
        self._missing.pop(ext, None)
        return ext

    def _finalize_frame(self, frame: _FrameAssembly) -> None:
        self._next_start_ext = frame.last_ext + 1
        ordered = [frame.parts[ext] for ext in range(frame.start_ext, frame.last_ext + 1)]
        access_unit = proto.assemble_access_unit(ordered)
        if not access_unit:
            return
        if self._last_decoded_ts >= 0 and self._is_older_ts(
            frame.timestamp, self._last_decoded_ts
        ):
            return
        is_idr = proto.access_unit_has_nal(access_unit, proto.NAL_IDR)
        if self._await_keyframe and not is_idr:
            return
        try:
            images = self._decoder.decode(access_unit)
        except Exception as exc:  # noqa: BLE001 - third-party decoder errors
            self._decode_errors += 1
            with self._lock:
                self._last_error = f"decode error: {exc}"
            if self._decode_errors >= 2:
                self._decoder.reset()
                self._decode_errors = 0
                self._request_keyframe()
            return
        self._decode_errors = 0
        self._last_decoded_ts = frame.timestamp
        with self._lock:
            self._await_keyframe = False
            self._last_error = ""
        for image in images:
            with self._lock:
                self._latest_frame = image
                self._frame_seq += 1
            self._decode_times.append(time.monotonic())

    def _tick(self, now: float) -> None:
        self._drop_incomplete_frames(now)
        self._send_nacks(now)
        self._update_stats(now)
        if self._running and self._await_keyframe:
            self._request_keyframe()

    def _drop_incomplete_frames(self, now: float) -> None:
        for timestamp, frame in list(self._frames.items()):
            if now - frame.created <= FRAME_TIMEOUT:
                continue
            self._frames.pop(timestamp, None)
            self._next_start_ext = None
            with self._lock:
                self._lost_frames += 1
                self._last_error = "frame lost; waiting for keyframe"
            self._await_keyframe = True
            self._request_keyframe()

    def _send_nacks(self, now: float) -> None:
        if self._ssrc is None or not self._missing:
            return
        batch: list[int] = []
        for ext, missing in list(self._missing.items()):
            if now - missing.first_seen > MISSING_TTL:
                self._missing.pop(ext, None)
                continue
            if (
                missing.attempts < NACK_ATTEMPTS
                and now - missing.last_nack >= NACK_RETRY
                and now - missing.first_seen >= NACK_DELAY
            ):
                batch.append(ext & 0xFFFF)
                missing.last_nack = now
                missing.attempts += 1
                if len(batch) >= NACK_BATCH:
                    break
        if not batch:
            return
        for packet in proto.build_nack(self._sender_ssrc, self._ssrc, batch):
            self._send_rtcp(packet)

    def _update_stats(self, now: float) -> None:
        while self._decode_times and now - self._decode_times[0] > STATS_WINDOW:
            self._decode_times.popleft()
        while self._byte_times and now - self._byte_times[0][0] > STATS_WINDOW:
            self._byte_times.popleft()
        elapsed = now - self._started
        window = STATS_WINDOW if elapsed >= STATS_WINDOW else max(elapsed, 0.5)
        fps = len(self._decode_times) / window
        kbps = sum(size for _, size in self._byte_times) * 8 / window / 1000
        with self._lock:
            self._fps = fps
            self._kbps = kbps

    def _request_keyframe(self) -> None:
        if self._ssrc is None:
            return
        now = time.monotonic()
        if now - self._last_pli < PLI_MIN_INTERVAL:
            return
        self._last_pli = now
        self._send_rtcp(proto.build_pli(self._sender_ssrc, self._ssrc))

    def _reset_stream(self, now: float) -> None:
        self._highest_ext = None
        self._next_start_ext = None
        self._last_decoded_ts = -1
        self._missing.clear()
        self._frames.clear()
        self._decoder.reset()
        self._decode_errors = 0
        self._await_keyframe = True
        with self._lock:
            self._last_error = "stream restarted; waiting for keyframe"

    @staticmethod
    def _is_older_ts(candidate: int, reference: int) -> bool:
        delta = ((candidate - reference + 0x80000000) & 0xFFFFFFFF) - 0x80000000
        return delta < 0
