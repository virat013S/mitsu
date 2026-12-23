package com.mitsu.app

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraManager
import android.media.AudioManager
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.provider.AlarmClock
import android.provider.ContactsContract
import android.provider.MediaStore
import android.provider.Settings
import android.telephony.SmsManager
import java.util.Calendar
import kotlin.math.abs

/**
 * Deterministic phone commands ("call Mom", "message Ravi running late",
 * "open WhatsApp", "torch on", "alarm at 7:30", "battery?", "calculate
 * 15% of 240") handled locally before the LLM sees the text — the same
 * Jarvis-style split the desktop agent uses (deterministic first).
 * Returns a spoken reply when a command matched, or null to fall through.
 */
object PhoneActions {

    fun handle(activity: Activity, raw: String): String? {
        val text = raw.trim()
        val low = text.lowercase()

        // --- information -------------------------------------------------
        if (low == "time" || low == "what time is it" || low.startsWith("current time")) {
            val cal = Calendar.getInstance()
            return "It's %d:%02d.".format(cal.get(Calendar.HOUR_OF_DAY), cal.get(Calendar.MINUTE))
        }
        if (low == "date" || low == "what date is it" || low == "today") {
            val cal = Calendar.getInstance()
            val months = arrayOf(
                "January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"
            )
            return "Today is %s %d, %d.".format(
                months[cal.get(Calendar.MONTH)], cal.get(Calendar.DAY_OF_MONTH),
                cal.get(Calendar.YEAR))
        }
        if (low.contains("battery")) {
            val bm = activity.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
            val pct = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
            return if (pct >= 0) "Battery is at $pct percent." else "Battery level unknown."
        }
        if (low.startsWith("calculate ") || low.startsWith("calc ")) {
            val expr = text.substringAfter(" ").trim()
            return try {
                "That's ${formatCalc(evalCalc(expr))}."
            } catch (_: Exception) {
                null
            }
        }
        if (low.contains("notification")) {
            val notes = MitsuNotificationListener.latest(activity)
            if (notes.isEmpty()) {
                return "I can't see any notifications right now. " +
                    "Enable Notification access for Mitsu in Settings if you want me to read them."
            }
            return "Latest notifications:\n" + notes.take(8).joinToString("\n") { "• $it" }
        }
        if (low.contains("what's on my screen") || low == "read screen" ||
            low == "read my screen" || low.contains("read the screen")
        ) {
            val svc = MitsuAccessibilityService.instance
                ?: return "Screen reading needs the Mitsu accessibility service. " +
                    "Enable it in Settings → Accessibility."
            val shown = svc.screenText().trim()
            return if (shown.isBlank()) "I couldn't read anything on the screen right now."
            else "On screen now:\n" + shown.take(1200)
        }

        // --- torch ---------------------------------------------------------
        if (low == "torch on" || low == "turn on torch" || low == "flashlight on" ||
            low == "turn the torch on"
        ) {
            return setTorch(activity, true)
        }
        if (low == "torch off" || low == "turn off torch" || low == "flashlight off" ||
            low == "turn the torch off"
        ) {
            return setTorch(activity, false)
        }

        // --- volume ----------------------------------------------------------
        val am = activity.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        if (low == "volume up" || low == "turn volume up") {
            am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_RAISE, AudioManager.FLAG_SHOW_UI)
            return "Volume up."
        }
        if (low == "volume down" || low == "turn volume down") {
            am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_LOWER, AudioManager.FLAG_SHOW_UI)
            return "Volume down."
        }
        if (low == "mute" || low == "volume mute") {
            am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_MUTE, AudioManager.FLAG_SHOW_UI)
            return "Muted."
        }
        if (low.startsWith("brightness")) {
            return setBrightness(activity, low)
        }

        // --- alarm -----------------------------------------------------------
        val alarmMatch = Regex("""alarm(?:\s+at)?\s+(\d{1,2})[:.](\d{2})(?:\s+(.*))?""").find(low)
        if (alarmMatch != null) {
            val hour = alarmMatch.groupValues[1].toIntOrNull() ?: 0
            val min = alarmMatch.groupValues[2].toIntOrNull() ?: 0
            val label = alarmMatch.groupValues.getOrNull(3)?.trim()?.takeIf { it.isNotEmpty() }
                ?: "Alarm"
            val intent = Intent(AlarmClock.ACTION_SET_ALARM).apply {
                putExtra(AlarmClock.EXTRA_HOUR, hour)
                putExtra(AlarmClock.EXTRA_MINUTES, min)
                putExtra(AlarmClock.EXTRA_MESSAGE, label)
                putExtra(AlarmClock.EXTRA_SKIP_UI, false)
            }
            return try {
                activity.startActivity(intent)
                "Alarm set for %d:%02d — %s.".format(hour, min, label)
            } catch (_: Exception) {
                "No clock app could take that alarm."
            }
        }

        // --- camera ------------------------------------------------------------
        if (low == "take a photo" || low == "take photo" || low == "open camera") {
            return try {
                activity.startActivity(Intent(MediaStore.ACTION_IMAGE_CAPTURE))
                "Camera opened."
            } catch (_: Exception) {
                "No camera app found."
            }
        }

        // --- tap / type via accessibility --------------------------------------
        if (low.startsWith("tap ")) {
            val what = text.substring(4).trim()
            val svc = MitsuAccessibilityService.instance
                ?: return "Tapping needs the Mitsu accessibility service — enable it in Settings."
            return if (svc.tapByText(what)) "Tapped $what."
            else "I couldn't find anything called $what on screen."
        }
        if (low.startsWith("type ")) {
            val what = text.substring(5).trim()
            val svc = MitsuAccessibilityService.instance
                ?: return "Typing needs the Mitsu accessibility service — enable it in Settings."
            return if (svc.typeText(what)) "Typed it."
            else "No text field is focused right now — tap a field first, then say: type $what."
        }

        // --- call / message ------------------------------------------------------
        val callMatch = Regex("""(?:call|phone)\s+(.+)""").find(low)
        if (callMatch != null && !low.contains("call me")) {
            return doCall(activity, callMatch.groupValues[1].trim())
        }
        val msgMatch = Regex("""(?:message|text|sms)\s+(.+?)\s+(.+)""").find(text.lowercase())
        if (msgMatch != null) {
            val who = msgMatch.groupValues[1].trim()
            val body = text.substring(text.lowercase().indexOf(who.lowercase()) + who.length).trim()
            return doMessage(activity, who, body)
        }

        // --- open app --------------------------------------------------------------
        val openMatch = Regex("""(?:open|launch|start)\s+(.+)""").find(low)
        if (openMatch != null) {
            val query = openMatch.groupValues[1].trim()
            val pkg = findApp(activity, query)
            if (pkg != null) {
                val intent = activity.packageManager.getLaunchIntentForPackage(pkg)
                if (intent != null) {
                    activity.startActivity(intent)
                    return "Opening $query."
                }
            }
            return "I couldn't find an app matching $query."
        }

        return null
    }

    // ------------------------------------------------------------------ helpers

    private fun setTorch(activity: Activity, on: Boolean): String {
        return try {
            val cm = activity.getSystemService(Context.CAMERA_SERVICE) as CameraManager
            var done = false
            for (id in cm.cameraIdList) {
                val flash = cm.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.FLASH_INFO_AVAILABLE) ?: false
                if (flash) {
                    cm.setTorchMode(id, on)
                    done = true
                    break
                }
            }
            if (done) "Torch ${if (on) "on" else "off"}."
            else "This phone has no flashlight I can control."
        } catch (t: Throwable) {
            "Couldn't ${if (on) "turn on" else "turn off"} the torch: ${t.message ?: "error"}"
        }
    }

    private fun setBrightness(activity: Activity, low: String): String {
        if (!Settings.System.canWrite(activity)) {
            try {
                activity.startActivity(
                    Intent(Settings.ACTION_MANAGE_WRITE_SETTINGS, Uri.parse("package:${activity.packageName}"))
                )
            } catch (_: Exception) {}
            return "Brightness control needs the 'modify system settings' permission — opened that settings page for you."
        }
        return try {
            val cur = Settings.System.getInt(
                activity.contentResolver, Settings.System.SCREEN_BRIGHTNESS, 100)
            val next = when {
                low.contains("up") || low.contains("increase") || low.contains("brighter") -> (cur + 40).coerceAtMost(255)
                low.contains("down") || low.contains("decrease") || low.contains("dimmer") -> (cur - 40).coerceAtLeast(10)
                else -> {
                    val m = Regex("""(\d+)""").find(low)
                    m?.groupValues?.get(1)?.toIntOrNull()?.let { (it * 255 / 100).coerceIn(10, 255) } ?: cur
                }
            }
            Settings.System.putInt(activity.contentResolver, Settings.System.SCREEN_BRIGHTNESS_MODE, 0)
            Settings.System.putInt(activity.contentResolver, Settings.System.SCREEN_BRIGHTNESS, next)
            "Brightness set to about ${next * 100 / 255} percent."
        } catch (t: Throwable) {
            "Couldn't change brightness: ${t.message ?: "error"}"
        }
    }

    private fun resolveNumber(activity: Activity, who: String): Pair<String, String>? {
        // Direct number?
        val digits = who.replace(" ", "").replace("-", "")
        if (digits.matches(Regex("""\+?\d{5,15}"""))) return who to digits
        if (activity.checkSelfPermission(Manifest.permission.READ_CONTACTS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return null
        }
        val cursor = activity.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            arrayOf(
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                ContactsContract.CommonDataKinds.Phone.NUMBER
            ),
            "${ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME} LIKE ?",
            arrayOf("%$who%"),
            null
        ) ?: return null
        cursor.use {
            if (it.moveToFirst()) {
                val name = it.getString(0) ?: who
                val num = it.getString(1) ?: return null
                return name to num
            }
        }
        return null
    }

    private fun doCall(activity: Activity, who: String): String {
        val (name, number) = resolveNumber(activity, who)
            ?: return "I couldn't find a contact or number for $who. " +
                "Grant Contacts permission in Settings, or say the number."
        return try {
            if (activity.checkSelfPermission(Manifest.permission.CALL_PHONE) ==
                PackageManager.PERMISSION_GRANTED
            ) {
                activity.startActivity(Intent(Intent.ACTION_CALL, Uri.parse("tel:$number")))
                "Calling $name."
            } else {
                activity.requestPermissions(arrayOf(Manifest.permission.CALL_PHONE), 41)
                activity.startActivity(Intent(Intent.ACTION_DIAL, Uri.parse("tel:$number")))
                "Opening the dialer for $name — tap call (grant phone permission and I'll dial directly)."
            }
        } catch (t: Throwable) {
            "Couldn't place the call: ${t.message ?: "error"}"
        }
    }

    private fun doMessage(activity: Activity, whoRaw: String, body: String): String {
        val who = whoRaw.trim().trim(',', ':')
        val cleanBody = body.trim().trimStart(':', ',')
        if (cleanBody.isBlank()) return "Say it like: message Mom running late."
        val (name, number) = resolveNumber(activity, who)
            ?: return "I couldn't find a contact or number for $who."
        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val sm = activity.getSystemService(SmsManager::class.java)
                sm?.sendTextMessage(number, null, cleanBody, null, null)
            } else {
                @Suppress("DEPRECATION")
                SmsManager.getDefault().sendTextMessage(number, null, cleanBody, null, null)
            }
            "Message sent to $name."
        } catch (_: SecurityException) {
            activity.requestPermissions(arrayOf(Manifest.permission.SEND_SMS), 42)
            try {
                val intent = Intent(Intent.ACTION_SENDTO, Uri.parse("smsto:$number"))
                    .putExtra("sms_body", cleanBody)
                activity.startActivity(intent)
                "Opened your messaging app for $name — grant SMS permission and I'll send directly."
            } catch (t: Throwable) {
                "Couldn't message $name: ${t.message ?: "error"}"
            }
        } catch (t: Throwable) {
            "Couldn't message $name: ${t.message ?: "error"}"
        }
    }

    private fun findApp(activity: Activity, query: String): String? {
        val pm = activity.packageManager
        val main = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val apps = pm.queryIntentActivities(main, 0)
        val exact = apps.firstOrNull {
            it.loadLabel(pm).toString().equals(query, ignoreCase = true)
        }
        if (exact != null) return exact.activityInfo?.packageName
        val partial = apps.firstOrNull {
            it.loadLabel(pm).toString().contains(query, ignoreCase = true)
        }
        return partial?.activityInfo?.packageName
    }

    // ------------------------------------------------------------- calculator

    private fun formatCalc(v: Double): String {
        if (v.isNaN() || v.isInfinite()) throw IllegalArgumentException("bad result")
        return if (abs(v - Math.round(v)) < 1e-9) Math.round(v).toString()
        else "%.6f".format(v).trimEnd('0').trimEnd('.')
    }

    private fun evalCalc(exprRaw: String): Double {
        val expr = exprRaw.replace(" ", "").replace(",", "").replace("x", "*")
            .replace("×", "*").replace("÷", "/")
        require(expr.matches(Regex("""[0-9+\-*/().]+"""))) { "bad characters" }
        val p = CalcParser(expr)
        val v = p.parseExpr()
        require(p.atEnd()) { "trailing input" }
        return v
    }

    private class CalcParser(private val s: String) {
        private var i = 0
        fun atEnd() = i >= s.length
        fun parseExpr(): Double {
            var v = parseTerm()
            while (i < s.length && (s[i] == '+' || s[i] == '-')) {
                val op = s[i++]
                val rhs = parseTerm()
                v = if (op == '+') v + rhs else v - rhs
            }
            return v
        }
        private fun parseTerm(): Double {
            var v = parseFactor()
            while (i < s.length && (s[i] == '*' || s[i] == '/')) {
                val op = s[i++]
                val rhs = parseFactor()
                v = if (op == '*') v * rhs else {
                    require(rhs != 0.0) { "division by zero" }
                    v / rhs
                }
            }
            return v
        }
        private fun parseFactor(): Double {
            if (i < s.length && s[i] == '-') { i++; return -parseFactor() }
            if (i < s.length && s[i] == '(') {
                i++
                val v = parseExpr()
                require(i < s.length && s[i] == ')') { "missing )" }
                i++
                return v
            }
            val start = i
            while (i < s.length && (s[i].isDigit() || s[i] == '.')) i++
            require(i > start) { "number expected" }
            return s.substring(start, i).toDouble()
        }
    }
}
