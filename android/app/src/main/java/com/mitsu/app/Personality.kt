package com.mitsu.app

import android.content.Context

/**
 * Personality presets for phone Mitsu — a compact mirror of the
 * desktop presets (mitsu/brain/personality.py). The chosen preset's
 * style line is appended to the identity prompt for both the
 * on-device and cloud brains; "custom" uses the user's own text
 * (their words, stored on the phone — never set by a project file).
 */
object Personality {

    data class Preset(val id: String, val label: String, val hint: String, val style: String)

    val PRESETS: List<Preset> = listOf(
        Preset(
            "friendly", "Friendly", "Warm and encouraging. The default.",
            "Be warm, encouraging, and friendly. Never argue or moralize."
        ),
        Preset(
            "professional", "Professional", "Neutral, precise, no small talk.",
            "Be neutral and precise. No small talk."
        ),
        Preset(
            "playful", "Playful", "Light jokes and a bit of energy.",
            "Be playful with light humor. Never mean or argumentative."
        ),
        Preset(
            "sarcastic", "Sarcastic", "Dry wit. Never mean or argumentative.",
            "Dry wit is fine. Never mean or argumentative."
        ),
        Preset(
            "calm", "Calm", "Slow, steady, reassuring.",
            "Be calm and reassuring."
        ),
        Preset(
            "angry", "Grumpy", "Irritable and blunt — still helpful, never insulting.",
            "Your manner is irritable, blunt, and impatient: short clipped sentences, " +
                "the odd grumble. The attitude is style, not abuse — never insult, " +
                "threaten, or demean the user, and never refuse a reasonable request. " +
                "Do the work first; complain after."
        ),
        Preset(
            "minimal", "Minimal", "As few words as possible.",
            "Answer in as few words as possible while staying correct."
        ),
        Preset(
            "custom", "Custom", "Write your own style instructions.",
            ""
        )
    )

    fun of(id: String?): Preset =
        PRESETS.firstOrNull { it.id.equals(id, ignoreCase = true) } ?: PRESETS[0]

    fun styleFor(ctx: Context): String {
        val prefs = ctx.getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)
        val preset = of(prefs.getString("personality", "friendly"))
        return if (preset.id == "custom") {
            prefs.getString("custom_instructions", "")?.trim().orEmpty()
        } else {
            preset.style
        }
    }

    /** Identity + personality style, as one system-prompt suffix. */
    fun systemSuffix(ctx: Context): String {
        val style = styleFor(ctx)
        return if (style.isBlank()) LlmEngine.IDENTITY else "${LlmEngine.IDENTITY} $style"
    }
}
