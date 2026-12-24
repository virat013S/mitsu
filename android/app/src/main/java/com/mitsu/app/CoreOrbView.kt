package com.mitsu.app

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.Shader
import android.util.AttributeSet
import android.view.View
import android.view.animation.LinearInterpolator

/**
 * The Mitsu core: a glowing orb with orbiting rings and a sparkle
 * heart, drawn in the user's chosen accent color (never fixed purple).
 * Slowly rotates its orbit dots; pulses gently like the desktop orb.
 */
class CoreOrbView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null
) : View(context, attrs) {

    var accentColor: Int = Color.parseColor("#4c9aff")
        set(value) {
            field = value
            invalidate()
        }
    var accent2Color: Int = Color.parseColor("#7db9ff")
        set(value) {
            field = value
            invalidate()
        }
    var deepColor: Int = Color.parseColor("#2563eb")
        set(value) {
            field = value
            invalidate()
        }

    private var angle = 0f
    private var animator: ValueAnimator? = null
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)

    private var tick = 0

    fun startAnim() {
        if (animator == null && isAttachedToWindow) {
            animator = ValueAnimator.ofFloat(0f, 360f).apply {
                duration = 9000
                repeatCount = ValueAnimator.INFINITE
                repeatMode = ValueAnimator.RESTART
                interpolator = LinearInterpolator()
                addUpdateListener {
                    angle = it.animatedValue as Float
                    if (++tick % 6 == 0) invalidate()
                }
                start()
            }
        }
    }

    fun stopAnim() {
        animator?.cancel()
        animator = null
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (animator == null) {
            animator = ValueAnimator.ofFloat(0f, 360f).apply {
                duration = 9000
                repeatCount = ValueAnimator.INFINITE
                repeatMode = ValueAnimator.RESTART
                interpolator = LinearInterpolator()
                addUpdateListener {
                    angle = it.animatedValue as Float
                    // Throttle redraws (~20fps): the rotation is slow and
                    // this avoids burning a core on continuous invalidation.
                    if (++tick % 6 == 0) invalidate()
                }
                start()
            }
        }
    }

    override fun onDetachedFromWindow() {
        animator?.cancel()
        animator = null
        super.onDetachedFromWindow()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val cx = width / 2f
        val cy = height / 2f
        val r = minOf(width, height) * 0.46f
        if (r <= 0f) return

        // Outer glow (kept inside the view bounds so it stays a halo,
        // not a filled square)
        paint.style = Paint.Style.FILL
        paint.shader = RadialGradient(
            cx, cy, r * 1.05f,
            intArrayOf(Color.argb(44, Color.red(accentColor), Color.green(accentColor), Color.blue(accentColor)), Color.TRANSPARENT),
            null, Shader.TileMode.CLAMP
        )
        canvas.drawCircle(cx, cy, r * 1.05f, paint)
        paint.shader = null

        // Dark core disc
        paint.color = Color.parseColor("#0d1117")
        canvas.drawCircle(cx, cy, r * 0.82f, paint)

        // Rings
        paint.style = Paint.Style.STROKE
        paint.strokeWidth = r * 0.045f
        paint.color = accentColor
        paint.alpha = 220
        canvas.drawCircle(cx, cy, r * 0.78f, paint)
        paint.color = accent2Color
        paint.alpha = 150
        canvas.drawCircle(cx, cy, r * 0.60f, paint)

        // Orbiting dots on the outer ring (two, opposite sides)
        paint.style = Paint.Style.FILL
        paint.alpha = 255
        paint.color = accent2Color
        for (extra in floatArrayOf(0f, 180f)) {
            val rad = Math.toRadians((angle + extra).toDouble())
            val x = cx + (r * 0.78f) * Math.cos(rad).toFloat()
            val y = cy + (r * 0.78f) * Math.sin(rad).toFloat()
            canvas.drawCircle(x, y, r * 0.07f, paint)
        }
        // One small satellite inside the second ring
        run {
            val rad = Math.toRadians((angle * 1.6f + 70f).toDouble())
            val x = cx + (r * 0.60f) * Math.cos(rad).toFloat()
            val y = cy + (r * 0.60f) * Math.sin(rad).toFloat()
            paint.color = accentColor
            canvas.drawCircle(x, y, r * 0.045f, paint)
        }

        // Inner core gradient disc
        paint.shader = RadialGradient(
            cx - r * 0.1f, cy - r * 0.12f, r * 0.42f,
            intArrayOf(accent2Color, deepColor),
            null, Shader.TileMode.CLAMP
        )
        canvas.drawCircle(cx, cy, r * 0.34f, paint)
        paint.shader = null

        // Sparkle (four-point star) at the heart
        val s = r * 0.17f
        val star = Path().apply {
            moveTo(cx, cy - s)
            quadTo(cx, cy, cx + s, cy)
            quadTo(cx, cy, cx, cy + s)
            quadTo(cx, cy, cx - s, cy)
            quadTo(cx, cy, cx, cy - s)
            close()
        }
        paint.color = Color.WHITE
        canvas.drawPath(star, paint)
    }
}
