# IP Camera Wire Protocol

Version 2. Both the Android app (`android/`) and the desktop monitor
(`desktop/ipcam_monitor/`) implement this specification.

## Roles and ports

| Channel | Transport | Default port | Direction |
| --- | --- | --- | --- |
| Media (RTP) | UDP | 5004 (configurable) | phone → desktop |
| Feedback (RTCP) | UDP | same socket as media | desktop → phone |
| Discovery | UDP broadcast/unicast | 5005 (fixed) | phone ↔ desktop |

The desktop binds `0.0.0.0:5004` and `0.0.0.0:5005`. Multiple phones may send
to the same media port; sessions are keyed by the phone's source IP address.
RTCP feedback is sent back to the source address/port of the media flow.

There is no authentication or encryption. Use this only on a trusted local
network.

## Discovery

The phone broadcasts a UTF-8 JSON datagram to `255.255.255.255:5005` and to the
broadcast address of every non-loopback interface:

```json
{"app":"ipcam","type":"discover","version":1}
```

Every desktop monitor answers with a unicast datagram:

```json
{"app":"ipcam","type":"offer","version":1,"name":"DESKTOP-1","media_port":5004}
```

The phone collects offers for 1.5 s. A single offer is applied automatically;
multiple offers are presented to the user. Discovery can fail on networks with
AP isolation or a restrictive firewall; the phone always allows manual IP/port
entry.

## Media: RTP / H.264

Standard RTP (RFC 3550) header, 12 bytes, no CSRC/extension/padding:

```
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|V=2|P|X|  CC   |M|     PT      |       sequence number         |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                           timestamp                           |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|           synchronization source (SSRC) identifier            |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

- Payload type: 96.
- Timestamp: 90 kHz clock, taken from the encoder presentation timestamp.
- Marker bit: set on the last RTP packet of an access unit.
- Max RTP payload: 1200 bytes, so datagrams fit in a 1500-byte MTU.

H.264 payload formats (RFC 6184):

- Single NAL unit packet for NAL units up to 1200 bytes.
- FU-A fragmentation for larger NAL units (indicator + FU header).
- No STAP-A and no interleaving.

The encoder uses Baseline profile, no B-frames, a 1 s keyframe interval, and
`PARAMETER_KEY_REQUEST_SYNC_FRAME` for on-demand IDRs. SPS and PPS are sent in
front of every IDR access unit so late joiners and loss recovery always work.
One access unit is emitted per encoded frame; all NAL units of the access unit
share the RTP timestamp and are sent in decoder order.

Rotation: the phone does not rotate encoded frames. It reports the clockwise
rotation (0/90/180/270) that the desktop must apply for an upright picture in
the RTCP APP caps message below.

## Feedback: RTCP subset

RTCP packets use the standard 4-byte header (version 2, length in 32-bit words
minus one) and are sent on the media socket.

### Generic NACK (PT 205, FMT 1)

Sent by the desktop when RTP sequence gaps are detected. FCI entries are
`PID` (16 bit) plus `BLP` (16-bit bitmask for the following 16 packets). The
phone retransmits matching datagrams from a 1 s / 600-packet cache. At most
three NACK rounds are sent per missing packet; afterwards the frame is dropped
and a PLI is sent.

### PLI (PT 206, FMT 1)

Requests an immediate IDR frame. The phone issues
`MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME` and prepends SPS/PPS. PLI
requests are throttled to one per 250–300 ms on both ends.

### APP caps (PT 204, subtype 0, name `IPCV`)

Sent by the phone immediately after start and every second. The payload is
UTF-8 JSON padded with spaces to a 32-bit boundary:

```json
{"app":"ipcam","name":"Pixel 8","width":1280,"height":720,"rotation":90,"fps":30}
```

The desktop uses `name` as the tile title and `rotation` for display. If the
SSRC changes (phone app restarted), the desktop resets its decoder and
requests a keyframe.

## Receiver behavior (desktop)

- RTP sequence numbers are extended to 64-bit to handle 16-bit wrap-around.
- Packets are reassembled into access units keyed by RTP timestamp.
- A frame that stays incomplete for 150 ms is dropped; the receiver then waits
  for the next IDR and sends a PLI.
- Frames are decoded only in increasing timestamp order; late frames are
  discarded. Frames are dropped (not queued) to keep latency flat.
- The most recent decoded RGB frame is stored per camera; the UI pulls it at
  its own pace (30 Hz timer), so slow rendering never accumulates delay.

## Sender behavior (phone)

- Camera2 feeds two surfaces: preview and MediaCodec input.
- MediaCodec (hardware AVC encoder) emits one access unit per output buffer.
- Access units are packetized and sent with a short retransmission cache.
- Incoming RTCP is parsed on a dedicated thread. NACK triggers retransmission;
  PLI triggers an IDR request.
- Streaming stops when the app goes to the background.
