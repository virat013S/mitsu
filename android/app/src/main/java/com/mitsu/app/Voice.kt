package com.mitsu.app

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import java.util.Locale

/** System speech-to-text (on-device where available) and text-to-speech. */
class Voice(private val ctx: Context) {
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var pendingSpeak: String? = null
    var speechRate: Float = 1.0f
    var pitch: Float = 1.0f
    @Volatile var voiceName: String? = null
    /** Fired when a reply finishes speaking (drives hands-free loops). */
    var onDoneSpeaking: (() -> Unit)? = null

    fun initTts() {
        if (tts != null) return
        tts = TextToSpeech(ctx) { status ->
            if (status == TextToSpeech.SUCCESS) {
                val r = tts?.setLanguage(Locale.getDefault())
                if (r == TextToSpeech.LANG_MISSING_DATA || r == TextToSpeech.LANG_NOT_SUPPORTED) {
                    tts?.language = Locale.US
                }
                tts?.setSpeechRate(speechRate)
                applyVoice()
                tts?.setOnUtteranceProgressListener(
                    object : android.speech.tts.UtteranceProgressListener() {
                        override fun onStart(utteranceId: String?) {}
                        override fun onDone(utteranceId: String?) {
                            onDoneSpeaking?.invoke()
                        }
                        @Deprecated("deprecated in API 26")
                        override fun onError(utteranceId: String?) {}
                        override fun onError(utteranceId: String?, errorCode: Int) {}
                    }
                )
                ttsReady = true
                pendingSpeak?.let { queued ->
                    pendingSpeak = null
                    tts?.speak(queued, TextToSpeech.QUEUE_FLUSH, null, "mitsu-reply")
                }
            }
        }
    }

    private fun applyVoice() {
        try {
            tts?.setSpeechRate(speechRate)
            tts?.setPitch(pitch)
            val wanted = voiceName
            val all = tts?.voices.orEmpty()
            // "Dante": the male voice preset (desktop Dante is Piper's
            // hfc_male). On Android that maps to a male Google TTS voice
            // (the "-iom-" family); fall back to any voice advertising
            // itself as male, then to the current default.
            if (wanted.isNullOrBlank() || wanted == "Dante") {
                // Ultron-style rule: Google voices embed the speaker as
                // "-x-<3 letters>-"; a known male set beats string
                // guesses (its pick: same country, offline, quality).
                val maleCodes = setOf(
                    "end", "ene", "gbb", "gbd", "rjs", "iol", "iom",
                    "tpd", "hid", "hie", "ptd")
                val coded = all.firstOrNull { v ->
                    Regex("-x-([a-z]{3})").find(v.name.lowercase())
                        ?.groupValues?.get(1) in maleCodes
                }
                if (coded != null) {
                    tts?.voice = coded
                }
                if (coded == null) {
                    val male = all.firstOrNull { it.name.contains("-iom-", ignoreCase = true) }
                        ?: all.firstOrNull { v ->
                            v.features?.any { f -> f.contains("male", ignoreCase = true) } == true
                        }
                        ?: all.firstOrNull { it.name.contains("male", ignoreCase = true) }
                    male?.let { tts?.voice = it }
                }
            } else {
                all.firstOrNull { it.name == wanted }?.let { tts?.voice = it }
            }
        } catch (_: Exception) {
        }
    }

    fun speak(text: String) {
        initTts()
        val clean = text.trim()
        if (clean.isEmpty()) return
        applyVoice()
        if (!ttsReady) {
            // Voice engine still binding (e.g. the startup greeting):
            // queue it instead of dropping the utterance.
            pendingSpeak = clean
            return
        }
        tts?.speak(clean, TextToSpeech.QUEUE_FLUSH, null, "mitsu-reply")
    }

    fun voiceNames(): List<String> {
        initTts()
        return try {
            tts?.voices?.map { it.name }.orEmpty()
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun stopSpeaking() {
        tts?.stop()
    }

    fun shutdown() {
        try { tts?.stop(); tts?.shutdown() } catch (_: Exception) {}
        tts = null
        ttsReady = false
    }

    /**
     * One-shot dictation via the system recognizer. [onText] gets the
     * transcript; [onError] a human message. Returns false when speech
     * recognition is unavailable on this device.
     */
    fun listen(onText: (String) -> Unit, onError: (String) -> Unit): Boolean {
        if (!SpeechRecognizer.isRecognitionAvailable(ctx)) {
            onError("Speech recognition isn't available on this device.")
            return false
        }
        val recognizer = SpeechRecognizer.createSpeechRecognizer(ctx)
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(
                RecognizerIntent.EXTRA_LANGUAGE_MODEL,
                RecognizerIntent.LANGUAGE_MODEL_FREE_FORM
            )
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag())
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false)
            // Prefer the on-device recognizer where the system offers one.
            putExtra("android.speech.extra.PREFER_OFFLINE", true)
        }
        recognizer.setRecognitionListener(object : RecognitionListener {
            override fun onReadyForSpeech(params: Bundle?) {}
            override fun onBeginningOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onEndOfSpeech() {}
            override fun onError(error: Int) {
                val msg = when (error) {
                    SpeechRecognizer.ERROR_AUDIO -> "I couldn't hear that — try again."
                    SpeechRecognizer.ERROR_NO_MATCH -> "I didn't catch anything."
                    SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> "You went quiet — tap the mic when ready."
                    SpeechRecognizer.ERROR_NETWORK_TIMEOUT,
                    SpeechRecognizer.ERROR_NETWORK -> "Speech service is unreachable right now."
                    else -> "Listening failed (code $error)."
                }
                onError(msg)
                recognizer.destroy()
            }
            override fun onResults(results: Bundle?) {
                val list = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                val text = list?.firstOrNull()?.trim().orEmpty()
                recognizer.destroy()
                if (text.isEmpty()) onError("I didn't catch anything.")
                else onText(text)
            }
            override fun onPartialResults(partialResults: Bundle?) {}
            override fun onEvent(eventType: Int, params: Bundle?) {}
        })
        recognizer.startListening(intent)
        return true
    }
}
