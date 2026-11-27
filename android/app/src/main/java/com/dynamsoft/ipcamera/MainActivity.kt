package com.dynamsoft.ipcamera

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.os.Bundle
import android.view.TextureView
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast

class MainActivity : Activity() {
    private lateinit var previewView: TextureView
    private lateinit var ipEdit: EditText
    private lateinit var portEdit: EditText
    private lateinit var statusText: TextView
    private lateinit var startButton: Button
    private lateinit var detectButton: Button

    private var streamer: CameraStreamer? = null
    private var discovering = false
    private var generation = 0

    private val prefs by lazy { getSharedPreferences(PREFS, MODE_PRIVATE) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        setContentView(R.layout.activity_main)

        previewView = findViewById(R.id.texture_preview)
        ipEdit = findViewById(R.id.ip_edit)
        portEdit = findViewById(R.id.port_edit)
        statusText = findViewById(R.id.status_text)
        startButton = findViewById(R.id.start_button)
        detectButton = findViewById(R.id.detect_button)

        val savedIp = prefs.getString(KEY_IP, "").orEmpty()
        ipEdit.setText(savedIp)
        portEdit.setText(prefs.getInt(KEY_PORT, DEFAULT_PORT).toString())

        startButton.setOnClickListener { toggleStreaming() }
        detectButton.setOnClickListener { detectDesktop(auto = false) }

        if (savedIp.isEmpty()) {
            detectDesktop(auto = true)
        } else {
            statusText.setText(R.string.status_idle)
        }
    }

    override fun onPause() {
        super.onPause()
        if (streamer != null) {
            stopStreaming(getString(R.string.status_paused))
        }
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        streamer?.onDisplayRotationChanged()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQUEST_CAMERA) return
        if (grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED) {
            startStreaming()
        } else {
            statusText.setText(R.string.status_permission_denied)
        }
    }

    private fun toggleStreaming() {
        if (streamer != null) {
            stopStreaming(getString(R.string.status_idle))
            return
        }
        if (checkSelfPermission(Manifest.permission.CAMERA) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.CAMERA), REQUEST_CAMERA)
            return
        }
        startStreaming()
    }

    private fun startStreaming() {
        val host = ipEdit.text.toString().trim()
        val port = portEdit.text.toString().trim().toIntOrNull()
        if (!isValidIpv4(host)) {
            toast(getString(if (host.isEmpty()) R.string.error_no_ip else R.string.error_bad_ip))
            return
        }
        if (port == null || port !in 1..65535) {
            toast(getString(R.string.error_bad_port))
            return
        }
        if (!previewView.isAvailable) {
            statusText.setText(R.string.status_preview_not_ready)
            return
        }

        prefs.edit().putString(KEY_IP, host).putInt(KEY_PORT, port).apply()
        statusText.setText(R.string.status_starting)

        val sessionGeneration = ++generation
        val newStreamer = CameraStreamer(
            context = this,
            previewView = previewView,
            host = host,
            port = port,
            listener = object : CameraStreamer.Listener {
                override fun onStatus(text: String) {
                    runOnUiThread {
                        if (generation == sessionGeneration) {
                            statusText.text = text
                        }
                    }
                }

                override fun onFailure(message: String) {
                    runOnUiThread {
                        if (generation != sessionGeneration) return@runOnUiThread
                        stopStreaming(null)
                        statusText.text = message
                    }
                }
            },
        )
        streamer = newStreamer
        setStreamingUi(true)
        newStreamer.start()
    }

    private fun stopStreaming(status: String?) {
        generation++
        val current = streamer ?: return
        streamer = null
        current.stop()
        setStreamingUi(false)
        if (status != null) {
            statusText.text = status
        }
    }

    private fun setStreamingUi(streaming: Boolean) {
        startButton.setText(if (streaming) R.string.stop else R.string.start)
        ipEdit.isEnabled = !streaming
        portEdit.isEnabled = !streaming
        detectButton.isEnabled = !streaming && !discovering
    }

    private fun detectDesktop(auto: Boolean) {
        if (discovering || streamer != null) return
        discovering = true
        detectButton.isEnabled = false
        startButton.isEnabled = false
        statusText.setText(R.string.status_searching)
        Thread {
            val offers =
                runCatching { DiscoveryClient.discover() }.getOrDefault(emptyList())
            runOnUiThread {
                discovering = false
                detectButton.isEnabled = true
                startButton.isEnabled = true
                when {
                    offers.isEmpty() -> {
                        statusText.setText(R.string.status_no_desktop)
                        if (!auto) toast(getString(R.string.status_no_desktop))
                    }
                    offers.size == 1 -> applyOffer(offers[0])
                    else -> showOfferDialog(offers)
                }
            }
        }.start()
    }

    private fun applyOffer(offer: DiscoveryClient.Offer) {
        ipEdit.setText(offer.address)
        portEdit.setText(offer.mediaPort.toString())
        prefs.edit()
            .putString(KEY_IP, offer.address)
            .putInt(KEY_PORT, offer.mediaPort)
            .apply()
        statusText.text = getString(
            R.string.status_found,
            offer.name,
            "${offer.address}:${offer.mediaPort}",
        )
    }

    private fun showOfferDialog(offers: List<DiscoveryClient.Offer>) {
        val labels = offers.map {
            "${it.name}  (${it.address}:${it.mediaPort})"
        }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle(R.string.choose_desktop)
            .setItems(labels) { _, which -> applyOffer(offers[which]) }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun isValidIpv4(value: String): Boolean {
        val parts = value.split('.')
        if (parts.size != 4) return false
        return parts.all { part ->
            part.isNotEmpty() && part.length <= 3 &&
                part.all { it.isDigit() } && part.toInt() in 0..255
        }
    }

    private fun toast(message: String) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }

    companion object {
        private const val PREFS = "settings"
        private const val KEY_IP = "ip"
        private const val KEY_PORT = "port"
        private const val DEFAULT_PORT = 5004
        private const val REQUEST_CAMERA = 100
    }
}
