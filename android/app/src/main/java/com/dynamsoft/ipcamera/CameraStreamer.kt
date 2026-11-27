package com.dynamsoft.ipcamera

import android.app.Activity
import android.content.Context
import android.graphics.SurfaceTexture
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CameraMetadata
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.params.StreamConfigurationMap
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.util.Log
import android.util.Range
import android.util.Size
import android.view.Gravity
import android.view.Surface
import android.view.TextureView
import android.view.View
import android.widget.FrameLayout
import org.json.JSONObject

/**
 * Wires Camera2 (preview + encoder surface) to the H.264 encoder and RTP
 * sender. One instance handles one streaming session.
 */
class CameraStreamer(
    private val context: Context,
    private val previewView: TextureView,
    private val host: String,
    private val port: Int,
    private val listener: Listener,
) {
    interface Listener {
        fun onStatus(text: String)
        fun onFailure(message: String)
    }

    private val cameraThread = HandlerThread("camera2").apply { start() }
    private val cameraHandler = Handler(cameraThread.looper)
    private val manager =
        context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
    private var device: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var encoder: H264Encoder? = null
    private var sender: RtpSender? = null
    private var previewSurface: Surface? = null
    private var previewSize: Size? = null
    private var sensorOrientation = 0

    @Volatile
    private var currentRotation = 0

    @Volatile
    private var running = false

    private val parentLayoutListener = View.OnLayoutChangeListener {
            _, left, top, right, bottom, oldLeft, oldTop, oldRight, oldBottom ->
        val sizeChanged = right - left != oldRight - oldLeft ||
            bottom - top != oldBottom - oldTop
        if (running && sizeChanged) {
            applyPreviewLayout()
        }
    }

    fun start() {
        if (running) return
        running = true
        try {
            val cameraId = findBackCamera()
                ?: throw IllegalStateException("No back camera found")
            val characteristics = manager.getCameraCharacteristics(cameraId)
            val map = characteristics
                .get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                ?: throw IllegalStateException("Camera has no stream configuration")
            val size = chooseSize(map)
            previewSize = size
            sensorOrientation = characteristics
                .get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 0
            currentRotation =
                (sensorOrientation - displayRotationDegrees() + 360) % 360
            Log.i(
                "CameraStreamer",
                "sensor=$sensorOrientation display=${displayRotationDegrees()} " +
                    "rotation=$currentRotation",
            )

            val texture = previewView.surfaceTexture
                ?: throw IllegalStateException("Camera preview is not ready")
            texture.setDefaultBufferSize(size.width, size.height)
            val transformValues = FloatArray(16)
            texture.getTransformMatrix(transformValues)
            Log.i(
                "CameraStreamer",
                "texture transform=" + transformValues.joinToString(","),
            )
            previewSurface = Surface(texture)
            (previewView.parent as? View)?.addOnLayoutChangeListener(parentLayoutListener)
            applyPreviewLayout()

            val rtpSender = RtpSender(
                host = host,
                targetPort = port,
                onRequestKeyframe = { encoder?.requestSyncFrame() },
                log = listener::onStatus,
            )
            sender = rtpSender
            val h264 = H264Encoder(
                width = size.width,
                height = size.height,
                bitRate = BITRATE,
                frameRate = FRAME_RATE,
                sender = rtpSender,
                onError = listener::onFailure,
            )
            encoder = h264
            val inputSurface = h264.start()
            val capsJson: () -> ByteArray = {
                JSONObject()
                    .put("app", "ipcam")
                    .put("name", Build.MODEL)
                    .put("width", size.width)
                    .put("height", size.height)
                    .put("rotation", currentRotation)
                    .put("fps", FRAME_RATE)
                    .toString()
                    .toByteArray()
            }
            rtpSender.startCaps(1000, capsJson)

            manager.openCamera(cameraId, object : CameraDevice.StateCallback() {
                override fun onOpened(camera: CameraDevice) {
                    if (!running) {
                        camera.close()
                        return
                    }
                    device = camera
                    try {
                        createSession(camera, inputSurface, characteristics)
                        listener.onStatus(
                            "Streaming to $host:$port (${size.width}x${size.height})"
                        )
                    } catch (exc: Exception) {
                        listener.onFailure(
                            "Failed to configure the camera: ${exc.message}"
                        )
                    }
                }

                override fun onDisconnected(camera: CameraDevice) {
                    camera.close()
                    listener.onFailure("Camera disconnected")
                }

                override fun onError(camera: CameraDevice, error: Int) {
                    camera.close()
                    listener.onFailure("Camera error: $error")
                }
            }, cameraHandler)
        } catch (exc: Exception) {
            android.util.Log.e("CameraStreamer", "Failed to start streaming", exc)
            listener.onFailure("Failed to start streaming: ${exc.message}")
            stop()
        }
    }

    fun stop() {
        if (!running) return
        running = false
        runCatching { session?.stopRepeating() }
        runCatching { session?.close() }
        session = null
        runCatching { device?.close() }
        device = null
        encoder?.stop()
        encoder = null
        sender?.close()
        sender = null
        (previewView.parent as? View)?.removeOnLayoutChangeListener(parentLayoutListener)
        previewSurface?.release()
        previewSurface = null
        cameraThread.quitSafely()
    }

    fun onDisplayRotationChanged() {
        if (!running) return
        val rotation = (sensorOrientation - displayRotationDegrees() + 360) % 360
        if (rotation == currentRotation) return
        currentRotation = rotation
        applyPreviewLayout()
        sender?.sendCapsNow()
    }

    private fun applyPreviewLayout() {
        previewView.post {
            val size = previewSize ?: return@post
            val parent = previewView.parent as? View ?: return@post
            val parentWidth = parent.width
            val parentHeight = parent.height
            if (parentWidth == 0 || parentHeight == 0) return@post
            val rotation = currentRotation
            val aspect = size.width.toFloat() / size.height.toFloat()
            val viewWidth: Int
            val viewHeight: Int
            if (rotation == 0 || rotation == 180) {
                viewWidth = minOf(parentWidth, (parentHeight * aspect).toInt())
                viewHeight = (viewWidth / aspect).toInt()
            } else {
                viewHeight = minOf(parentWidth, (parentHeight / aspect).toInt())
                viewWidth = (viewHeight * aspect).toInt()
            }
            val params = previewView.layoutParams
            if (params is FrameLayout.LayoutParams) {
                if (params.width != viewWidth || params.height != viewHeight ||
                    params.gravity != Gravity.CENTER
                ) {
                    params.width = viewWidth
                    params.height = viewHeight
                    params.gravity = Gravity.CENTER
                    previewView.layoutParams = params
                }
            } else {
                previewView.layoutParams =
                    FrameLayout.LayoutParams(viewWidth, viewHeight, Gravity.CENTER)
            }
            previewView.rotation = rotation.toFloat()
        }
    }

    private fun createSession(
        camera: CameraDevice,
        inputSurface: Surface,
        characteristics: CameraCharacteristics,
    ) {
        val preview = previewSurface
            ?: throw IllegalStateException("Preview surface is not available")
        val surfaces = listOf(preview, inputSurface)
        camera.createCaptureSession(
            surfaces,
            object : CameraCaptureSession.StateCallback() {
                override fun onConfigured(captureSession: CameraCaptureSession) {
                    if (!running) {
                        captureSession.close()
                        return
                    }
                    session = captureSession
                    val builder =
                        camera.createCaptureRequest(CameraDevice.TEMPLATE_RECORD)
                    for (surface in surfaces) {
                        builder.addTarget(surface)
                    }
                    builder.set(
                        CaptureRequest.CONTROL_MODE,
                        CaptureRequest.CONTROL_MODE_AUTO,
                    )
                    val afModes = characteristics.get(
                        CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES
                    )
                    if (afModes?.contains(
                            CameraMetadata.CONTROL_AF_MODE_CONTINUOUS_VIDEO
                        ) == true
                    ) {
                        builder.set(
                            CaptureRequest.CONTROL_AF_MODE,
                            CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO,
                        )
                    }
                    selectFpsRange(characteristics)?.let {
                        builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, it)
                    }
                    try {
                        captureSession.setRepeatingRequest(
                            builder.build(), null, cameraHandler
                        )
                    } catch (exc: Exception) {
                        listener.onFailure("Camera preview failed: ${exc.message}")
                    }
                }

                override fun onConfigureFailed(captureSession: CameraCaptureSession) {
                    listener.onFailure("Camera session configuration failed")
                }
            },
            cameraHandler,
        )
    }

    private fun findBackCamera(): String? {
        val ids = manager.cameraIdList
        for (id in ids) {
            val facing = manager.getCameraCharacteristics(id)
                .get(CameraCharacteristics.LENS_FACING)
            if (facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id
            }
        }
        return ids.firstOrNull()
    }

    private fun chooseSize(map: StreamConfigurationMap): Size {
        val sizes = map.getOutputSizes(SurfaceTexture::class.java)?.toList()
        if (sizes.isNullOrEmpty()) {
            throw IllegalStateException("Camera has no preview sizes")
        }
        for ((width, height) in PREFERRED_SIZES) {
            sizes.firstOrNull { it.width == width && it.height == height }?.let {
                return it
            }
        }
        return sizes.minByOrNull {
            kotlin.math.abs(it.width - 1280) + kotlin.math.abs(it.height - 720)
        } ?: sizes[0]
    }

    private fun selectFpsRange(
        characteristics: CameraCharacteristics
    ): Range<Int>? {
        val ranges = characteristics.get(
            CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES
        ) ?: return null
        return ranges.firstOrNull { it.lower == FRAME_RATE && it.upper == FRAME_RATE }
            ?: ranges.firstOrNull { it.upper == FRAME_RATE }
            ?: ranges.maxByOrNull { it.upper }
    }

    private fun displayRotationDegrees(): Int {
        val activity = context as? Activity ?: return 0
        val rotation = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            activity.display?.rotation ?: Surface.ROTATION_0
        } else {
            @Suppress("DEPRECATION")
            activity.windowManager.defaultDisplay.rotation
        }
        return when (rotation) {
            Surface.ROTATION_90 -> 90
            Surface.ROTATION_180 -> 180
            Surface.ROTATION_270 -> 270
            else -> 0
        }
    }

    companion object {
        private const val BITRATE = 2_500_000
        private const val FRAME_RATE = 30
        private val PREFERRED_SIZES = listOf(1280 to 720, 960 to 540, 640 to 480)
    }
}
