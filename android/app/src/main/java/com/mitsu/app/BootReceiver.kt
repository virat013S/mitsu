package com.mitsu.app

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import androidx.core.app.NotificationCompat

/**
 * After reboot: resume "Hey Mitsu" listening if the user left it on.
 * Android restricts starting a microphone foreground service from a
 * boot receiver on some versions, so failure falls back to a tappable
 * notification that opens Mitsu (which then starts listening).
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action != Intent.ACTION_BOOT_COMPLETED &&
            action != "android.intent.action.QUICKBOOT_POWERON"
        ) return
        val prefs = context.getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)
        if (!prefs.getBoolean("wake_enabled", false)) return
        if (context.checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) return
        if (!WakeWordService.isModelReady(context)) return
        val svc = Intent(context, WakeWordService::class.java)
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(svc)
            } else {
                context.startService(svc)
            }
            Log.i("BootReceiver", "wake-word listening resumed after boot")
            return
        } catch (t: Throwable) {
            Log.w("BootReceiver", "could not start wake service at boot", t)
        }
        try {
            val nm = context.getSystemService(NotificationManager::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        "wakeword", "Wake word listening",
                        NotificationManager.IMPORTANCE_LOW
                    )
                )
            }
            val open = PendingIntent.getActivity(
                context, 55,
                Intent(context, MainActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            val notif = NotificationCompat.Builder(context, "wakeword")
                .setContentTitle("Tap to turn on “Hey Mitsu”")
                .setContentText("Mitsu can listen for its wake word again after restart.")
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentIntent(open)
                .setAutoCancel(true)
                .build()
            nm.notify(44, notif)
        } catch (_: Exception) {
        }
    }
}
