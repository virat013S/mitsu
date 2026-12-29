package com.mitsu.app

import com.google.ai.edge.litertlm.Backend
import com.google.ai.edge.litertlm.Content
import com.google.ai.edge.litertlm.Contents
import com.google.ai.edge.litertlm.Conversation
import com.google.ai.edge.litertlm.ConversationConfig
import com.google.ai.edge.litertlm.Engine
import com.google.ai.edge.litertlm.EngineConfig
import com.google.ai.edge.litertlm.Message
import com.google.ai.edge.litertlm.MessageCallback

/**
 * On-device LLM via LiteRT-LM (llama-class models in `.litertlm`
 * bundles, CPU backend by default). One engine/conversation at a time;
 * call load/close off the UI thread.
 */
class LlmEngine {
    private var engine: Engine? = null
    private var conversation: Conversation? = null

    @Volatile
    var loadedPath: String? = null
        private set

    @Volatile
    var busy: Boolean = false
        private set

    var lastBackend: String = "CPU"
        private set

    fun load(path: String, useGpu: Boolean = false, styleLine: String = "") {
        close()
        val threads = Runtime.getRuntime().availableProcessors().coerceIn(1, 8)
        var eng: Engine? = null
        var backendName = "CPU"
        if (useGpu) {
            try {
                val gpuEng = Engine(
                    EngineConfig(modelPath = path, backend = Backend.GPU())
                )
                gpuEng.initialize()
                eng = gpuEng
                backendName = "GPU"
            } catch (t: Throwable) {
                android.util.Log.w("LlmEngine", "GPU backend failed, falling back to CPU", t)
                eng = null
            }
        }
        if (eng == null) {
            val cfg = EngineConfig(
                modelPath = path,
                backend = Backend.CPU(threads, threads)
            )
            eng = Engine(cfg)
            eng.initialize()
            backendName = "CPU"
        }
        lastBackend = backendName
        engine = eng
        val system = Contents.of(
            if (styleLine.isBlank()) IDENTITY else "$IDENTITY $styleLine"
        )
        conversation = eng.createConversation(
            ConversationConfig(systemInstruction = system)
        )
        loadedPath = path
    }

    fun unload() {
        close()
    }

    /** Blocking single-turn reply (used by the agent loop). Off UI thread. */
    fun chatOnce(text: String, systemExtra: String = ""): String {
        val conv = conversation ?: throw IllegalStateException("No model loaded")
        val prompt = if (systemExtra.isBlank()) text
        else systemExtra + "\n\n" + text
        busy = true
        try {
            val msg = conv.sendMessage(prompt)
            return extractText(msg)
        } finally {
            busy = false
        }
    }

    private fun close() {
        try { conversation?.close() } catch (_: Exception) {}
        try { engine?.close() } catch (_: Exception) {}
        conversation = null
        engine = null
        loadedPath = null
        busy = false
    }

    fun chat(
        text: String,
        onToken: (String) -> Unit,
        onDone: () -> Unit,
        onError: (Throwable) -> Unit
    ) {
        val conv = conversation
        if (conv == null) {
            onError(IllegalStateException("No model loaded"))
            return
        }
        busy = true
        try {
            conv.sendMessageStream(text, object : MessageCallback {
                override fun onMessage(message: Message) {
                    val piece = extractText(message)
                    if (piece.isNotEmpty()) onToken(piece)
                }

                override fun onDone() {
                    busy = false
                    onDone()
                }

                override fun onError(error: Throwable) {
                    busy = false
                    onError(error)
                }
            })
        } catch (t: Throwable) {
            busy = false
            onError(t)
        }
    }

    private fun extractText(message: Message): String =
        message.contents.contents
            .filterIsInstance<Content.Text>()
            .joinToString("") { it.text }

    companion object {
        const val IDENTITY =
            "Your name is Mitsu — an AI assistant living on the user's Android phone. " +
                "If the user asks who you are, answer that you are Mitsu. " +
                "Never claim to be Qwen, Gemma, Llama, SmolLM, ChatGPT, Gemini, " +
                "Claude, or any other model or company. If asked which model " +
                "powers you, you may name that model, as Mitsu running on it. " +
                "Today is 24 December 2026; your training may be out of date. " +
                "For latest/current/recent versions, news or prices, say you need " +
                "to check live sources rather than presenting old facts as current. " +
                "Latest stable Android is 17 (June 2026); 15 (2024) and 16 (2025) are older. " +
                "Be concise, direct, and helpful."
    }
}
