package com.mitsu.app

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.util.AttributeSet
import android.view.View
import kotlin.math.abs
import kotlin.math.sin

/** Small animated audio-waveform bars (voice card decoration). */
class WaveView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null
) : View(context, attrs) {

    var accentColor: Int = Color.parseColor("#4c9aff")
        set(value) {
            field = value
            invalidate()
        }

    private var phase = 0f
    private var animator: ValueAnimator? = null
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val bars = 18

    private var tick = 0

    fun startAnim() {
        if (animator == null && isAttachedToWindow) {
            animator = ValueAnimator.ofFloat(0f, 1f).apply {
                duration = 1400
                repeatCount = ValueAnimator.INFINITE
                repeatMode = ValueAnimator.REVERSE
                addUpdateListener {
                    phase = (it.animatedValue as Float) * 6.28318f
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
            animator = ValueAnimator.ofFloat(0f, 1f).apply {
                duration = 1400
                repeatCount = ValueAnimator.INFINITE
                repeatMode = ValueAnimator.REVERSE
                addUpdateListener {
                    phase = (it.animatedValue as Float) * 6.28318f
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
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        paint.style = Paint.Style.FILL
        val slot = w / bars
        val barW = slot * 0.42f
        for (i in 0 until bars) {
            val env = abs(sin(phase + i * 0.55f)) * 0.65f +
                abs(sin(phase * 1.7f + i * 1.3f)) * 0.35f
            val bh = (h * 0.14f) + (h * 0.78f) * env.coerceIn(0f, 1f)
            val x = i * slot + (slot - barW) / 2f
            val y = (h - bh) / 2f
            paint.color = accentColor
            paint.alpha = (150 + 105 * env).toInt().coerceIn(0, 255)
            canvas.drawRoundRect(x, y, x + barW, y + bh, barW / 2f, barW / 2f, paint)
        }
    }
}
