package com.dynamsoft.ipcamera

import android.app.Activity
import android.content.Context
import android.graphics.Matrix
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
import android.view.Surface
import android.view.TextureView
import android.view.View
import org.json.JSONObject
import kotlin.math.abs

/**
 * Wires Camera2 (preview + encoder surface) to the H.264 encoder and RTP
 * sender. One instance handles one streaming session.
 *
 * Orientation: the camera sensor is mounted sideways, so the encoder stream is
 * always in sensor orientation; [currentRotation] is sent to the desktop, which
 * rotates the decoded frames. The preview is different: several HALs (MTK in
 * particular) already rotate the preview buffers so that they are upright in
 * the display orientation that was active when the session was configured. That
 * shows up as a transposed transform matrix on the SurfaceTexture. The preview
 * therefore must not be rotated again - it only has to be fitted into the view
 * with the right aspect ratio, plus a correction when the display rotates after
 * the session was configured.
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

    /** Display rotation that was active when the capture session started. */
    @Volatile
    private var sessionDisplayRotation = 0

    /** Rotation the camera already applied to the preview buffers. */
    @Volatile
    private var previewBufferRotation = 0

    /** Rotation that makes the encoded stream upright on the current display. */
    @Volatile
    private var currentRotation = 0

    @Volatile
    private var running = false

    private val previewLayoutListener = View.OnLayoutChangeListener {
            _, left, top, right, bottom, oldLeft, oldTop, oldRight, oldBottom ->
        val sizeChanged = right - left != oldRight - oldLeft ||
            bottom - top != oldBottom - oldTop
        if (sizeChanged) {
            applyPreviewTransform()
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
            sessionDisplayRotation = displayRotationDegrees()
            currentRotation = computeRotation()
            previewBufferRotation = expectedBufferRotation()
            Log.i(
                "CameraStreamer",
                "sensor=$sensorOrientation display=$sessionDisplayRotation " +
                    "rotation=$currentRotation bufferRotation=$previewBufferRotation " +
                    "size=${size.width}x${size.height}",
            )

            val texture = previewView.surfaceTexture
                ?: throw IllegalStateException("Camera preview is not ready")
            texture.setDefaultBufferSize(size.width, size.height)
            previewSurface = Surface(texture)
            previewView.addOnLayoutChangeListener(previewLayoutListener)
            applyPreviewTransform()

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
                        // The buffer transform is only readable once frames flow.
                        previewView.postDelayed(
                            { refreshPreviewRotation() }, BUFFER_ROTATION_PROBE_MS
                        )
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
        previewView.removeOnLayoutChangeListener(previewLayoutListener)
        // Keep the last preview transform: the frozen frame keeps the geometry
        // it had while streaming instead of snapping back to a stretched one.
        previewSurface?.release()
        previewSurface = null
        cameraThread.quitSafely()
    }

    fun onDisplayRotationChanged() {
        if (!running) return
        val rotation = computeRotation()
        if (rotation == currentRotation) {
            applyPreviewTransform()
            return
        }
        currentRotation = rotation
        Log.i("CameraStreamer", "display rotated, stream rotation=$rotation")
        applyPreviewTransform()
        sender?.sendCapsNow()
    }

    /** Re-reads the transform the camera applied to the preview buffers. */
    private fun refreshPreviewRotation() {
        val texture = previewView.surfaceTexture ?: return
        val values = FloatArray(16)
        texture.getTransformMatrix(values)
        val transposed = abs(values[0]) < 0.5f && abs(values[5]) < 0.5f
        val rotation = when {
            transposed -> expectedBufferRotation()
            abs(values[0]) > 0.5f && abs(values[5]) > 0.5f -> 0
            else -> expectedBufferRotation()
        }
        Log.i(
            "CameraStreamer",
            "buffer transform=" + values.joinToString(",") +
                " transposed=$transposed bufferRotation=$rotation",
        )
        if (rotation != previewBufferRotation) {
            previewBufferRotation = rotation
            applyPreviewTransform()
        }
    }

    /**
     * Rotation the camera is expected to apply to preview buffers: HALs that
     * rotate the preview make it upright for the display orientation that was
     * active when the session was configured.
     */
    private fun expectedBufferRotation(): Int {
        return (sensorOrientation - sessionDisplayRotation + 360) % 360
    }

    /**
     * Fits the preview into the view without touching the view's layout size
     * (a TextureView reports its own dimensions to the SurfaceTexture it owns,
     * so resizing it would change the camera stream size). The matrix cancels
     * the stretch that TextureView applies when the buffer aspect ratio differs
     * from the view, rotates the picture by whatever the camera did not rotate
     * already, and letterboxes it inside the view.
     */
    private fun applyPreviewTransform() {
        previewView.post {
            val size = previewSize ?: return@post
            val viewWidth = previewView.width
            val viewHeight = previewView.height
            if (viewWidth <= 0 || viewHeight <= 0) return@post
            val bufferRotation = previewBufferRotation
            val bufferQuarterTurn = bufferRotation == 90 || bufferRotation == 270
            // Size of the picture as it arrives in the view coordinate space.
            val contentWidth = if (bufferQuarterTurn) size.height else size.width
            val contentHeight = if (bufferQuarterTurn) size.width else size.height
            val rotation = (currentRotation - bufferRotation + 360) % 360
            val rotatedQuarterTurn = rotation == 90 || rotation == 270
            val displayWidth = if (rotatedQuarterTurn) contentHeight else contentWidth
            val displayHeight = if (rotatedQuarterTurn) contentWidth else contentHeight
            val scale = minOf(
                viewWidth.toFloat() / displayWidth,
                viewHeight.toFloat() / displayHeight,
            )
            val centerX = viewWidth / 2f
            val centerY = viewHeight / 2f
            val matrix = Matrix()
            matrix.postScale(
                scale * contentWidth / viewWidth,
                scale * contentHeight / viewHeight,
                centerX,
                centerY,
            )
            matrix.postRotate(rotation.toFloat(), centerX, centerY)
            previewView.setTransform(matrix)
            previewView.rotation = 0f
        }
    }

    private fun createSession(
        camera: CameraDevice,
        inputSurface: Surface,
        characteristics: CameraCharacteristics,
    ) {
        val preview = previewSurface
            ?: throw IllegalStateException("Preview surface is not available")
        // A TextureView reports its own size to the SurfaceTexture it owns, so
        // re-assert the stream size right before the camera reads it.
        previewSize?.let {
            previewView.surfaceTexture?.setDefaultBufferSize(it.width, it.height)
        }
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
                            CameraMetadata.CONTROL_AF_MODE_CONTINUOUS_VIDEO,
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

    private fun computeRotation(): Int {
        return (sensorOrientation - displayRotationDegrees() + 360) % 360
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
        private const val BUFFER_ROTATION_PROBE_MS = 400L
        private val PREFERRED_SIZES = listOf(1280 to 720, 960 to 540, 640 to 480)
    }
}
