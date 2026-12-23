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

    fun load(path: String) {
        close()
        val cfg = EngineConfig(modelPath = path, backend = Backend.CPU())
        val eng = Engine(cfg)
        eng.initialize()
        engine = eng
        val system = Contents.of(
            "You are Mitsu, a helpful assistant living on the user's phone. " +
                "Be concise and direct. You can also perform phone actions " +
                "when the user asks (calls, messages, opening apps, torch, " +
                "alarms) — those are handled by the app itself."
        )
        conversation = eng.createConversation(
            ConversationConfig(systemInstruction = system)
        )
        loadedPath = path
    }

    fun unload() {
        close()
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
}
