"""Wire protocol shared by the Android camera and the desktop monitor.

Media is standard RTP (RFC 3550) carrying H.264 (RFC 6184) over UDP.
Feedback is a small subset of RTCP: Generic NACK and PLI.
Discovery is a JSON request/response over UDP broadcast.

See docs/protocol.md for the normative description.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass

APP_NAME = "ipcam"
DEFAULT_MEDIA_PORT = 5004
DEFAULT_DISCOVERY_PORT = 5005

RTP_VERSION = 2
RTP_PAYLOAD_TYPE = 96
# Keeps a full UDP datagram below a typical 1500-byte Ethernet MTU.
MAX_RTP_PAYLOAD = 1200

RTP_HEADER = struct.Struct("!BBHII")
RTCP_HEADER = struct.Struct("!BBH")

RTCP_APP = 204
RTCP_RTPFB = 205
RTCP_PSFB = 206
RTCP_FMT_NACK = 1
RTCP_FMT_PLI = 1
RTCP_APP_NAME = b"IPCV"

NAL_IDR = 5
NAL_SPS = 7
NAL_PPS = 8
NAL_FU_A = 28

START_CODE = b"\x00\x00\x00\x01"


@dataclass(frozen=True)
class RtpPacket:
    marker: bool
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes


@dataclass(frozen=True)
class CapsEvent:
    data: dict


@dataclass(frozen=True)
class NackEvent:
    sequences: tuple[int, ...]


@dataclass(frozen=True)
class PliEvent:
    pass


RtcpEvent = CapsEvent | NackEvent | PliEvent


def parse_rtp(data: bytes) -> RtpPacket | None:
    if len(data) < RTP_HEADER.size:
        return None
    b0, b1, seq, timestamp, ssrc = RTP_HEADER.unpack_from(data, 0)
    if (b0 >> 6) != RTP_VERSION:
        return None
    cc = b0 & 0x0F
    offset = RTP_HEADER.size + cc * 4
    if b0 & 0x10:  # header extension
        if len(data) < offset + 4:
            return None
        ext_words = struct.unpack_from("!H", data, offset + 2)[0]
        offset += 4 + ext_words * 4
    end = len(data)
    if b0 & 0x20 and end > offset:  # padding
        end -= data[-1]
    if end < offset:
        return None
    return RtpPacket(
        marker=bool(b1 & 0x80),
        payload_type=b1 & 0x7F,
        sequence=seq,
        timestamp=timestamp,
        ssrc=ssrc,
        payload=data[offset:end],
    )


def build_rtp(
    marker: bool,
    sequence: int,
    timestamp: int,
    ssrc: int,
    payload: bytes,
) -> bytes:
    header = RTP_HEADER.pack(
        0x80,
        (0x80 if marker else 0) | RTP_PAYLOAD_TYPE,
        sequence & 0xFFFF,
        timestamp & 0xFFFFFFFF,
        ssrc & 0xFFFFFFFF,
    )
    return header + payload


def packetize_access_unit(
    nalus: list[bytes],
    sequence: int,
    timestamp: int,
    ssrc: int,
) -> tuple[list[bytes], int]:
    """Packetize one H.264 access unit into RTP datagrams.

    Returns the datagrams and the next sequence number. The marker bit is set
    on the final datagram of the access unit.
    """
    packets: list[bytes] = []
    seq = sequence
    for nalu in nalus:
        if not nalu:
            continue
        if len(nalu) <= MAX_RTP_PAYLOAD:
            packets.append(build_rtp(False, seq, timestamp, ssrc, nalu))
            seq = (seq + 1) & 0xFFFF
            continue
        nri = nalu[0] & 0xE0
        nal_type = nalu[0] & 0x1F
        body = nalu[1:]
        chunk_size = MAX_RTP_PAYLOAD - 2
        offset = 0
        while offset < len(body):
            chunk = body[offset : offset + chunk_size]
            fu_header = (0x80 if offset == 0 else 0) | (
                0x40 if offset + len(chunk) >= len(body) else 0
            ) | nal_type
            payload = bytes((nri | NAL_FU_A, fu_header)) + chunk
            packets.append(build_rtp(False, seq, timestamp, ssrc, payload))
            seq = (seq + 1) & 0xFFFF
            offset += len(chunk)
    if packets:
        last = bytearray(packets[-1])
        last[1] |= 0x80
        packets[-1] = bytes(last)
    return packets, seq


def split_annex_b(data: bytes) -> list[bytes]:
    """Split an Annex-B byte stream into raw NAL units (start codes removed)."""
    starts: list[tuple[int, int]] = []
    i = 0
    size = len(data)
    while i + 3 <= size:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                starts.append((i, 3))
                i += 3
                continue
            if i + 4 <= size and data[i + 2] == 0 and data[i + 3] == 1:
                starts.append((i, 4))
                i += 4
                continue
        i += 1
    nalus: list[bytes] = []
    for index, (position, length) in enumerate(starts):
        begin = position + length
        end = starts[index + 1][0] if index + 1 < len(starts) else size
        if end > begin:
            nalus.append(data[begin:end])
    return nalus


def assemble_access_unit(payloads: list[bytes]) -> bytes:
    """Reassemble RTP payloads (in sequence order) into an Annex-B access unit."""
    out = bytearray()
    pending: bytearray | None = None
    for payload in payloads:
        if len(payload) < 1:
            continue
        if (payload[0] & 0x1F) != NAL_FU_A or len(payload) < 2:
            if pending is not None:
                out += START_CODE + pending
                pending = None
            out += START_CODE + payload
            continue
        fu_header = payload[1]
        if fu_header & 0x80:
            if pending is not None:
                out += START_CODE + pending
            pending = bytearray(((payload[0] & 0xE0) | (fu_header & 0x1F),))
            pending += payload[2:]
        elif pending is not None:
            pending += payload[2:]
        if fu_header & 0x40 and pending is not None:
            out += START_CODE + pending
            pending = None
    if pending is not None:
        out += START_CODE + pending
    return bytes(out)


def access_unit_has_nal(access_unit: bytes, nal_type: int) -> bool:
    return any((nalu[0] & 0x1F) == nal_type for nalu in split_annex_b(access_unit))


def build_pli(sender_ssrc: int, media_ssrc: int) -> bytes:
    return RTCP_HEADER.pack(0x80 | RTCP_FMT_PLI, RTCP_PSFB, 2) + struct.pack(
        "!II", sender_ssrc & 0xFFFFFFFF, media_ssrc & 0xFFFFFFFF
    )


MAX_NACK_ENTRIES = 8


def build_nack(
    sender_ssrc: int,
    media_ssrc: int,
    sequences: list[int] | tuple[int, ...],
) -> list[bytes]:
    seqs = sorted({seq & 0xFFFF for seq in sequences})
    packets: list[bytes] = []
    entries: list[tuple[int, int]] = []
    index = 0
    while index < len(seqs):
        pid = seqs[index]
        blp = 0
        index += 1
        while index < len(seqs) and seqs[index] - pid <= 16:
            blp |= 1 << (seqs[index] - pid - 1)
            index += 1
        entries.append((pid, blp))
        if len(entries) == MAX_NACK_ENTRIES:
            packets.append(_nack_packet(sender_ssrc, media_ssrc, entries))
            entries = []
    if entries:
        packets.append(_nack_packet(sender_ssrc, media_ssrc, entries))
    return packets


def _nack_packet(
    sender_ssrc: int,
    media_ssrc: int,
    entries: list[tuple[int, int]],
) -> bytes:
    fci = b"".join(struct.pack("!HH", pid, blp) for pid, blp in entries)
    total = 12 + len(fci)
    header = RTCP_HEADER.pack(0x80 | RTCP_FMT_NACK, RTCP_RTPFB, total // 4 - 1)
    return header + struct.pack(
        "!II", sender_ssrc & 0xFFFFFFFF, media_ssrc & 0xFFFFFFFF
    ) + fci


def build_caps(ssrc: int, caps: dict) -> bytes:
    payload = json.dumps(caps, separators=(",", ":")).encode("utf-8")
    while (12 + len(payload)) % 4:
        payload += b" "
    total = 12 + len(payload)
    header = RTCP_HEADER.pack(0x80, RTCP_APP, total // 4 - 1)
    return header + struct.pack("!I", ssrc & 0xFFFFFFFF) + RTCP_APP_NAME + payload


def parse_rtcp(data: bytes) -> list[RtcpEvent]:
    events: list[RtcpEvent] = []
    offset = 0
    while offset + 4 <= len(data):
        b0, packet_type, length = RTCP_HEADER.unpack_from(data, offset)
        if (b0 >> 6) != RTP_VERSION:
            break
        total = (length + 1) * 4
        if total < 4 or offset + total > len(data):
            break
        packet = data[offset : offset + total]
        fmt = b0 & 0x1F
        if packet_type == RTCP_APP and len(packet) >= 12 and packet[8:12] == RTCP_APP_NAME:
            try:
                caps = json.loads(packet[12:].decode("utf-8").rstrip("\x00 "))
            except (UnicodeDecodeError, json.JSONDecodeError):
                caps = None
            if isinstance(caps, dict):
                events.append(CapsEvent(caps))
        elif packet_type == RTCP_RTPFB and fmt == RTCP_FMT_NACK and len(packet) >= 16:
            sequences: list[int] = []
            for position in range(12, len(packet) - 3, 4):
                pid, blp = struct.unpack_from("!HH", packet, position)
                sequences.append(pid)
                for bit in range(16):
                    if blp & (1 << bit):
                        sequences.append((pid + bit + 1) & 0xFFFF)
            if sequences:
                events.append(NackEvent(tuple(sequences)))
        elif packet_type == RTCP_PSFB and fmt == RTCP_FMT_PLI and len(packet) >= 12:
            events.append(PliEvent())
        offset += total
    return events


def build_discovery_probe() -> bytes:
    return json.dumps(
        {"app": APP_NAME, "type": "discover", "version": 1}, separators=(",", ":")
    ).encode("utf-8")


def build_discovery_offer(name: str, media_port: int) -> bytes:
    return json.dumps(
        {
            "app": APP_NAME,
            "type": "offer",
            "version": 1,
            "name": name,
            "media_port": media_port,
        },
        separators=(",", ":"),
    ).encode("utf-8")


def parse_discovery(data: bytes) -> dict | None:
    try:
        message = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(message, dict) or message.get("app") != APP_NAME:
        return None
    return message
