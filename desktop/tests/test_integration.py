import threading
import time

import pytest

from ipcam_monitor.fake_phone import FakePhone, encoder_available
from ipcam_monitor.server import MonitorServer

pytestmark = pytest.mark.skipif(
    not encoder_available(), reason="PyAV build without libx264"
)


def test_end_to_end_decode():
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
        target=phone.run, kwargs={"seconds": 3.0}, daemon=True
    )
    sender.start()
    session = None
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            sessions = server.sessions()
            if sessions:
                session = sessions[0]
                snapshot = session.snapshot()
                if (
                    snapshot.frame is not None
                    and snapshot.frame_seq >= 20
                    and snapshot.active
                ):
                    break
            time.sleep(0.1)
    finally:
        sender.join(timeout=5.0)
        server.stop()

    assert session is not None, "no camera session was created"
    snapshot = session.snapshot()
    assert snapshot.frame is not None, "no frame was decoded"
    assert snapshot.frame_seq >= 20
    assert snapshot.width == 640 and snapshot.height == 360
    assert snapshot.fps > 0
    assert snapshot.lost_frames == 0
