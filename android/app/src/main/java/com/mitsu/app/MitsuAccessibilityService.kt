package com.mitsu.app

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.os.Bundle
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo

/**
 * Optional accessibility service: lets Mitsu read the current screen
 * and tap/type in other apps when the user asks ("read my screen",
 * "tap Send", "type …"). Only active when the user enables Mitsu in
 * Android Settings → Accessibility. Nothing is collected beyond the
 * explicit in-chat commands.
 */
class MitsuAccessibilityService : AccessibilityService() {

    @Volatile var pilotStopRequested = false
    private var lastVolumeDownMs = 0L

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // We read the window on demand; no event harvesting.
    }

    /** Pilot stop: volume-down twice quickly (Ultron-style). */
    override fun onKeyEvent(event: android.view.KeyEvent): Boolean {
        if (event.keyCode == android.view.KeyEvent.KEYCODE_VOLUME_DOWN &&
            event.action == android.view.KeyEvent.ACTION_DOWN) {
            val now = android.os.SystemClock.uptimeMillis()
            if (now - lastVolumeDownMs < 600) {
                pilotStopRequested = true
                lastVolumeDownMs = 0
                return super.onKeyEvent(event)
            }
            lastVolumeDownMs = now
        }
        return super.onKeyEvent(event)
    }

    override fun onInterrupt() {}

    override fun onServiceConnected() {
        instance = this
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    /** Lock the screen ("Hey Mitsu, lock the screen"). API 28+. */
    fun lockScreen(): Boolean {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.P) return false
        return try {
            performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN)
        } catch (_: Exception) {
            false
        }
    }

    fun screenText(): String {
        val root = rootInActiveWindow ?: return ""
        val out = LinkedHashSet<String>()
        collectText(root, out, 0)
        return out.joinToString("\n").take(3000)
    }

    private fun collectText(node: AccessibilityNodeInfo?, out: MutableSet<String>, depth: Int) {
        if (node == null || depth > 24) return
        val t = node.text?.toString()?.trim().orEmpty()
        if (t.isNotEmpty()) out.add(t)
        val d = node.contentDescription?.toString()?.trim().orEmpty()
        if (d.isNotEmpty()) out.add(d)
        for (i in 0 until node.childCount) {
            collectText(node.getChild(i), out, depth + 1)
        }
    }

    fun tapByText(query: String): Boolean {
        val root = rootInActiveWindow ?: return false
        val target = findByText(root, query.lowercase(), 0) ?: return false
        var node: AccessibilityNodeInfo? = target
        var hops = 0
        while (node != null && hops < 8) {
            if (node.isClickable && node.performAction(AccessibilityNodeInfo.ACTION_CLICK)) {
                return true
            }
            node = node.parent
            hops++
        }
        return false
    }

    private fun findByText(
        node: AccessibilityNodeInfo?, query: String, depth: Int
    ): AccessibilityNodeInfo? {
        if (node == null || depth > 24) return null
        val hay = listOfNotNull(node.text?.toString(), node.contentDescription?.toString())
        if (hay.any { it.lowercase().contains(query) }) return node
        for (i in 0 until node.childCount) {
            findByText(node.getChild(i), query, depth + 1)?.let { return it }
        }
        return null
    }

    fun typeText(text: String): Boolean {
        val root = rootInActiveWindow ?: return false
        val editable = findEditable(root, 0) ?: return false
        val args = Bundle().apply {
            putCharSequence(
                AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text
            )
        }
        return editable.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
    }

    private fun findEditable(node: AccessibilityNodeInfo?, depth: Int): AccessibilityNodeInfo? {
        if (node == null || depth > 24) return null
        if (node.isEditable && node.isFocused) return node
        for (i in 0 until node.childCount) {
            findEditable(node.getChild(i), depth + 1)?.let { return it }
        }
        return null
    }

// -- Pilot (Ultron-style): numbered screen + gesture dispatch -----------

data class PilotItem(
    val label: String,
    val node: AccessibilityNodeInfo,
    val clickable: Boolean,
    val editable: Boolean
)

/** Numbered control list for the active window (max 80, visible text). */
fun pilotScreen(maxItems: Int = 80): List<PilotItem> {
    val root = rootInActiveWindow ?: return emptyList()
    val out = mutableListOf<PilotItem>()
    fun walk(node: AccessibilityNodeInfo?, depth: Int) {
        if (node == null || depth > 18 || out.size >= maxItems) return
        val label = listOfNotNull(
            node.text?.toString(), node.contentDescription?.toString()
        ).joinToString(" ").trim().replace(Regex("\\s+"), " ")
        if (label.isNotEmpty() || node.isClickable || node.isEditable) {
            out.add(PilotItem(label.take(90), node, node.isClickable, node.isEditable))
        }
        for (i in 0 until node.childCount) walk(node.getChild(i), depth + 1)
    }
    walk(root, 0)
    return out
}

fun pilotScreenText(): String {
    val items = pilotScreen()
    val pkg = try {
        rootInActiveWindow?.packageName?.toString() ?: ""
    } catch (_: Exception) { "" }
    val sb = StringBuilder("app: ").append(pkg).append('\n')
    items.forEachIndexed { idx, item ->
        sb.append(idx + 1).append(": ")
        if (item.editable) sb.append("[field] ")
        if (item.clickable) sb.append("[tap] ")
        sb.append(item.label.ifBlank { "(unnamed)" }).append('\n')
    }
    return sb.toString()
}

fun pilotClick(index: Int): Boolean {
    val items = pilotScreen()
    val item = items.getOrNull(index - 1) ?: return false
    var node: AccessibilityNodeInfo? = item.node
    var hops = 0
    while (node != null && hops < 8) {
        if (node.isClickable && node.performAction(AccessibilityNodeInfo.ACTION_CLICK)) return true
        val r = android.graphics.Rect()
        node.getBoundsInScreen(r)
        if (!r.isEmpty) {
            return gestureTap(r.centerX().toFloat(), r.centerY().toFloat())
        }
        node = node.parent
        hops++
    }
    return gestureTapNode(item.node)
}

fun pilotType(index: Int, text: String): Boolean {
    val items = pilotScreen()
    val item = items.getOrNull(index - 1) ?: return false
    val target = if (item.editable) item.node else findEditable(
        rootInActiveWindow, 0) ?: return false
    return target.performAction(
        AccessibilityNodeInfo.ACTION_SET_TEXT,
        Bundle().apply {
            putCharSequence(
                AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text)
        })
}

fun pilotScrollFake(): Boolean = false

fun pilotScroll(down: Boolean, distancePx: Int = 600): Boolean {
    val metrics = resources.displayMetrics
    val cx = (metrics.widthPixels / 2).toFloat()
    val cy = (metrics.heightPixels / 2).toFloat()
    val fromY = if (down) cy + distancePx / 2 else cy - distancePx / 2
    val toY = if (down) cy - distancePx / 2 else cy + distancePx / 2
    return dispatchGestureSwipe(cx, fromY, cx, toY)
}

fun pilotPressBack(): Boolean = performGlobalAction(GLOBAL_ACTION_BACK)
fun pilotPressHome(): Boolean = performGlobalAction(GLOBAL_ACTION_HOME)

fun gestureTap(x: Float, y: Float): Boolean {
    val path = android.graphics.Path().apply { moveTo(x, y) }
    val stroke = GestureDescription.StrokeDescription(path, 0, 80)
    val gesture = GestureDescription.Builder().addStroke(stroke).build()
    return try {
        dispatchGesture(gesture, null, null)
    } catch (_: Exception) {
        false
    }
}

private fun gestureTapNode(node: AccessibilityNodeInfo): Boolean {
    val r = android.graphics.Rect()
    node.getBoundsInScreen(r)
    if (r.isEmpty()) return false
    return gestureTap(r.centerX().toFloat(), r.centerY().toFloat())
}

private fun dispatchGestureSwipe(
    x1: Float, y1: Float, x2: Float, y2: Float
): Boolean {
    val path = android.graphics.Path().apply {
        moveTo(x1, y1)
        lineTo(x2, y2)
    }
    val stroke = GestureDescription.StrokeDescription(path, 0, 250)
    val gesture = GestureDescription.Builder().addStroke(stroke).build()
    return try {
        dispatchGesture(gesture, null, null)
    } catch (_: Exception) {
        false
    }
}

/** Lessons (Ultron-style): one correction taught by the user, replayed
 *  when the same label shows up again. Stored on-device only. */
fun saveLesson(pkg: String, label: String, action: String) {
    try {
        val prefs = getSharedPreferences("mitsu_lessons", MODE_PRIVATE)
        val lessons = prefs.getString("lessons", "[]") ?: "[]"
        val arr = org.json.JSONArray(lessons)
        arr.put(org.json.JSONObject().put("pkg", pkg).put("label", label)
            .put("action", action))
        while (arr.length() > 100) arr.remove(0)
        prefs.edit().putString("lessons", arr.toString()).apply()
    } catch (_: Exception) {
    }
}

fun lessonFor(label: String): String? {
    return try {
        val prefs = getSharedPreferences("mitsu_lessons", MODE_PRIVATE)
        val arr = org.json.JSONArray(prefs.getString("lessons", "[]") ?: "[]")
        for (i in arr.length() - 1 downTo 0) {
            val o = arr.optJSONObject(i) ?: continue
            if (o.optString("label").equals(label, ignoreCase = true)) {
                return o.optString("action").ifBlank { null }
            }
        }
        null
    } catch (_: Exception) {
        null
    }
}

    companion object {
        @Volatile
        var instance: MitsuAccessibilityService? = null
            private set
    }
}

