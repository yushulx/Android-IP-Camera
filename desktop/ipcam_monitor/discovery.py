"""UDP broadcast discovery responder.

The phone broadcasts a probe to port 5005; every desktop monitor on the LAN
answers with a unicast offer that carries the media port.
"""

from __future__ import annotations

import socket
import threading

from . import protocol as proto


class DiscoveryResponder:
    def __init__(
        self,
        media_port: int,
        discovery_port: int = proto.DEFAULT_DISCOVERY_PORT,
        bind: str = "0.0.0.0",
        name: str | None = None,
        log=print,
    ):
        self._media_port = media_port
        self._name = name or socket.gethostname()
        self._log = log
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._socket.bind((bind, discovery_port))
        except OSError:
            self._socket.close()
            raise
        self._socket.settimeout(0.5)
        self.port = self._socket.getsockname()[1]
        self._running = False
        self._thread: threading.Thread | None = None
        self._announced = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name="discovery-responder", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        try:
            self._socket.close()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _run(self) -> None:
        while self._running:
            try:
                data, address = self._socket.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            message = proto.parse_discovery(data)
            if not message or message.get("type") != "discover":
                continue
            if not self._announced:
                self._announced = True
                self._log(
                    f"Discovery: answered probe from {address[0]} "
                    f"(advertising UDP {self._media_port})"
                )
            try:
                self._socket.sendto(
                    proto.build_discovery_offer(self._name, self._media_port), address
                )
            except OSError:
                pass
