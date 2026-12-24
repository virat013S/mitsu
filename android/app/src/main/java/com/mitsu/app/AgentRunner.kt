package com.mitsu.app

import org.json.JSONObject

/**
 * Agent loop for phone Mitsu (same shape as desktop deskwork): the
 * model may emit ONE tool-call JSON per turn —
 * `{"tool":"web_search","args":{"query":"..."}}` — the app executes it
 * (phone actions / web), feeds the observation back, and the model
 * either calls another tool or answers the user. Max [MAX_STEPS] steps.
 * Pure parsing lives here; execution is injected by MainActivity.
 */
object AgentRunner {

    const val MAX_STEPS = 4

    val SYSTEM_PROMPT: String =
        LlmEngine.IDENTITY + " " +
            "You are an agent: you can act on the phone through tools. " +
            "When a task needs a phone action or fresh web information, reply with " +
            "ONLY one JSON object and nothing else: " +
            "{\"tool\":\"<name>\",\"args\":{...}}. " +
            "Tools: " +
            "call{name}, message{name,text}, open_app{app}, torch{on:boolean}, " +
            "alarm{time:\"7:30\",label}, photo{}, battery{}, time{}, date{}, " +
            "volume{action:\"up\"|\"down\"|\"mute\"}, brightness{value:0-100}, " +
            "calculate{expression}, web_search{query}, browse{url}, " +
            "notifications{}, read_screen{}, tap{text}, type{text}, lock_screen{}. " +
            "After an \"Observation: ...\" message, either emit the next tool JSON " +
            "or answer the user normally in plain text. Never invent tool results " +
            "or claim you did something you did not. Keep final answers short. " +
            "For any latest/current/recent question (versions, releases, news, prices) " +
            "you MUST call web_search first — never answer from memory, it is stale. " +
            "Example: {\"tool\":\"web_search\",\"args\":{\"query\":\"latest Android version December 2026\"}}."

    /** Extract a tool call JSON object from a model reply, if present. */
    fun parseToolCall(reply: String): Pair<String, JSONObject>? {
        val cleaned = reply
            .replace("```json", " ")
            .replace("```", " ")
        val start = cleaned.indexOf('{')
        val end = cleaned.lastIndexOf('}')
        if (start < 0 || end <= start) return null
        return try {
            val obj = JSONObject(cleaned.substring(start, end + 1))
            val tool = obj.optString("tool").trim()
            if (tool.isEmpty()) null
            else tool to (obj.optJSONObject("args") ?: JSONObject())
        } catch (_: Exception) {
            null
        }
    }
}
