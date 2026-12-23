package com.mitsu.app

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

data class ChatMessage(val role: String, val text: String)

data class ChatSession(
    val id: String = UUID.randomUUID().toString(),
    var title: String = "New chat",
    var updated: Long = System.currentTimeMillis(),
    val messages: MutableList<ChatMessage> = mutableListOf()
)

/** Chats persisted as JSON in the app's private files dir. */
object HistoryStore {
    private fun file(ctx: Context): File = File(ctx.filesDir, "chats.json")

    fun loadAll(ctx: Context): MutableList<ChatSession> {
        val f = file(ctx)
        if (!f.exists()) return mutableListOf()
        return try {
            val root = JSONObject(f.readText())
            val arr = root.optJSONArray("sessions") ?: JSONArray()
            val out = mutableListOf<ChatSession>()
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                val sess = ChatSession(
                    id = o.optString("id", UUID.randomUUID().toString()),
                    title = o.optString("title", "New chat"),
                    updated = o.optLong("updated", 0L)
                )
                val msgs = o.optJSONArray("messages") ?: JSONArray()
                for (j in 0 until msgs.length()) {
                    val m = msgs.getJSONObject(j)
                    sess.messages.add(
                        ChatMessage(m.optString("role"), m.optString("text"))
                    )
                }
                out.add(sess)
            }
            out.sortByDescending { it.updated }
            out
        } catch (_: Exception) {
            mutableListOf()
        }
    }

    fun saveAll(ctx: Context, sessions: List<ChatSession>) {
        try {
            val arr = JSONArray()
            for (s in sessions.take(50)) {
                val o = JSONObject()
                o.put("id", s.id)
                o.put("title", s.title)
                o.put("updated", s.updated)
                val msgs = JSONArray()
                for (m in s.messages) {
                    msgs.put(JSONObject().put("role", m.role).put("text", m.text))
                }
                o.put("messages", msgs)
                arr.put(o)
            }
            file(ctx).writeText(JSONObject().put("sessions", arr).toString())
        } catch (_: Exception) {
        }
    }
}
