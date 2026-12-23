package com.mitsu.app

import android.content.Context
import android.graphics.Color

/**
 * Desktop-parity accent palettes (Settings → Looks on desktop).
 * The Android app follows the same choices — blue by default,
 * never a hardcoded purple.
 */
object Accent {

    data class Palette(
        val name: String,
        val label: String,
        val accent: Int,
        val accent2: Int,
        val deep: Int
    )

    private fun c(hex: String): Int = Color.parseColor(hex)

    val ALL: List<Palette> = listOf(
        Palette("blue", "Blue", c("#4c9aff"), c("#7db9ff"), c("#2563eb")),
        Palette("sky", "Sky", c("#38bdf8"), c("#7dd3fc"), c("#0284c7")),
        Palette("indigo", "Indigo", c("#818cf8"), c("#a5b4fc"), c("#4f46e5")),
        Palette("violet", "Violet", c("#a78bfa"), c("#c4b5fd"), c("#7c3aed")),
        Palette("emerald", "Emerald", c("#34d399"), c("#6ee7b7"), c("#059669")),
        Palette("rose", "Rose", c("#fb7185"), c("#fda4af"), c("#e11d48"))
    )

    fun of(name: String?): Palette =
        ALL.firstOrNull { it.name.equals(name, ignoreCase = true) } ?: ALL[0]

    fun current(ctx: Context): Palette {
        val prefs = ctx.getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)
        return of(prefs.getString("accent", "blue"))
    }

    fun save(ctx: Context, palette: Palette) {
        ctx.getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)
            .edit().putString("accent", palette.name).apply()
    }
}
