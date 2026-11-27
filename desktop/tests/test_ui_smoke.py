import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading
import time
from pathlib import Path

import pytest

from ipcam_monitor.fake_phone import FakePhone, encoder_available
from ipcam_monitor.server import MonitorServer

pytestmark = pytest.mark.skipif(
    not encoder_available(), reason="PyAV build without libx264"
)


def test_ui_smoke():
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from ipcam_monitor.ui import MainWindow, apply_dark_theme

    app = QApplication.instance() or QApplication([])
    apply_dark_theme(app)

    server = MonitorServer(port=0, log=lambda *_: None)
    server.start()
    phone = FakePhone(
        "127.0.0.1",
        server.port,
        width=640,
        height=360,
        fps=30,
        name="Test Phone",
    )
    sender = threading.Thread(
        target=phone.run, kwargs={"seconds": 4.0}, daemon=True
    )
    sender.start()

    window = MainWindow(server, None)
    window.resize(960, 540)
    window.show()

    output = Path(__file__).resolve().parents[1] / "build" / "ui_smoke.png"
    output.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "saved": False,
        "start": time.monotonic(),
        "deadline": time.monotonic() + 10.0,
    }

    def poll():
        # Give the 500 ms session-sync timer time to create the tile.
        if time.monotonic() - state["start"] < 1.5:
            return
        sessions = server.sessions()
        if sessions and sessions[0].snapshot().frame_seq >= 10:
            window.grab().save(str(output))
            state["saved"] = True
            app.quit()
            return
        if time.monotonic() > state["deadline"]:
            app.quit()

    timer = QTimer()
    timer.timeout.connect(poll)
    timer.start(100)

    try:
        app.exec()
    finally:
        timer.stop()
        window.close()
        server.stop()
        sender.join(timeout=5.0)

    assert state["saved"], "UI never received decoded frames"
    assert output.exists() and output.stat().st_size > 20_000
