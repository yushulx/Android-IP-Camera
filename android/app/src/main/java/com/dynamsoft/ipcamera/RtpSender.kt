package com.dynamsoft.ipcamera

import android.os.SystemClock
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.SocketTimeoutException
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import kotlin.random.Random

/**
 * Sends H.264 access units as RTP over UDP and handles RTCP NACK/PLI from the
 * desktop. A short retransmission cache makes packet loss on Wi-Fi recoverable.
 */
class RtpSender(
    host: String,
    private val targetPort: Int,
    private val onRequestKeyframe: () -> Unit,
    private val log: (String) -> Unit,
) {
    private val address: InetAddress = InetAddress.getByName(host)
    private val socket = DatagramSocket().apply {
        soTimeout = 500
        sendBufferSize = 1 shl 20
        receiveBufferSize = 64 * 1024
    }
    val ssrc: Int = Random.nextInt()
    private var sequence: Int = Random.nextInt(0x10000)
    private val lock = Any()
    private val cache = ArrayDeque<CachedPacket>()
    @Volatile private var running = true
    private val scheduler: ScheduledExecutorService =
        Executors.newSingleThreadScheduledExecutor { runnable ->
            Thread(runnable, "caps-sender").apply { isDaemon = true }
        }
    private val receiverThread = Thread(::receiveLoop, "rtcp-receiver").apply {
        isDaemon = true
        start()
    }
    private var lastKeyframeRequest = 0L
    @Volatile private var capsProvider: (() -> ByteArray)? = null

    fun startCaps(intervalMs: Long, capsJson: () -> ByteArray) {
        capsProvider = capsJson
        scheduler.scheduleAtFixedRate(
            { sendCapsNow() }, 0, intervalMs, TimeUnit.MILLISECONDS
        )
    }

    fun sendCapsNow() {
        val provider = capsProvider ?: return
        runCatching {
            val packet = WireProtocol.buildRtcpApp(ssrc, provider())
            synchronized(lock) {
                socket.send(DatagramPacket(packet, packet.size, address, targetPort))
            }
        }
    }

    fun sendAccessUnit(nalus: List<ByteArray>, timestamp: Long) {
        if (nalus.isEmpty()) return
        synchronized(lock) {
            val (packets, nextSequence) =
                WireProtocol.packetizeAccessUnit(nalus, sequence, timestamp, ssrc)
            sequence = nextSequence
            val now = SystemClock.elapsedRealtime()
            for (packet in packets) {
                runCatching {
                    socket.send(DatagramPacket(packet, packet.size, address, targetPort))
                }
                cache.addLast(CachedPacket(now, packetSequence(packet), packet))
            }
            while (cache.size > 600 ||
                (cache.isNotEmpty() && now - cache.first().timestamp > 1000)
            ) {
                cache.removeFirst()
            }
        }
    }

    fun close() {
        if (!running) return
        running = false
        scheduler.shutdownNow()
        runCatching { socket.close() }
        receiverThread.interrupt()
    }

    private fun receiveLoop() {
        val buffer = ByteArray(2048)
        while (running) {
            try {
                val packet = DatagramPacket(buffer, buffer.size)
                socket.receive(packet)
                if (packet.address != address || packet.port != targetPort) {
                    continue
                }
                val feedback = WireProtocol.parseRtcpFeedback(
                    buffer.copyOfRange(0, packet.length)
                )
                if (feedback.nackSequences.isNotEmpty()) {
                    resend(feedback.nackSequences)
                }
                if (feedback.pictureLoss) {
                    requestKeyframe()
                }
            } catch (_: SocketTimeoutException) {
                continue
            } catch (exc: Exception) {
                if (running) {
                    log("RTCP receive error: ${exc.message}")
                } else {
                    break
                }
            }
        }
    }

    private fun resend(sequences: List<Int>) {
        val wanted = sequences.toHashSet()
        synchronized(lock) {
            for (cached in cache) {
                if (cached.sequence in wanted) {
                    runCatching {
                        socket.send(
                            DatagramPacket(cached.data, cached.data.size, address, targetPort)
                        )
                    }
                }
            }
        }
    }

    private fun requestKeyframe() {
        val now = SystemClock.elapsedRealtime()
        if (now - lastKeyframeRequest < 250) return
        lastKeyframeRequest = now
        onRequestKeyframe()
    }

    private fun packetSequence(packet: ByteArray): Int =
        ((packet[2].toInt() and 0xFF) shl 8) or (packet[3].toInt() and 0xFF)

    private class CachedPacket(
        val timestamp: Long,
        val sequence: Int,
        val data: ByteArray,
    )
}
