package com.mitsu.app

import android.accessibilityservice.AccessibilityService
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

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // We read the window on demand; no event harvesting.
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

    companion object {
        @Volatile
        var instance: MitsuAccessibilityService? = null
            private set
    }
}
