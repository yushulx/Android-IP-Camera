import socket

from ipcam_monitor import protocol as proto


def test_rtp_roundtrip_single_nal():
    packet = proto.parse_rtp(
        proto.build_rtp(True, 65535, 123456, 0xDEADBEEF, b"\x65payload")
    )
    assert packet is not None
    assert packet.marker is True
    assert packet.sequence == 65535
    assert packet.timestamp == 123456
    assert packet.ssrc == 0xDEADBEEF
    assert packet.payload == b"\x65payload"


def test_fua_packetization_roundtrip():
    nalu = bytes([0x65]) + bytes((i % 251) + 1 for i in range(5000))
    packets, next_seq = proto.packetize_access_unit([nalu], 100, 9000, 42)
    assert len(packets) > 1
    assert next_seq == (100 + len(packets)) & 0xFFFF
    parsed = [proto.parse_rtp(packet) for packet in packets]
    assert all(packet is not None for packet in parsed)
    assert parsed[-1].marker is True
    assert all(not packet.marker for packet in parsed[:-1])
    access_unit = proto.assemble_access_unit([packet.payload for packet in parsed])
    assert proto.split_annex_b(access_unit) == [nalu]


def test_access_unit_with_sps_pps_idr():
    sps = bytes([0x67, 0x42, 0x00, 0x1E])
    pps = bytes([0x68, 0xCE, 0x3C, 0x80])
    idr = bytes([0x65, 0x88, 0x84, 0x00, 0x21, 0xFF])
    packets, _ = proto.packetize_access_unit([sps, pps, idr], 0, 3000, 7)
    parsed = [proto.parse_rtp(packet) for packet in packets]
    access_unit = proto.assemble_access_unit([packet.payload for packet in parsed])
    assert proto.split_annex_b(access_unit) == [sps, pps, idr]
    assert proto.access_unit_has_nal(access_unit, proto.NAL_IDR)
    assert not proto.access_unit_has_nal(access_unit, 6)  # SEI is not present


def test_rtp_parse_rejects_short_datagram():
    assert proto.parse_rtp(b"\x80\x60\x00") is None


def test_nack_roundtrip_handles_wrap():
    sequences = [65530, 65531, 65532, 2, 3, 100, 101, 130]
    packets = proto.build_nack(11, 22, sequences)
    events = []
    for packet in packets:
        events.extend(proto.parse_rtcp(packet))
    nacks = [event for event in events if isinstance(event, proto.NackEvent)]
    received = set()
    for event in nacks:
        received.update(event.sequences)
    assert received == set(sequences)


def test_pli_roundtrip():
    events = proto.parse_rtcp(proto.build_pli(1, 2))
    assert any(isinstance(event, proto.PliEvent) for event in events)


def test_caps_roundtrip():
    caps = {
        "app": "ipcam",
        "name": "Pixel",
        "width": 1280,
        "height": 720,
        "rotation": 90,
        "fps": 30,
    }
    events = proto.parse_rtcp(proto.build_caps(99, caps))
    assert len(events) == 1
    assert isinstance(events[0], proto.CapsEvent)
    assert events[0].data == caps


def test_discovery_messages():
    probe = proto.parse_discovery(proto.build_discovery_probe())
    assert probe is not None and probe["type"] == "discover"
    offer = proto.parse_discovery(proto.build_discovery_offer("desk", 5004))
    assert offer is not None
    assert offer["name"] == "desk" and offer["media_port"] == 5004
    assert proto.parse_discovery(b"not json") is None


def test_discovery_responder_answers_probe():
    from ipcam_monitor.discovery import DiscoveryResponder

    responder = DiscoveryResponder(
        media_port=5004, discovery_port=0, log=lambda *_: None
    )
    responder.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(2.0)
            client.sendto(
                proto.build_discovery_probe(), ("127.0.0.1", responder.port)
            )
            data, _ = client.recvfrom(2048)
        offer = proto.parse_discovery(data)
        assert offer is not None
        assert offer["type"] == "offer"
        assert offer["media_port"] == 5004
    finally:
        responder.stop()
