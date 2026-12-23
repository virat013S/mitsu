package com.mitsu.app

import android.content.Context
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification

/**
 * Optional notification access: keeps the most recent notifications so
 * "read my notifications" can answer inside the app. Only active when
 * the user grants Notification access in Android Settings.
 */
class MitsuNotificationListener : NotificationListenerService() {

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        val extras = sbn.notification.extras
        val title = extras.getString("android.title")?.trim().orEmpty()
        val text = extras.getCharSequence("android.text")?.toString()?.trim().orEmpty()
        val app = try {
            packageManager.getApplicationLabel(
                packageManager.getApplicationInfo(sbn.packageName, 0)
            ).toString()
        } catch (_: Exception) {
            sbn.packageName
        }
        val line = listOf(app, title, text).filter { it.isNotBlank() }
            .joinToString(": ")
        if (line.isNotBlank()) {
            synchronized(recent) {
                recent.add(0, line)
                while (recent.size > 40) recent.removeAt(recent.lastIndex)
            }
        }
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification?) {}

    companion object {
        private val recent = mutableListOf<String>()

        fun isEnabled(ctx: Context): Boolean {
            val flat = android.provider.Settings.Secure.getString(
                ctx.contentResolver, "enabled_notification_listeners"
            )
            return flat?.contains(ctx.packageName) == true
        }

        fun latest(ctx: Context): List<String> {
            if (!isEnabled(ctx)) return emptyList()
            // Seed from the live shade so the first ask also works.
            val live = try {
                instance?.activeNotifications?.mapNotNull { sbn ->
                    val extras = sbn.notification.extras
                    val title = extras.getString("android.title")?.trim().orEmpty()
                    val text = extras.getCharSequence("android.text")?.toString()?.trim().orEmpty()
                    val app = try {
                        ctx.packageManager.getApplicationLabel(
                            ctx.packageManager.getApplicationInfo(sbn.packageName, 0)
                        ).toString()
                    } catch (_: Exception) { sbn.packageName }
                    listOf(app, title, text).filter { it.isNotBlank() }
                        .joinToString(": ").takeIf { it.isNotBlank() }
                }.orEmpty()
            } catch (_: Exception) {
                emptyList()
            }
            val merged = (live + synchronized(recent) { recent.toList() }).distinct()
            return merged.take(20)
        }

        @Volatile
        private var instance: MitsuNotificationListener? = null

        fun bind(svc: MitsuNotificationListener) { instance = svc }
        fun unbind(svc: MitsuNotificationListener) {
            if (instance === svc) instance = null
        }
    }

    override fun onListenerConnected() {
        bind(this)
    }

    override fun onListenerDisconnected() {
        unbind(this)
    }
}
