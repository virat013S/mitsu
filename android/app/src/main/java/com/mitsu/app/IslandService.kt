package com.mitsu.app

import android.app.Service
import android.content.Context
import android.content.Intent
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.WindowManager
import android.view.animation.AnimationUtils
import android.widget.TextView

/**
 * Floating "island" wake experience (Dynamic Island-style pill, or a
 * taller Gemini-style sheet): appears at the top of the screen when
 * the wake word fires, shows listening/transcript/reply state, and
 * fades away. Requires the "draw over other apps" permission.
 */
class IslandService : Service() {
    private var wm: WindowManager? = null
    private var root: View? = null
    private val handler = Handler(Looper.getMainLooper())
    private var hideRunnable: Runnable? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        android.util.Log.i("Island", "start mode=${intent?.getStringExtra("mode")} text='${intent?.getStringExtra("text")}'")
        try {
            val nm = getSystemService(android.app.NotificationManager::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                nm.createNotificationChannel(
                    android.app.NotificationChannel(
                        "island", "Mitsu wake overlay", android.app.NotificationManager.IMPORTANCE_LOW
                    )
                )
            }
            val notif = androidx.core.app.NotificationCompat.Builder(this, "island")
                .setContentTitle("Mitsu")
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .build()
            if (Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.Q &&
                Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE
            ) {
                startForeground(43, notif, android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(43, notif)
            } else {
                startForeground(43, notif)
            }
        } catch (_: Exception) {
        }
        val mode = intent?.getStringExtra("mode") ?: "island"
        val text = intent?.getStringExtra("text") ?: ""
        when (mode) {
            "hide" -> {
                hideNow()
                stopSelf()
            }
            "gemini" -> show(R.layout.island_gemini, text)
            else -> show(R.layout.island_pill, text)
        }
        return START_NOT_STICKY
    }

    private fun show(layoutRes: Int, text: String) {
        try {
            val manager = getSystemService(WindowManager::class.java) ?: return
            wm = manager
            if (root == null) {
                val inflated = LayoutInflater.from(this).inflate(layoutRes, null)
                val type = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                } else {
                    @Suppress("DEPRECATION")
                    WindowManager.LayoutParams.TYPE_PHONE
                }
                val params = WindowManager.LayoutParams(
                    WindowManager.LayoutParams.WRAP_CONTENT,
                    WindowManager.LayoutParams.WRAP_CONTENT,
                    type,
                    WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                        WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                    PixelFormat.TRANSLUCENT
                ).apply {
                    gravity = Gravity.TOP or Gravity.CENTER_HORIZONTAL
                    y = 36
                    width = if (layoutRes == R.layout.island_gemini) {
                        (340 * resources.displayMetrics.density).toInt()
                    } else {
                        WindowManager.LayoutParams.WRAP_CONTENT
                    }
                }
                manager.addView(inflated, params)
                root = inflated
                try {
                    inflated.startAnimation(
                        AnimationUtils.loadAnimation(this, R.anim.bubble_in)
                    )
                } catch (_: Exception) {
                }
            }
            setText(text)
            android.util.Log.i("Island", "overlay shown")
            scheduleHide()
        } catch (t: Throwable) {
            android.util.Log.w("Island", "failed to show overlay", t)
            stopSelf()
        }
    }

    private fun setText(text: String) {
        val pillText = root?.findViewById<TextView>(R.id.islandText)
        val bigText = root?.findViewById<TextView>(R.id.islandBigText)
        val state = root?.findViewById<TextView>(R.id.islandState)
        if (pillText != null) pillText.text = text.ifBlank { "Listening…" }
        if (bigText != null) bigText.text = text.ifBlank { "…" }
        if (state != null) state.text = "Mitsu is listening — speak now"
        // Tint orb/wave to the chosen accent.
        val palette = Accent.current(this)
        (root?.findViewById<View>(R.id.islandOrb) as? CoreOrbView)?.let {
            it.accentColor = palette.accent
            it.accent2Color = palette.accent2
            it.deepColor = palette.deep
        }
        (root?.findViewById<View>(R.id.islandWave) as? WaveView)?.accentColor = palette.accent
    }

    private fun scheduleHide() {
        hideRunnable?.let { handler.removeCallbacks(it) }
        val r = Runnable { hideNow() }
        hideRunnable = r
        handler.postDelayed(r, 7000)
    }

    private fun hideNow() {
        try {
            root?.let { wm?.removeView(it) }
        } catch (_: Exception) {
        }
        root = null
    }

    override fun onDestroy() {
        hideRunnable?.let { handler.removeCallbacks(it) }
        hideNow()
        super.onDestroy()
    }

    companion object {
        private fun start(ctx: Context, i: Intent) {
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    ctx.startForegroundService(i)
                } else {
                    ctx.startService(i)
                }
            } catch (_: Exception) {
                try { ctx.startService(i) } catch (_: Exception) {}
            }
        }

        fun show(ctx: Context, text: String, gemini: Boolean = false) {
            val i = Intent(ctx, IslandService::class.java).apply {
                putExtra("mode", if (gemini) "gemini" else "island")
                putExtra("text", text)
            }
            start(ctx, i)
        }

        fun update(ctx: Context, text: String, gemini: Boolean = false) =
            show(ctx, text, gemini)

        fun hide(ctx: Context) {
            val i = Intent(ctx, IslandService::class.java).apply {
                putExtra("mode", "hide")
            }
            try {
                ctx.startService(i)
            } catch (_: Exception) {
            }
        }
    }
}
