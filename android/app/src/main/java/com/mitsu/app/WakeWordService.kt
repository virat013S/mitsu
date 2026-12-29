package com.mitsu.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.ToneGenerator
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.telephony.PhoneStateListener
import android.telephony.TelephonyManager
import android.util.Log
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import java.io.File

/**
 * Always-on "Hey Mitsu" listener (on-device Vosk), running as a
 * foreground microphone service.
 *
 * Why free-form recognition (not a grammar): the small model's
 * grammar-locked decoder only ever committed to "hey" for the user
 * saying "Mitsu" — the name is out-of-vocabulary, so wake never fired.
 * Instead one free-form recognizer listens continuously; partials are
 * fuzzy-matched for a hey-mitsu-like phrase. On a match the SAME
 * recognizer keeps running so the following command is not lost in a
 * restart gap; when the utterance ends, the command is executed right
 * here in the service (call / message / lock / open app / …), the
 * result is spoken, and listening resumes.
 *
 * Styles: island / gemini show the floating overlay and handle the
 * command in-service; app keeps the legacy behaviour (broadcast to
 * the activity, which does voice input).
 */
class WakeWordService : Service() {
    private var model: Model? = null
    private var recognizer: Recognizer? = null
    private var audioThread: Thread? = null
    private var audioRecord: AudioRecord? = null
    @Volatile private var audioRunning = false
    private var lastLoggedPartial = ""
    private var voice: Voice? = null
    private var destroyed = false
    private var capturing = false
    private var lastPartial = ""
    private var wakeLock: PowerManager.WakeLock? = null
    private val handler = Handler(Looper.getMainLooper())
    private var phoneListener: PhoneStateListener? = null
    @Volatile private var inCall = false

    private val captureTimeout = Runnable {
        Log.i(TAG, "capture timeout, partial='${lastPartial}'")
        finishCapture(lastPartial)
    }
    private val restartListening = Runnable {
        if (!destroyed && !capturing) startListening()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        running = true
        startForegroundWithNotification()
        if (!hasMicPermission()) {
            Log.w(TAG, "no mic permission; stopping")
            stopSelf()
            return START_NOT_STICKY
        }
        val dir = modelDir(this)
        if (!File(dir, "conf").isDirectory) {
            Log.w(TAG, "wake-word model missing at $dir")
            stopSelf()
            return START_NOT_STICKY
        }
        if (voice == null) {
            voice = Voice(applicationContext).apply { initTts() }
        }
        if (model == null) {
            try {
                model = Model(dir.absolutePath)
            } catch (t: Throwable) {
                Log.e(TAG, "failed to load wake model", t)
                stopSelf()
                return START_NOT_STICKY
            }
        }
        registerCallListener()
        if (audioThread == null && !capturing) startListening()
        return START_STICKY
    }

    private fun prefs() = getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)

    private fun wakeStyle(): String = prefs().getString("wake_style", "island") ?: "island"

    private fun startListening() {
        if (inCall) return // mic belongs to the call right now
        val m = model ?: return
        try {
            stopSpeech()
            val rec = Recognizer(m, 16000.0f)
            recognizer = rec
            // VOICE_RECOGNITION source first: on most phones its DSP path
            // (noise suppression / gain tuned for speech) transcribes far
            // better than the raw MIC source SpeechService uses.
            var recorder: AudioRecord? = null
            for (src in listOf(MediaRecorder.AudioSource.VOICE_RECOGNITION,
                               MediaRecorder.AudioSource.MIC)) {
                try {
                    val minBuf = AudioRecord.getMinBufferSize(
                        16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
                    if (minBuf <= 0) continue
                    val r = AudioRecord(src, 16000, AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuf * 2, 32000))
                    if (r.state == AudioRecord.STATE_INITIALIZED) { recorder = r; break }
                    r.release()
                } catch (_: Exception) {
                }
            }
            if (recorder == null) {
                Log.e(TAG, "no usable microphone input")
                scheduleRestart(5000)
                return
            }
            audioRecord = recorder
            audioRunning = true
            lastLoggedPartial = ""
            Log.i(TAG, "listening started (style=${wakeStyle()}, source=${if (recorder.audioSource == MediaRecorder.AudioSource.VOICE_RECOGNITION) "voice-recognition" else "mic"})")
            audioThread = Thread({
                try {
                    recorder.startRecording()
                    val buf = ShortArray(1600)
                    while (audioRunning && !destroyed) {
                        val n = recorder.read(buf, 0, buf.size)
                        if (n <= 0) continue
                        // Gentle AGC: boost quiet speech (distance/soft voice)
                        // toward a healthy level before recognition. Peaks
                        // already loud are left alone.
                        var peak = 0
                        for (i in 0 until n) {
                            val v = kotlin.math.abs(buf[i].toInt())
                            if (v > peak) peak = v
                        }
                        if (peak in 1..11999) {
                            val gain = minOf(4f, 12000f / peak)
                            if (gain > 1.05f) {
                                for (i in 0 until n) {
                                    val scaled = (buf[i] * gain).toInt()
                                        .coerceIn(-32767, 32767)
                                    buf[i] = scaled.toShort()
                                }
                            }
                        }
                        val isFinal = try { rec.acceptWaveForm(buf, n) } catch (_: Exception) { false }
                        if (isFinal) {
                            val text = extractText(rec.result)
                            lastLoggedPartial = ""
                            if (text.isNotBlank()) handleSegment(text)
                        } else {
                            val partial = extractText(rec.partialResult)
                            if (partial.isNotBlank() && partial != lastLoggedPartial) {
                                lastLoggedPartial = partial
                                handlePartial(partial)
                            }
                        }
                    }
                } catch (t: Throwable) {
                    Log.w(TAG, "audio loop ended", t)
                } finally {
                    try { recorder.stop() } catch (_: Exception) {}
                    try { recorder.release() } catch (_: Exception) {}
                }
            }, "wake-audio").apply { isDaemon = true; start() }
        } catch (t: Throwable) {
            Log.e(TAG, "failed to start listening", t)
            scheduleRestart(5000)
        }
    }

    private fun handlePartial(text: String) {
        Log.d(TAG, "partial: $text")
        if (capturing) {
            lastPartial = text
            showIsland(stripWakePrefix(text).ifBlank { "Listening…" })
            resetCaptureTimeout()
        } else if (isWakeText(text)) {
            onWakeWord(text)
        }
    }

    private fun handleSegment(text: String) {
        Log.i(TAG, "segment: $text")
        if (capturing) {
            lastPartial = text
            finishCapture(text)
        } else if (isWakeText(text)) {
            lastPartial = text
            finishCapture(text)
        }
    }

    private fun registerCallListener() {
        if (phoneListener != null) return
        if (checkSelfPermission(android.Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return // wake word still works without call awareness
        }
        try {
            val tm = getSystemService(Context.TELEPHONY_SERVICE) as TelephonyManager
            val listener = object : PhoneStateListener() {
                @Deprecated("deprecated")
                override fun onCallStateChanged(state: Int, phoneNumber: String?) {
                    val was = inCall
                    inCall = state != TelephonyManager.CALL_STATE_IDLE
                    if (inCall && !was) {
                        Log.i(TAG, "call started: releasing mic listener")
                        stopSpeech()
                        handler.removeCallbacks(restartListening)
                        showIsland("On a call - listening resumes after you hang up")
                    } else if (!inCall && was) {
                        Log.i(TAG, "call ended: resuming wake listening")
                        scheduleRestart(1200)
                    }
                }
            }
            @Suppress("DEPRECATION")
            tm.listen(listener, PhoneStateListener.LISTEN_CALL_STATE)
            phoneListener = listener
        } catch (_: Exception) {
        }
    }

    private fun scheduleRestart(delayMs: Long) {
        handler.removeCallbacks(restartListening)
        handler.postDelayed(restartListening, delayMs)
    }

    private fun resetCaptureTimeout() {
        handler.removeCallbacks(captureTimeout)
        handler.postDelayed(captureTimeout, 9_000)
    }

    private fun onWakeWord(text: String) {
        if (destroyed || capturing || inCall) return
        Log.i(TAG, "wake word detected in: '$text' (style=${wakeStyle()})")
        if (wakeStyle() == "app") {
            stopSpeech()
            sendBroadcast(Intent(ACTION_WAKE).setPackage(packageName))
            stopSelf()
            return
        }
        capturing = true
        lastPartial = text
        blip()
        showIsland("Listening…")
        try {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Mitsu:capture").apply {
                setReferenceCounted(false)
                acquire(20_000)
            }
        } catch (_: Exception) {
        }
        resetCaptureTimeout()
    }

    private fun finishCapture(rawText: String) {
        if (!capturing && wakeStyle() != "app") {
            // Final-result path for a whole utterance heard in one go:
            // capturing was never set, but there is a command to run.
            if (!isWakeText(rawText)) return
            capturing = true
        }
        capturing = false
        handler.removeCallbacks(captureTimeout)
        try { wakeLock?.release() } catch (_: Exception) {}
        wakeLock = null
        stopSpeech()
        val command = stripWakePrefix(rawText)
        Log.i(TAG, "captured command: '$command'")
        if (command.isBlank()) {
            showIsland("Yes? …say a command, or Hey Mitsu again")
            scheduleRestart(1200)
            return
        }
        showIsland(command)
        var result: String? = null
        try {
            result = PhoneActions.handle(applicationContext, command)
        } catch (t: Throwable) {
            Log.w(TAG, "command execution failed", t)
            result = "That didn't work: ${t.message ?: "error"}"
        }
        if (result != null) {
            Log.i(TAG, "command result: $result")
            showIsland(result.replace("\n", " ").take(160))
            if (prefs().getBoolean("speak", true)) voice?.speak(result)
            sendBroadcast(
                Intent(ACTION_RESULT).setPackage(packageName)
                    .putExtra("user_text", command)
                    .putExtra("assistant_text", result)
            )
        } else {
            sendBroadcast(
                Intent(ACTION_RESULT).setPackage(packageName)
                    .putExtra("user_text", command)
            )
            openChatWith(command)
            if (prefs().getBoolean("speak", true)) {
                voice?.speak("Let me open that in Mitsu.")
            }
        }
        scheduleRestart(1500)
    }

    private fun openChatWith(text: String) {
        val launch = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            putExtra(EXTRA_TRANSCRIPT, text)
        }
        val pending = PendingIntent.getActivity(
            this, 77, launch,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        try { startActivity(launch) } catch (_: Exception) {}
        try {
            val notif = NotificationCompat.Builder(this, "wakeword")
                .setContentTitle("Mitsu heard you")
                .setContentText(text)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentIntent(pending)
                .setAutoCancel(true)
                .build()
            getSystemService(NotificationManager::class.java)?.notify(42, notif)
        } catch (_: Exception) {
        }
    }

    private fun showIsland(text: String) {
        val style = wakeStyle()
        if (style == "app") return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M &&
            !Settings.canDrawOverlays(this)
        ) {
            return // Notification fallback covers this case.
        }
        IslandService.show(applicationContext, text, gemini = style == "gemini")
    }

    private fun blip() {
        try {
            ToneGenerator(AudioManager.STREAM_MUSIC, 80)
                .startTone(ToneGenerator.TONE_PROP_BEEP, 120)
        } catch (_: Exception) {
        }
    }

    private fun stripWakePrefix(raw: String): String {
        var t = normalize(raw)
        val tokens = t.split(" ").filter { it.isNotEmpty() }.toMutableList()
        // The small model often hears the name as "hermit" or "him so".
        if (tokens.isNotEmpty() && (tokens[0] == "hermit" || tokens[0] == "hermits")) {
            tokens.removeAt(0)
        } else if (tokens.size >= 2 && tokens[0] == "him" && tokens[1] == "so") {
            tokens.removeAt(0); tokens.removeAt(0)
        }
        // Drop a leading wake phrase (hey + mitsu-like token, or a bare name).
        if (tokens.size >= 2 && tokens[0] == "hey" && looksLikeMitsu(tokens[1])) {
            tokens.removeAt(0); tokens.removeAt(0)
        } else if (tokens.isNotEmpty() && looksLikeMitsu(tokens[0]) &&
            !tokens[0].startsWith("the")
        ) {
            // Only strip a bare leading name when what follows looks like a command.
            if (tokens.size >= 2) tokens.removeAt(0)
        }
        t = tokens.joinToString(" ").trim().trimStart(',', ':', '-')
        return t
    }

    /** Fuzzy "hey mitsu" match over a recognizer partial. */
    fun isWakeText(raw: String): Boolean {
        val norm = normalize(raw)
        if (norm.isBlank()) return false
        val tokens = norm.split(" ").filter { it.isNotEmpty() }
        if (tokens.isEmpty()) return false
        val joined = tokens.joinToString("")
        if (joined.contains("heymitsu") || joined.contains("heyamitsu")) return true
        // Observed mishearings ONLY count in a wake-shaped utterance:
        // bare name, "hey <variant>", or a variant followed by a
        // command-ish word. ("hermit" alone in TV chatter must not fire.)
        if (tokens.firstOrNull() in setOf("hermit", "hermits")) {
            if (tokens.size == 1) return true
            if (commandish(tokens.getOrNull(1))) return true
        }
        if (tokens.size >= 2 && tokens[0] == "him" && tokens[1] == "so") {
            if (tokens.size == 2) return true
            if (commandish(tokens.getOrNull(2))) return true
        }
        if (joined.startsWith("heymitsu") || joined.startsWith("heyamitsu")) return true
        if (tokens.firstOrNull() == "hey") {
            // "hey miss you" — the classic mishearing of the name.
            if (tokens.size >= 3 && tokens[1] == "miss" && tokens[2] == "you") return true
            if (tokens.size >= 2 && tokens[1] == "miss") return true
            if (tokens.size >= 2 && looksLikeMitsu(tokens[1])) return true
            if (tokens.size >= 2 && editDistance(tokens[1], "mitsu") <= 2) return true
        }
        if (tokens.firstOrNull() == "a" && tokens.size >= 2 && looksLikeMitsu(tokens[1])) return true
        // Bare name at the start ("mitsu, what time is it") — only when
        // the user opted into bare-name wake, or more words follow that
        // look like a command (guards against names in background audio).
        if (looksLikeMitsu(tokens[0])) {
            if (prefs().getBoolean("wake_bare_name", false)) return true
            if (tokens.size >= 2 && commandish(tokens[1])) return true
        }
        return false
    }

    private fun commandish(token: String?): Boolean {
        if (token.isNullOrBlank()) return false
        return token in setOf(
            "what", "open", "call", "text", "message", "tell", "play",
            "set", "lock", "turn", "search", "find", "show", "read",
            "remind", "translate", "calculate", "check", "how", "can",
            "could", "please", "help", "make", "create", "write",
            "are", "is", "do", "does", "give", "list"
        )
    }

    private fun looksLikeMitsu(token: String): Boolean {
        if (token in setOf("mitsu", "mitzu", "mitsi", "mitsy", "mitso", "mitsuo", "missu")) return true
        return token.length >= 4 && editDistance(token, "mitsu") <= 1
    }

    private fun normalize(raw: String): String =
        raw.lowercase()
            .replace(Regex("[^a-z ]"), " ")
            .replace(Regex(" +"), " ")
            .trim()

    private fun editDistance(a: String, b: String): Int {
        val dp = Array(a.length + 1) { IntArray(b.length + 1) }
        for (i in 0..a.length) dp[i][0] = i
        for (j in 0..b.length) dp[0][j] = j
        for (i in 1..a.length) {
            for (j in 1..b.length) {
                val cost = if (a[i - 1] == b[j - 1]) 0 else 1
                dp[i][j] = minOf(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
            }
        }
        return dp[a.length][b.length]
    }

    private fun extractText(json: String?): String {
        if (json.isNullOrBlank()) return ""
        return try {
            val o = JSONObject(json)
            o.optString("partial").ifBlank { o.optString("text") }.trim()
        } catch (_: Exception) {
            json.trim()
        }
    }

    private fun stopSpeech() {
        audioRunning = false
        try { audioThread?.join(400) } catch (_: Exception) {}
        audioThread = null
        audioRecord = null
        try { recognizer?.close() } catch (_: Exception) {}
        recognizer = null
    }

    override fun onDestroy() {
        destroyed = true
        try {
            val tm = getSystemService(Context.TELEPHONY_SERVICE) as? TelephonyManager
            phoneListener?.let { tm?.listen(it, PhoneStateListener.LISTEN_NONE) }
        } catch (_: Exception) {
        }
        phoneListener = null
        running = false
        handler.removeCallbacksAndMessages(null)
        try { wakeLock?.release() } catch (_: Exception) {}
        wakeLock = null
        stopSpeech()
        try { model?.close() } catch (_: Exception) {}
        model = null
        try { voice?.shutdown() } catch (_: Exception) {}
        voice = null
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
        val openApp = PendingIntent.getActivity(
            this, 41,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notification: Notification = NotificationCompat.Builder(this, channelId)
            .setContentTitle("Mitsu is listening for “Hey Mitsu”")
            .setContentText("Say the wake word to talk. Tap to open Mitsu.")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentIntent(openApp)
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
        const val ACTION_RESULT = "com.mitsu.app.WAKE_RESULT"
        const val EXTRA_TRANSCRIPT = "mitsu_transcript"
        private const val TAG = "WakeWord"
        private const val NOTIF_ID = 41

        fun modelDir(ctx: Context): File = File(ctx.filesDir, "vosk-model")

        fun isModelReady(ctx: Context): Boolean =
            File(modelDir(ctx), "conf").isDirectory

        @Volatile
        var running: Boolean = false
            private set

        fun isRunning(ctx: Context): Boolean = running
    }
}
