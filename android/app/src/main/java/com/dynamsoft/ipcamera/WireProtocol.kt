package com.dynamsoft.ipcamera

import java.nio.ByteBuffer
import java.nio.ByteOrder

/** RTP/RTCP helpers; mirrors desktop/ipcam_monitor/protocol.py. */
object WireProtocol {
    const val RTP_PAYLOAD_TYPE = 96
    const val MAX_RTP_PAYLOAD = 1200
    const val NAL_SPS = 7
    const val NAL_PPS = 8
    private const val NAL_FU_A = 28

    fun splitAnnexB(data: ByteArray): List<ByteArray> {
        val starts = ArrayList<IntArray>()
        var i = 0
        while (i + 3 <= data.size) {
            if (data[i] == 0.toByte() && data[i + 1] == 0.toByte()) {
                if (data[i + 2] == 1.toByte()) {
                    starts.add(intArrayOf(i, 3))
                    i += 3
                    continue
                }
                if (i + 4 <= data.size && data[i + 2] == 0.toByte() && data[i + 3] == 1.toByte()) {
                    starts.add(intArrayOf(i, 4))
                    i += 4
                    continue
                }
            }
            i++
        }
        val nalus = ArrayList<ByteArray>(starts.size)
        for (index in starts.indices) {
            val begin = starts[index][0] + starts[index][1]
            val end = if (index + 1 < starts.size) starts[index + 1][0] else data.size
            if (end > begin) {
                nalus.add(data.copyOfRange(begin, end))
            }
        }
        return nalus
    }

    fun buildRtpPacket(
        marker: Boolean,
        sequence: Int,
        timestamp: Long,
        ssrc: Int,
        payload: ByteArray,
    ): ByteArray {
        val buffer = ByteBuffer.allocate(12 + payload.size).order(ByteOrder.BIG_ENDIAN)
        buffer.put(0x80.toByte())
        buffer.put((((if (marker) 0x80 else 0) or RTP_PAYLOAD_TYPE)).toByte())
        buffer.putShort(sequence.toShort())
        buffer.putInt(timestamp.toInt())
        buffer.putInt(ssrc)
        buffer.put(payload)
        return buffer.array()
    }

    fun packetizeAccessUnit(
        nalus: List<ByteArray>,
        sequence: Int,
        timestamp: Long,
        ssrc: Int,
    ): Pair<List<ByteArray>, Int> {
        val packets = ArrayList<ByteArray>()
        var seq = sequence
        for (nalu in nalus) {
            if (nalu.isEmpty()) continue
            if (nalu.size <= MAX_RTP_PAYLOAD) {
                packets.add(buildRtpPacket(false, seq, timestamp, ssrc, nalu))
                seq = (seq + 1) and 0xFFFF
                continue
            }
            val nri = nalu[0].toInt() and 0xE0
            val nalType = nalu[0].toInt() and 0x1F
            val body = nalu.copyOfRange(1, nalu.size)
            val chunkSize = MAX_RTP_PAYLOAD - 2
            var offset = 0
            while (offset < body.size) {
                val end = minOf(offset + chunkSize, body.size)
                val chunk = body.copyOfRange(offset, end)
                val fuHeader =
                    (if (offset == 0) 0x80 else 0) or
                        (if (end >= body.size) 0x40 else 0) or
                        nalType
                val payload = ByteArray(2 + chunk.size)
                payload[0] = (nri or NAL_FU_A).toByte()
                payload[1] = fuHeader.toByte()
                System.arraycopy(chunk, 0, payload, 2, chunk.size)
                packets.add(buildRtpPacket(false, seq, timestamp, ssrc, payload))
                seq = (seq + 1) and 0xFFFF
                offset = end
            }
        }
        if (packets.isNotEmpty()) {
            val last = packets[packets.size - 1]
            last[1] = (last[1].toInt() or 0x80).toByte()
        }
        return packets to seq
    }

    fun buildRtcpApp(ssrc: Int, json: ByteArray): ByteArray {
        var payload = json
        while ((12 + payload.size) % 4 != 0) {
            payload += ' '.code.toByte()
        }
        val total = 12 + payload.size
        val buffer = ByteBuffer.allocate(total).order(ByteOrder.BIG_ENDIAN)
        buffer.put(0x80.toByte())
        buffer.put(204.toByte())
        buffer.putShort((total / 4 - 1).toShort())
        buffer.putInt(ssrc)
        buffer.put("IPCV".toByteArray(Charsets.US_ASCII))
        buffer.put(payload)
        return buffer.array()
    }

    fun parseRtcpFeedback(data: ByteArray): RtcpFeedback {
        val nack = ArrayList<Int>()
        var pictureLoss = false
        var offset = 0
        while (offset + 4 <= data.size) {
            val b0 = data[offset].toInt() and 0xFF
            val packetType = data[offset + 1].toInt() and 0xFF
            val length = ((data[offset + 2].toInt() and 0xFF) shl 8) or
                (data[offset + 3].toInt() and 0xFF)
            val total = (length + 1) * 4
            if (total < 4 || offset + total > data.size) break
            val fmt = b0 and 0x1F
            if (packetType == 205 && fmt == 1 && total >= 16) {
                var position = offset + 12
                while (position + 4 <= offset + total) {
                    val pid = ((data[position].toInt() and 0xFF) shl 8) or
                        (data[position + 1].toInt() and 0xFF)
                    val blp = ((data[position + 2].toInt() and 0xFF) shl 8) or
                        (data[position + 3].toInt() and 0xFF)
                    nack.add(pid)
                    for (bit in 0 until 16) {
                        if (blp and (1 shl bit) != 0) {
                            nack.add((pid + bit + 1) and 0xFFFF)
                        }
                    }
                    position += 4
                }
            } else if (packetType == 206 && fmt == 1 && total >= 12) {
                pictureLoss = true
            }
            offset += total
        }
        return RtcpFeedback(nack, pictureLoss)
    }
}

data class RtcpFeedback(
    val nackSequences: List<Int>,
    val pictureLoss: Boolean,
)
