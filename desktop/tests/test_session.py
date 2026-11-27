import threading

from ipcam_monitor import protocol as proto
from ipcam_monitor.session import CameraSession


def test_ssrc_change_does_not_deadlock():
    """The phone restarting changes SSRC, which resets the session state."""
    session = CameraSession("test", send_rtcp=lambda payload: None, log=lambda *_: None)
    session.start()
    try:
        session.submit_rtp(
            proto.RtpPacket(False, 96, 1, 1000, 1111, b"x"),
            ("127.0.0.1", 5004),
        )
        session.submit_rtp(
            proto.RtpPacket(False, 96, 2, 2000, 2222, b"y"),
            ("127.0.0.1", 5004),
        )
        result = {}

        def read_snapshot():
            result["snapshot"] = session.snapshot()

        reader = threading.Thread(target=read_snapshot, daemon=True)
        reader.start()
        reader.join(timeout=2.0)
        assert not reader.is_alive(), "snapshot() blocked after an SSRC change"
        assert "snapshot" in result
        assert result["snapshot"].awaiting_keyframe
    finally:
        session.stop()
