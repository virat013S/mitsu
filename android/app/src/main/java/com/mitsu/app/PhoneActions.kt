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

    /** Start an activity from Activity or service context alike. */
    private fun start(ctx: Context, intent: Intent) {
        if (ctx !is Activity) intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        ctx.startActivity(intent)
    }

    private fun requestPerm(ctx: Context, perm: String, code: Int) {
        if (ctx is Activity) {
            ctx.requestPermissions(arrayOf(perm), code)
        } else {
            try {
                start(ctx, Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:${ctx.packageName}")))
            } catch (_: Exception) {}
        }
    }

    fun handle(ctx: Context, raw: String): String? {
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
            val bm = ctx.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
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
            val notes = MitsuNotificationListener.latest(ctx)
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
            return setTorch(ctx, true)
        }
        if (low == "torch off" || low == "turn off torch" || low == "flashlight off" ||
            low == "turn the torch off"
        ) {
            return setTorch(ctx, false)
        }

        // --- volume ----------------------------------------------------------
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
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
            return setBrightness(ctx, low)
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
                start(ctx, intent)
                "Alarm set for %d:%02d — %s.".format(hour, min, label)
            } catch (_: Exception) {
                "No clock app could take that alarm."
            }
        }

        // --- lock screen -----------------------------------------------------
        if (Regex("""^lock(\s+the)?\s+(screen|phone)$""").matches(low) ||
            low == "lock the screen" || low == "lock screen" ||
            low == "lock my phone" || low == "lock my screen" ||
            low == "lock the phone"
        ) {
            return lockScreen(ctx)
        }

        // --- camera ------------------------------------------------------------
        if (low == "take a photo" || low == "take photo" || low == "open camera") {
            return openCamera(ctx)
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
            return doCall(ctx, callMatch.groupValues[1].trim())
        }
        val msgMatch = Regex("""(?:message|text|sms)\s+(.+?)\s+(.+)""").find(text.lowercase())
        if (msgMatch != null) {
            val who = msgMatch.groupValues[1].trim()
            val body = text.substring(text.lowercase().indexOf(who.lowercase()) + who.length).trim()
            return doMessage(ctx, who, body)
        }

        // --- open app --------------------------------------------------------------
        val openMatch = Regex("""(?:open|launch|start)\s+(.+)""").find(low)
        if (openMatch != null) {
            val query = openMatch.groupValues[1].trim()
            val pkg = findApp(ctx, query)
            if (pkg != null) {
                val intent = ctx.packageManager.getLaunchIntentForPackage(pkg)
                if (intent != null) {
                    start(ctx, intent)
                    return "Opening $query."
                }
            }
            return "I couldn't find an app matching $query."
        }

        return null
    }

    private fun lockScreen(ctx: Context): String {
        // 1) Accessibility global action (needs Mitsu's accessibility service on).
        val svc = MitsuAccessibilityService.instance
        if (svc != null && svc.lockScreen()) {
            return "Locking your screen now."
        }
        // 2) Device admin force-lock (needs the user-approved admin activation).
        try {
            val dpm = ctx.getSystemService(Context.DEVICE_POLICY_SERVICE)
                as android.app.admin.DevicePolicyManager
            val admin = android.content.ComponentName(ctx, LockAdminReceiver::class.java)
            if (dpm.isAdminActive(admin)) {
                dpm.lockNow()
                return "Locking your screen now."
            }
        } catch (_: Exception) {
        }
        // 3) Ask once via the system device-admin prompt (user approves there);
        //    after activating, "lock the screen" works from anywhere.
        try {
            val admin = android.content.ComponentName(ctx, LockAdminReceiver::class.java)
            val intent = Intent(android.app.admin.DevicePolicyManager.ACTION_ADD_DEVICE_ADMIN).apply {
                putExtra(android.app.admin.DevicePolicyManager.EXTRA_DEVICE_ADMIN, admin)
                putExtra(
                    android.app.admin.DevicePolicyManager.EXTRA_ADD_EXPLANATION,
                    "Lets Mitsu lock your screen when you say “Hey Mitsu, lock the screen”. " +
                        "It can only lock — nothing else."
                )
            }
            start(ctx, intent)
            return "Lock needs one approval first — tap Activate on the system screen, " +
                "then say “lock the screen” again. (Or enable Mitsu in Settings → Accessibility.)"
        } catch (_: Exception) {
            return "I can't lock the screen yet. Enable Mitsu in Settings → Accessibility, " +
                "or activate Mitsu as a device admin in Settings → Security → Device admins."
        }
    }

    private fun openCamera(ctx: Context): String {
        // 1) Standard capture intent (resolves via <queries> on Android 11+).
        try {
            start(ctx, Intent(MediaStore.ACTION_IMAGE_CAPTURE))
            return "Camera opened — take your shot there."
        } catch (_: Exception) {
        }
        // 2) Known camera packages per OEM.
        val pkgs = listOf(
            "com.android.camera2", "com.google.android.GoogleCamera",
            "org.codeaurora.snapcam", "com.vivo.camera",
            "com.oppo.camera", "com.coloros.camera",
            "com.samsung.android.camera", "com.oneplus.camera",
            "com.huawei.camera", "com.xiaomi.camera"
        )
        for (pkg in pkgs) {
            val intent = ctx.packageManager.getLaunchIntentForPackage(pkg)
            if (intent != null) {
                return try {
                    start(ctx, intent)
                    "Camera opened."
                } catch (_: Exception) {
                    null
                } ?: continue
            }
        }
        return "No camera app could be opened on this phone. " +
            "Open your camera app manually, or grant Mitsu the Camera permission in Settings."
    }

    // ------------------------------------------------------------------ helpers

    private fun setTorch(ctx: Context, on: Boolean): String {
        return try {
            val cm = ctx.getSystemService(Context.CAMERA_SERVICE) as CameraManager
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

    private fun setBrightness(ctx: Context, low: String): String {
        if (!Settings.System.canWrite(ctx)) {
            try {
                start(ctx, 
                    Intent(Settings.ACTION_MANAGE_WRITE_SETTINGS, Uri.parse("package:${ctx.packageName}"))
                )
            } catch (_: Exception) {}
            return "Brightness control needs the 'modify system settings' permission — opened that settings page for you."
        }
        return try {
            val cur = Settings.System.getInt(
                ctx.contentResolver, Settings.System.SCREEN_BRIGHTNESS, 100)
            val next = when {
                low.contains("up") || low.contains("increase") || low.contains("brighter") -> (cur + 40).coerceAtMost(255)
                low.contains("down") || low.contains("decrease") || low.contains("dimmer") -> (cur - 40).coerceAtLeast(10)
                else -> {
                    val m = Regex("""(\d+)""").find(low)
                    m?.groupValues?.get(1)?.toIntOrNull()?.let { (it * 255 / 100).coerceIn(10, 255) } ?: cur
                }
            }
            Settings.System.putInt(ctx.contentResolver, Settings.System.SCREEN_BRIGHTNESS_MODE, 0)
            Settings.System.putInt(ctx.contentResolver, Settings.System.SCREEN_BRIGHTNESS, next)
            "Brightness set to about ${next * 100 / 255} percent."
        } catch (t: Throwable) {
            "Couldn't change brightness: ${t.message ?: "error"}"
        }
    }

    private fun resolveNumber(ctx: Context, who: String): Pair<String, String>? {
        // Direct number?
        val digits = who.replace(" ", "").replace("-", "")
        if (digits.matches(Regex("""\+?\d{5,15}"""))) return who to digits
        if (ctx.checkSelfPermission(Manifest.permission.READ_CONTACTS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return null
        }
        val want = who.lowercase().trim()
        // Exact-ish LIKE match first.
        val likeCursor = ctx.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            arrayOf(
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                ContactsContract.CommonDataKinds.Phone.NUMBER
            ),
            "${ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME} LIKE ?",
            arrayOf("%$who%"),
            null
        )
        likeCursor?.use {
            if (it.moveToFirst()) {
                val name = it.getString(0) ?: who
                val num = it.getString(1) ?: return null
                return name to num
            }
        }
        // Fuzzy fallback: speech recognition mangles names ("Dad" heard as
        // "dead", "Mom" as "mum"). Pick the closest contact by edit
        // distance, comparing both the full name and its first word.
        val cursor = ctx.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            arrayOf(
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                ContactsContract.CommonDataKinds.Phone.NUMBER
            ),
            null, null, null
        ) ?: return null
        var bestName: String? = null
        var bestNum: String? = null
        var bestDist = Int.MAX_VALUE
        cursor.use {
            while (it.moveToNext()) {
                val name = it.getString(0)?.trim().orEmpty()
                val num = it.getString(1)?.trim().orEmpty()
                if (name.isEmpty() || num.isEmpty()) continue
                val lower = name.lowercase()
                val first = lower.split(" ").firstOrNull().orEmpty()
                val dist = minOf(editDistance(want, lower), editDistance(want, first))
                if (dist < bestDist) {
                    bestDist = dist
                    bestName = name
                    bestNum = num
                }
            }
        }
        val threshold = if (want.length <= 4) 1 else 2
        return if (bestName != null && bestDist <= threshold) {
            android.util.Log.i("PhoneActions", "fuzzy contact: '$who' -> '$bestName' (dist=$bestDist)")
            bestName!! to bestNum!!
        } else {
            null
        }
    }

    private fun editDistance(a: String, b: String): Int {
        val dp = Array(a.length + 1) { IntArray(b.length + 1) }
        for (i in 0..a.length) dp[i][0] = i
        for (j in 0..b.length) dp[0][j] = j
        for (i in 1..a.length) {
            for (j in 1..b.length) {
                val cost = if (a[i - 1] == b[j - 1]) 0 else 1
                dp[i][j] = minOf(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
            }
        }
        return dp[a.length][b.length]
    }

    private fun doCall(ctx: Context, who: String): String {
        val (name, number) = resolveNumber(ctx, who)
            ?: return "I couldn't find a contact or number for $who. " +
                "Grant Contacts permission in Settings, or say the number."
        return try {
            if (ctx.checkSelfPermission(Manifest.permission.CALL_PHONE) ==
                PackageManager.PERMISSION_GRANTED
            ) {
                start(ctx, Intent(Intent.ACTION_CALL, Uri.parse("tel:$number")))
                "Calling $name."
            } else {
                requestPerm(ctx, Manifest.permission.CALL_PHONE, 41)
                start(ctx, Intent(Intent.ACTION_DIAL, Uri.parse("tel:$number")))
                "Opening the dialer for $name — tap call (grant phone permission and I'll dial directly)."
            }
        } catch (t: Throwable) {
            "Couldn't place the call: ${t.message ?: "error"}"
        }
    }

    private fun doMessage(ctx: Context, whoRaw: String, body: String): String {
        val who = whoRaw.trim().trim(',', ':')
        val cleanBody = body.trim().trimStart(':', ',')
        if (cleanBody.isBlank()) return "Say it like: message Mom running late."
        val (name, number) = resolveNumber(ctx, who)
            ?: return "I couldn't find a contact or number for $who."
        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val sm = ctx.getSystemService(SmsManager::class.java)
                sm?.sendTextMessage(number, null, cleanBody, null, null)
            } else {
                @Suppress("DEPRECATION")
                SmsManager.getDefault().sendTextMessage(number, null, cleanBody, null, null)
            }
            "Message sent to $name."
        } catch (_: SecurityException) {
            requestPerm(ctx, Manifest.permission.SEND_SMS, 42)
            try {
                val intent = Intent(Intent.ACTION_SENDTO, Uri.parse("smsto:$number"))
                    .putExtra("sms_body", cleanBody)
                start(ctx, intent)
                "Opened your messaging app for $name — grant SMS permission and I'll send directly."
            } catch (t: Throwable) {
                "Couldn't message $name: ${t.message ?: "error"}"
            }
        } catch (t: Throwable) {
            "Couldn't message $name: ${t.message ?: "error"}"
        }
    }

    private fun findApp(ctx: Context, query: String): String? {
        val pm = ctx.packageManager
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
