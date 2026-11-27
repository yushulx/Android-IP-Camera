package com.dynamsoft.ipcamera

import android.os.SystemClock
import org.json.JSONObject
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.NetworkInterface
import java.net.SocketTimeoutException

/**
 * Finds desktop monitors on the LAN by broadcasting a JSON probe to UDP 5005.
 * Falls back to manual IP entry when the network blocks broadcast traffic.
 */
object DiscoveryClient {
    data class Offer(val name: String, val address: String, val mediaPort: Int)

    fun discover(
        timeoutMs: Long = 1500,
        discoveryPort: Int = 5005,
    ): List<Offer> {
        val results = LinkedHashMap<String, Offer>()
        var socket: DatagramSocket? = null
        try {
            val udp = DatagramSocket().apply {
                broadcast = true
                soTimeout = 150
            }
            socket = udp
            val probe = JSONObject()
                .put("app", "ipcam")
                .put("type", "discover")
                .put("version", 1)
                .toString()
                .toByteArray(Charsets.UTF_8)
            val targets = broadcastTargets()
            for (round in 0 until 2) {
                for (target in targets) {
                    try {
                        udp.send(DatagramPacket(probe, probe.size, target, discoveryPort))
                    } catch (_: IOException) {
                    }
                }
                Thread.sleep(120)
            }
            val deadline = SystemClock.elapsedRealtime() + timeoutMs
            val buffer = ByteArray(2048)
            while (SystemClock.elapsedRealtime() < deadline) {
                try {
                    val packet = DatagramPacket(buffer, buffer.size)
                    udp.receive(packet)
                    val text = String(buffer, 0, packet.length, Charsets.UTF_8)
                    val json = JSONObject(text)
                    if (json.optString("app") != "ipcam" ||
                        json.optString("type") != "offer"
                    ) {
                        continue
                    }
                    val mediaPort = json.optInt("media_port", 5004)
                    if (mediaPort !in 1..65535) continue
                    val address = packet.address?.hostAddress ?: continue
                    results["$address:$mediaPort"] = Offer(
                        json.optString("name", address),
                        address,
                        mediaPort,
                    )
                } catch (_: SocketTimeoutException) {
                } catch (_: Exception) {
                }
            }
        } catch (_: Exception) {
        } finally {
            socket?.close()
        }
        return results.values.toList()
    }

    private fun broadcastTargets(): List<InetAddress> {
        val targets = LinkedHashSet<InetAddress>()
        try {
            targets.add(InetAddress.getByName("255.255.255.255"))
            val interfaces = NetworkInterface.getNetworkInterfaces()
                ?: return targets.toList()
            for (networkInterface in java.util.Collections.list(interfaces)) {
                if (!networkInterface.isUp || networkInterface.isLoopback) continue
                for (interfaceAddress in networkInterface.interfaceAddresses) {
                    interfaceAddress.broadcast?.let { targets.add(it) }
                }
            }
        } catch (_: Exception) {
        }
        return targets.toList()
    }
}
