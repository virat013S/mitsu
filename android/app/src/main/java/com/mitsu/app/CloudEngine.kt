package com.mitsu.app

import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL

/**
 * Cloud chat over any OpenAI-compatible chat-completions endpoint
 * (Pollinations keyless, OpenRouter, a local server reached over the
 * network, ...). Streaming SSE in, tokens out via callbacks.
 * Blocking — call off the UI thread.
 */
object CloudEngine {
    private const val TAG = "CloudEngine"

    data class Msg(val role: String, val text: String)

    const val SYSTEM_PROMPT =
        "You are Mitsu, a helpful assistant living on the user's phone. " +
            "Be concise and direct."

    fun chat(
        baseUrl: String,
        apiKey: String,
        model: String,
        history: List<Msg>,
        onToken: (String) -> Unit,
        onDone: () -> Unit,
        onError: (String) -> Unit
    ) {
        val url = baseUrl.trim().trimEnd('/')
        Log.i(TAG, "chat start url=$url model=$model history=${history.size}")
        if (url.isEmpty()) {
            onError("No cloud endpoint configured (Settings → Cloud provider).")
            return
        }
        val messages = JSONArray()
        messages.put(JSONObject().put("role", "system").put("content", SYSTEM_PROMPT))
        for (m in history.takeLast(12)) {
            messages.put(JSONObject().put("role", m.role).put("content", m.text))
        }
        val body = JSONObject()
            .put("model", model.ifBlank { "openai-fast" })
            .put("messages", messages)
            .put("stream", true)
            .toString()

        var conn: HttpURLConnection? = null
        try {
            conn = (URL(url).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 30_000
                readTimeout = 300_000
                doOutput = true
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Accept", "text/event-stream")
                // Some gateways answer Java's default Agent with an empty
                // 200; present a normal browser UA and identity encoding.
                setRequestProperty(
                    "User-Agent",
                    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 " +
                        "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36 MitsuAndroid"
                )
                setRequestProperty("Accept-Encoding", "identity")
                if (apiKey.isNotBlank()) {
                    setRequestProperty("Authorization", "Bearer $apiKey")
                }
            }
            conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            val code = conn.responseCode
            Log.i(
                TAG,
                "connected code=$code type=${conn.contentType} " +
                    "len=${conn.contentLengthLong} enc=${conn.contentEncoding}"
            )
            if (code !in 200..299) {
                val errText = conn.errorStream?.bufferedReader()?.readText().orEmpty()
                onError("Cloud provider error (HTTP $code): ${errText.take(300)}")
                return
            }
            BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { reader ->
                var line: String?
                var lineCount = 0
                while (reader.readLine().also { line = it } != null) {
                    val l = line ?: continue
                    if (lineCount < 5) Log.i(TAG, "line[$lineCount]=${l.take(160)}")
                    lineCount++
                    if (!l.startsWith("data:")) continue
                    val payload = l.removePrefix("data:").trim()
                    if (payload == "[DONE]") break
                    try {
                        val obj = JSONObject(payload)
                        val choices = obj.optJSONArray("choices") ?: continue
                        if (choices.length() == 0) continue
                        val delta = choices.getJSONObject(0).optJSONObject("delta")
                        val content = delta?.optString("content").orEmpty()
                        if (content.isNotEmpty()) onToken(content)
                    } catch (_: Exception) {
                        // Keepalive / malformed chunk — skip.
                    }
                }
            }
            Log.i(TAG, "done")
            onDone()
        } catch (t: Throwable) {
            Log.w(TAG, "failed", t)
            onError("Cloud request failed: ${t.message ?: "network error"}")
        } finally {
            try { conn?.disconnect() } catch (_: Exception) {}
        }
    }
}
