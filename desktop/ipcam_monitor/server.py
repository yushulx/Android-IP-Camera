"""UDP server that multiplexes camera RTP/RTCP streams and owns the sessions."""

from __future__ import annotations

import socket
import threading

from . import protocol as proto
from .session import CameraSession


class MonitorServer:
    def __init__(self, port: int = proto.DEFAULT_MEDIA_PORT, log=print):
        self._log = log
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        self._socket.bind(("0.0.0.0", port))
        self._socket.settimeout(0.2)
        self.port: int = self._socket.getsockname()[1]

        self._lock = threading.Lock()
        self._sessions: dict[str, CameraSession] = {}
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="udp-server", daemon=True)
        self._thread.start()
        self._log(f"Listening for camera streams on UDP port {self.port}")

    def stop(self) -> None:
        self._running = False
        try:
            self._socket.close()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.stop()

    def sessions(self) -> list[CameraSession]:
        with self._lock:
            return list(self._sessions.values())

    def _run(self) -> None:
        while self._running:
            try:
                data, address = self._socket.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self._dispatch(data, address)

    def _dispatch(self, data: bytes, address: tuple[str, int]) -> None:
        if len(data) >= 4 and 192 <= data[1] <= 223:
            for event in proto.parse_rtcp(data):
                if isinstance(event, proto.CapsEvent):
                    session = self._get_session(address, create=True)
                    if session is not None:
                        session.apply_caps(event.data, address)
            return
        if len(data) >= 12 and (data[1] & 0x7F) == proto.RTP_PAYLOAD_TYPE:
            packet = proto.parse_rtp(data)
            if packet is None:
                return
            session = self._get_session(address, create=True)
            if session is not None:
                session.submit_rtp(packet, address)

    def _get_session(
        self, address: tuple[str, int], create: bool
    ) -> CameraSession | None:
        key = address[0]
        with self._lock:
            session = self._sessions.get(key)
            if session is None and create:
                session = CameraSession(
                    key=key,
                    send_rtcp=lambda payload, session_key=key: self._send_to(
                        session_key, payload
                    ),
                    log=self._log,
                )
                self._sessions[key] = session
                session.start()
                self._log(f"New camera session: {key}")
            return session

    def _send_to(self, key: str, payload: bytes) -> None:
        with self._lock:
            session = self._sessions.get(key)
            address = session.address if session is not None else None
        if address is None:
            return
        try:
            self._socket.sendto(payload, address)
        except OSError:
            pass
