"""Desktop entry point: ``python -m ipcam_monitor``."""

from __future__ import annotations

import argparse
import sys

from PySide6.QtWidgets import QApplication

from . import protocol as proto
from .discovery import DiscoveryResponder
from .server import MonitorServer
from .ui import MainWindow, apply_dark_theme


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ipcam-monitor",
        description="Receive H.264 streams from Android IP Camera phones.",
    )
    parser.add_argument(
        "--port", type=int, default=proto.DEFAULT_MEDIA_PORT, help="UDP media port"
    )
    parser.add_argument(
        "--discovery-port",
        type=int,
        default=proto.DEFAULT_DISCOVERY_PORT,
        help="UDP discovery port",
    )
    parser.add_argument(
        "--no-discovery", action="store_true", help="disable the discovery responder"
    )
    parser.add_argument(
        "--fullscreen", action="store_true", help="start in fullscreen mode"
    )
    args = parser.parse_args(argv)

    app = QApplication([sys.argv[0]])
    apply_dark_theme(app)

    server = MonitorServer(port=args.port)
    server.start()

    discovery: DiscoveryResponder | None = None
    if not args.no_discovery:
        try:
            discovery = DiscoveryResponder(
                media_port=server.port, discovery_port=args.discovery_port
            )
            discovery.start()
            print(f"Discovery responder on UDP port {discovery.port}")
        except OSError as exc:
            print(f"warning: discovery disabled ({exc})")

    window = MainWindow(server, discovery)
    window.show()
    if args.fullscreen:
        window.showFullScreen()

    try:
        return app.exec()
    finally:
        server.stop()
        if discovery is not None:
            discovery.stop()


if __name__ == "__main__":
    raise SystemExit(main())
