package com.dynamsoft.ipcamera

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.view.Surface
import java.nio.ByteBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Hardware H.264 encoder fed directly from a Camera2 output surface.
 * Encoded access units are forwarded to [RtpSender].
 */
class H264Encoder(
    private val width: Int,
    private val height: Int,
    private val bitRate: Int,
    private val frameRate: Int,
    private val sender: RtpSender,
    private val onError: (String) -> Unit,
) {
    private val thread = HandlerThread("h264-encoder").apply { start() }
    private val handler = Handler(thread.looper)
    private var codec: MediaCodec? = null
    private var sps: ByteArray? = null
    private var pps: ByteArray? = null

    fun start(): Surface {
        val format = MediaFormat.createVideoFormat(
            MediaFormat.MIMETYPE_VIDEO_AVC, width, height
        )
        format.setInteger(
            MediaFormat.KEY_COLOR_FORMAT,
            MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface,
        )
        format.setInteger(MediaFormat.KEY_BIT_RATE, bitRate)
        format.setInteger(MediaFormat.KEY_FRAME_RATE, frameRate)
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
        runCatching {
            format.setInteger(
                MediaFormat.KEY_PROFILE,
                MediaCodecInfo.CodecProfileLevel.AVCProfileBaseline,
            )
        }

        val encoder = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        encoder.setCallback(object : MediaCodec.Callback() {
            override fun onInputBufferAvailable(codec: MediaCodec, index: Int) {
                // Surface input: the codec pulls frames from the input surface.
            }

            override fun onOutputBufferAvailable(
                codec: MediaCodec,
                index: Int,
                info: MediaCodec.BufferInfo,
            ) {
                try {
                    handleOutput(codec, index, info)
                } catch (exc: Exception) {
                    onError("Encoder output failed: ${exc.message}")
                } finally {
                    runCatching { codec.releaseOutputBuffer(index, false) }
                }
            }

            override fun onError(codec: MediaCodec, exc: MediaCodec.CodecException) {
                onError("Encoder error: ${exc.message}")
            }

            override fun onOutputFormatChanged(codec: MediaCodec, format: MediaFormat) {
                readCodecConfig(format)
            }
        }, handler)

        encoder.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        val surface = encoder.createInputSurface()
        encoder.start()
        codec = encoder
        return surface
    }

    fun requestSyncFrame() {
        handler.post {
            runCatching {
                codec?.setParameters(
                    Bundle().apply {
                        putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
                    }
                )
            }
        }
    }

    fun stop() {
        val latch = CountDownLatch(1)
        handler.post {
            runCatching { codec?.stop() }
            runCatching { codec?.release() }
            codec = null
            latch.countDown()
        }
        runCatching { latch.await(1, TimeUnit.SECONDS) }
        thread.quitSafely()
    }

    private fun readCodecConfig(format: MediaFormat) {
        for (key in listOf("csd-0", "csd-1")) {
            val data = readBytes(format.getByteBuffer(key)) ?: continue
            val nalus = WireProtocol.splitAnnexB(data)
            if (nalus.isEmpty()) {
                val type = if (data.isNotEmpty()) data[0].toInt() and 0x1F else -1
                if (type == WireProtocol.NAL_SPS) sps = data
                if (type == WireProtocol.NAL_PPS) pps = data
                continue
            }
            for (nalu in nalus) {
                when (nalu[0].toInt() and 0x1F) {
                    WireProtocol.NAL_SPS -> sps = nalu
                    WireProtocol.NAL_PPS -> pps = nalu
                }
            }
        }
    }

    private fun handleOutput(
        codec: MediaCodec,
        index: Int,
        info: MediaCodec.BufferInfo,
    ) {
        if (info.size <= 0) return
        val buffer = codec.getOutputBuffer(index) ?: return
        buffer.position(info.offset)
        buffer.limit(info.offset + info.size)
        val data = ByteArray(info.size)
        buffer.get(data)

        if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) {
            // Fallback for encoders that only expose SPS/PPS in a config buffer.
            for (nalu in WireProtocol.splitAnnexB(data)) {
                when (nalu[0].toInt() and 0x1F) {
                    WireProtocol.NAL_SPS -> sps = nalu
                    WireProtocol.NAL_PPS -> pps = nalu
                }
            }
            return
        }

        var nalus = WireProtocol.splitAnnexB(data)
        if (nalus.isEmpty()) return
        val hasIdr = nalus.any { (it[0].toInt() and 0x1F) == 5 }
        if (hasIdr && (nalus[0][0].toInt() and 0x1F) != WireProtocol.NAL_SPS) {
            // Late joiners and loss recovery need SPS/PPS in front of every IDR.
            val config = ArrayList<ByteArray>(2)
            sps?.let { config.add(it) }
            pps?.let { config.add(it) }
            if (config.isNotEmpty()) {
                nalus = config + nalus
            }
        }
        val timestamp = (info.presentationTimeUs * 90 / 1000) and 0xFFFFFFFFL
        sender.sendAccessUnit(nalus, timestamp)
    }

    private fun readBytes(buffer: ByteBuffer?): ByteArray? {
        if (buffer == null) return null
        val duplicate = buffer.duplicate()
        val data = ByteArray(duplicate.remaining())
        duplicate.get(data)
        return data
    }
}
