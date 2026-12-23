package com.mitsu.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import org.vosk.android.RecognitionListener
import org.vosk.android.SpeechService
import java.io.File

/**
 * Always-on "Hey Mitsu" listener (Vosk keyword spotting with a small
 * grammar model, fully on-device). Runs as a foreground microphone
 * service; on detection it broadcasts ACTION_WAKE and stops itself so
 * the normal voice-input flow takes over.
 */
class WakeWordService : Service() {
    private var model: Model? = null
    private var recognizer: Recognizer? = null
    private var speechService: SpeechService? = null
    private var woken = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundWithNotification()
        if (!hasMicPermission()) {
            stopSelf()
            return START_NOT_STICKY
        }
        val modelDir = modelDir(this)
        if (!File(modelDir, "conf").isDirectory) {
            Log.w(TAG, "wake-word model missing at $modelDir")
            stopSelf()
            return START_NOT_STICKY
        }
        try {
            model = Model(modelDir.absolutePath)
            val grammar = "[\"hey mitsu\", \"[unk]\"]"
            recognizer = Recognizer(model, 16000.0f, grammar)
            speechService = SpeechService(recognizer, 16000.0f)
            speechService?.startListening(object : RecognitionListener {
                override fun onPartialResult(hypothesis: String?) {
                    if (containsWakeWord(hypothesis)) wakeUp()
                }

                override fun onResult(hypothesis: String?) {
                    if (containsWakeWord(hypothesis)) wakeUp()
                }

                override fun onFinalResult(hypothesis: String?) {
                    if (containsWakeWord(hypothesis)) wakeUp()
                }

                override fun onError(e: Exception?) {
                    Log.w(TAG, "recognizer error", e)
                }

                override fun onTimeout() {}
            })
        } catch (t: Throwable) {
            Log.e(TAG, "failed to start wake-word recognizer", t)
            stopSelf()
        }
        return START_STICKY
    }

    private fun containsWakeWord(json: String?): Boolean {
        if (json.isNullOrBlank()) return false
        return try {
            val o = JSONObject(json)
            val text = (o.optString("partial").ifBlank { o.optString("text") })
                .lowercase()
            text.contains("hey mitsu") || text.contains("hey mitsi") ||
                text.contains("hey mitzu") || text.contains("a mitsu")
        } catch (_: Exception) {
            json.lowercase().contains("mitsu")
        }
    }

    private fun wakeUp() {
        if (woken) return
        woken = true
        try { speechService?.stop() } catch (_: Exception) {}
        val intent = Intent(ACTION_WAKE).setPackage(packageName)
        sendBroadcast(intent)
        stopSelf()
    }

    override fun onDestroy() {
        try { speechService?.stop() } catch (_: Exception) {}
        try { speechService?.shutdown() } catch (_: Exception) {}
        try { recognizer?.close() } catch (_: Exception) {}
        try { model?.close() } catch (_: Exception) {}
        speechService = null
        recognizer = null
        model = null
        super.onDestroy()
    }

    private fun hasMicPermission(): Boolean =
        checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED

    private fun startForegroundWithNotification() {
        val channelId = "wakeword"
        val nm = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                channelId, "Wake word listening", NotificationManager.IMPORTANCE_LOW
            )
            nm.createNotificationChannel(channel)
        }
        val notification: Notification = NotificationCompat.Builder(this, channelId)
            .setContentTitle("Mitsu is listening for “Hey Mitsu”")
            .setContentText("Say the wake word to talk. Tap to open Mitsu.")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIF_ID, notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            )
        } else {
            startForeground(NOTIF_ID, notification)
        }
    }

    companion object {
        const val ACTION_WAKE = "com.mitsu.app.WAKE_WORD"
        private const val TAG = "WakeWord"
        private const val NOTIF_ID = 41

        fun modelDir(ctx: Context): File = File(ctx.filesDir, "vosk-model")

        fun isModelReady(ctx: Context): Boolean =
            File(modelDir(ctx), "conf").isDirectory

        fun isRunning(ctx: Context): Boolean {
            val nm = ctx.getSystemService(Context.ACTIVITY_SERVICE) as android.app.ActivityManager
            @Suppress("DEPRECATION")
            return nm.getRunningServices(Int.MAX_VALUE).any {
                it.service.className == WakeWordService::class.java.name
            }
        }
    }
}
