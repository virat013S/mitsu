package com.mitsu.app

import android.animation.AnimatorSet
import android.animation.ObjectAnimator
import android.Manifest
import android.app.ActivityManager
import android.content.BroadcastReceiver
import android.content.res.ColorStateList
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.view.animation.AnimationUtils
import android.view.inputmethod.EditorInfo
import android.widget.CheckBox
import android.widget.Toast
import com.google.android.material.bottomnavigation.BottomNavigationView
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ArrayAdapter
import android.widget.RadioGroup
import android.widget.Spinner
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.Switch
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.zip.ZipInputStream

class MainActivity : AppCompatActivity() {

    private val engine = LlmEngine()
    private val voice by lazy { Voice(this) }
    private var sessions: MutableList<ChatSession> = mutableListOf()
    private var current: ChatSession? = null

    private lateinit var msgList: LinearLayout
    private lateinit var msgScroll: ScrollView
    private lateinit var inputText: EditText
    private lateinit var engineStatus: TextView
    private lateinit var chatTitle: TextView
    private lateinit var modelsList: LinearLayout
    private lateinit var modelStatus: TextView

    private var wakeReceiver: BroadcastReceiver? = null
    private var pendingWakeListen = false
    private var pendingTranscript: String? = null
    private lateinit var statusPill: TextView
    private var orbAnimator: AnimatorSet? = null
    private var thinkingAnimator: ObjectAnimator? = null
    private var thinkingView: TextView? = null

    // --------------------------------------------------------------- lifecycle

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        // Back: close the desktop web view first, then go Home; only exit
        // the app when already on Home.
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val webPane = findViewById<View>(R.id.webPane)
                if (webPane != null && webPane.visibility == View.VISIBLE) {
                    closeDesktopLink()
                    return
                }
                if (currentPane != 0) {
                    showPane(0)
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })
        bindViews()
        loadSessions()
        wireChat()
        wireNavigation()
        wireModels()
        wireSettings()
        wireHome()
        buildQuickRow()
        buildAccentRow()
        applyAccent(Accent.current(this), rerender = false)
        voice.onDoneSpeaking = {
            if (prefs().getBoolean("handsfree", false)) {
                runOnUiThread { startVoiceInput() }
            }
        }
        renderCurrentSession()
        logActivity("Mitsu started")
        // Attach/detach only AFTER all wiring: findViewById cannot see
        // views inside detached panes, and every wire* call above relies
        // on finding them while all panes are still in the hierarchy.
        showPane(0)
        refreshModelRows()
        updateEngineStatus()
        // NOTE: no auto-load of the on-device model at startup — loading
        // hundreds of MB into RAM during launch made the UI freeze.
        // Models load on demand from the Models tab.
        syncWakeSwitchFromService()
        registerWakeReceiver()
        if (intent?.getBooleanExtra(EXTRA_WAKE, false) == true) {
            pendingWakeListen = true
        }
        intent?.getStringExtra(WakeWordService.EXTRA_TRANSCRIPT)?.takeIf { it.isNotBlank() }?.let {
            pendingTranscript = it
        }
        // Resume always-on listening if the user left it on (e.g. after the
        // process was killed and they reopen Mitsu).
        if (prefs().getBoolean("wake_enabled", false) &&
            WakeWordService.isModelReady(this) &&
            !WakeWordService.isRunning(this) &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
        ) {
            startWakeService()
        }
        if (!prefs().getBoolean("setup_done", false)) {
            window.decorView.post { showFirstRunSetup() }
        } else if (savedInstanceState == null) {
            // Fresh launch: say the greeting out loud once.
            window.decorView.postDelayed({ speakGreeting() }, 700)
        }
    }

    override fun onResume() {
        super.onResume()
        try {
            (findViewById<View>(R.id.coreOrb) as? CoreOrbView)?.startAnim()
            (findViewById<View>(R.id.waveView) as? WaveView)?.startAnim()
        } catch (_: Exception) {
        }
        if (pendingWakeListen) {
            pendingWakeListen = false
            startVoiceInput()
        }
        pendingTranscript?.let { text ->
            pendingTranscript = null
            sendUserText(text)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val text = intent.getStringExtra(WakeWordService.EXTRA_TRANSCRIPT)
        if (!text.isNullOrBlank()) {
            if (isResumedNow()) sendUserText(text) else pendingTranscript = text
        }
        if (intent.getBooleanExtra(EXTRA_WAKE, false)) {
            if (isResumedNow()) startVoiceInput() else pendingWakeListen = true
        }
    }

    override fun onStop() {
        try {
            (findViewById<View>(R.id.coreOrb) as? CoreOrbView)?.stopAnim()
            (findViewById<View>(R.id.waveView) as? WaveView)?.stopAnim()
        } catch (_: Exception) {
        }
        super.onStop()
    }

    override fun onRestoreInstanceState(savedInstanceState: Bundle) {
        super.onRestoreInstanceState(savedInstanceState)
        // Framework restores the bottom-nav selection after onCreate;
        // re-assert Home so highlight and visible pane never disagree.
        try {
            showPane(0)
        } catch (_: Exception) {
        }
    }

    override fun onDestroy() {
        try { orbAnimator?.cancel() } catch (_: Exception) {}
        try { thinkingAnimator?.cancel() } catch (_: Exception) {}
        wakeReceiver?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }
        wakeReceiver = null
        voice.shutdown()
        Thread { engine.unload() }.start()
        super.onDestroy()
    }

    private fun bindViews() {
        msgList = findViewById(R.id.msgList)
        msgScroll = findViewById(R.id.msgScroll)
        inputText = findViewById(R.id.inputText)
        engineStatus = findViewById(R.id.engineStatus)
        chatTitle = findViewById(R.id.chatTitle)
        statusPill = findViewById(R.id.statusPill)
        modelsList = findViewById(R.id.modelsList)
        modelStatus = TextView(this)
        modelStatus.setTextColor(Color.parseColor("#7db9ff"))
        modelStatus.setPadding(0, 12, 0, 4)
    }

    private fun prefs() = getSharedPreferences("mitsu_prefs", Context.MODE_PRIVATE)

    /** Time-of-day greeting with the user's name, e.g. "Good afternoon, Mitsuki!" */
    private fun greetingText(): String {
        val hour = java.util.Calendar.getInstance().get(java.util.Calendar.HOUR_OF_DAY)
        val greet = when (hour) {
            in 5..11 -> "Good morning"
            in 12..17 -> "Good afternoon"
            else -> "Good evening"
        }
        val name = prefs().getString("user_name", "")?.trim().orEmpty()
        return if (name.isNotEmpty()) "$greet, $name!" else "$greet!"
    }

    private fun speakGreeting() {
        if (!prefs().getBoolean("speak", true)) return
        voice.initTts()
        voice.speak("${greetingText()} What are we working on?")
    }

    // Cloud API key at rest: EncryptedSharedPreferences (AndroidKeyStore-backed),
    // falling back to plain private prefs if the keystore is unavailable.
    private val cloudSecrets by lazy {
        try {
            val master = MasterKey.Builder(this)
                .setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build()
            EncryptedSharedPreferences.create(
                this, "mitsu_cloud_secrets", master,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
            )
        } catch (_: Exception) {
            getSharedPreferences("mitsu_cloud_plain", Context.MODE_PRIVATE)
        }
    }

    private fun cloudMode(): Boolean = prefs().getBoolean("cloud_mode", false)
    private fun cloudBase(): String =
        prefs().getString("cloud_base", "https://text.pollinations.ai/openai")!!
    private fun cloudModel(): String =
        prefs().getString("cloud_model", "openai-fast")!!
    private fun cloudKey(): String =
        try { cloudSecrets.getString("cloud_key", "") ?: "" } catch (_: Exception) { "" }

    // ------------------------------------------------------------------- chat

    private fun wireChat() {
        findViewById<Button>(R.id.btnSend).setOnClickListener { submitInput() }
        findViewById<Button>(R.id.btnMic).setOnClickListener { startVoiceInput() }
        findViewById<Button>(R.id.btnNewChat).setOnClickListener {
            persistCurrent()
            val s = ChatSession()
            sessions.add(0, s)
            current = s
            renderCurrentSession()
            persistAll()
            addSystem("New chat started.")
        }
        findViewById<Button>(R.id.btnSessions).setOnClickListener { showSessions() }
        inputText.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_SEND) {
                submitInput()
                true
            } else false
        }
    }

    private fun submitInput() {
        val text = inputText.text.toString().trim()
        if (text.isEmpty()) return
        inputText.setText("")
        sendUserText(text)
    }


    // ------------------------------------------------------------ first run

    private fun showFirstRunSetup() {
        if (isFinishing || isDestroyed) return
        if (prefs().getBoolean("setup_done", false)) return
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(18), dp(10), dp(18), dp(6))
        }
        fun label(text: String) = TextView(this).apply {
            this.text = text
            textSize = 15f
            setTextColor(Color.parseColor("#e7e7ea"))
            setPadding(0, dp(14), 0, dp(6))
        }
        fun permButton(text: String, action: () -> Unit) = Button(this).apply {
            this.text = text
            setOnClickListener { action() }
        }
        box.addView(label("What should I call you?"))
        val nameInput = EditText(this).apply {
            hint = "Your name"
            setText(prefs().getString("user_name", "") ?: "")
        }
        box.addView(nameInput)

        box.addView(label("Personality"))
        val persGroup = RadioGroup(this)
        val persIds = mutableListOf<Int>()
        Personality.PRESETS.forEachIndexed { idx, preset ->
            val rb = android.widget.RadioButton(this).apply {
                text = "${preset.label} — ${preset.hint}"
                textSize = 14f
                setTextColor(Color.parseColor("#e7e7ea"))
                id = View.generateViewId()
            }
            persIds.add(rb.id)
            persGroup.addView(rb)
            if (preset.id == "friendly") persGroup.check(rb.id)
        }
        box.addView(persGroup)
        val customInput = EditText(this).apply {
            hint = "Custom personality instructions (only for Custom)"
            minLines = 2
            setText(prefs().getString("custom_instructions", "") ?: "")
        }
        box.addView(customInput)

        box.addView(label("When you say \u201CHey Mitsu\u201D, show:"))
        val styleGroup = RadioGroup(this)
        val styleLabels = listOf(
            "island" to "Dynamic Island pill (floating bubble)",
            "gemini" to "Gemini-style sheet (tall card)",
            "app" to "Open the full Mitsu app"
        )
        val styleIds = mutableListOf<Int>()
        styleLabels.forEach { (_, text) ->
            val rb = android.widget.RadioButton(this).apply {
                this.text = text
                textSize = 14f
                setTextColor(Color.parseColor("#e7e7ea"))
                id = View.generateViewId()
            }
            styleIds.add(rb.id)
            styleGroup.addView(rb)
        }
        styleGroup.check(styleIds[0])
        box.addView(styleGroup)

        val wakeSwitch = Switch(this).apply {
            text = "Always-on \u201CHey Mitsu\u201D listening (background)"
            isChecked = true
            setTextColor(Color.parseColor("#e7e7ea"))
        }
        box.addView(wakeSwitch)
        val cloudSwitch = Switch(this).apply {
            text = "Cloud AI answers (online, when no local model)"
            isChecked = true
            setTextColor(Color.parseColor("#e7e7ea"))
        }
        box.addView(cloudSwitch)

        box.addView(label("Permissions — optional, tap to grant:"))
        box.addView(permButton("Microphone (voice + wake word)") {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), 43)
        })
        box.addView(permButton("Floating island (display over apps)") {
            try {
                startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:$packageName")).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {}
        })
        box.addView(permButton("Battery: keep listening in background") {
            try {
                startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:$packageName")).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {}
        })
        box.addView(permButton("Accessibility (read screen, tap, type, lock)") {
            try {
                startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {}
        })
        box.addView(permButton("Notifications (read my notifications)") {
            try {
                startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {}
        })
        box.addView(label("You can change all of this anytime in Voice/Settings."))

        val scroll = ScrollView(this).apply { addView(box) }
        AlertDialog.Builder(this)
            .setTitle("Welcome to Mitsu")
            .setView(scroll)
            .setPositiveButton("Finish setup") { _, _ ->
                val name = nameInput.text.toString().trim().take(40)
                val persIdx = persIds.indexOf(persGroup.checkedRadioButtonId).coerceAtLeast(0)
                val preset = Personality.PRESETS.getOrElse(persIdx) { Personality.PRESETS[0] }
                val styleIdx = styleIds.indexOf(styleGroup.checkedRadioButtonId).coerceAtLeast(0)
                val style = styleLabels.getOrElse(styleIdx) { styleLabels[0] }.first
                prefs().edit()
                    .putString("user_name", name)
                    .putString("personality", preset.id)
                    .putString("custom_instructions", customInput.text.toString().trim())
                    .putString("wake_style", style)
                    .putBoolean("cloud_mode", cloudSwitch.isChecked)
                    .putBoolean("wake_enabled", wakeSwitch.isChecked)
                    .putBoolean("setup_done", true)
                    .apply()
                try {
                    val hour = java.util.Calendar.getInstance().get(java.util.Calendar.HOUR_OF_DAY)
                    val greet = when (hour) {
                        in 5..11 -> "Good morning"
                        in 12..17 -> "Good afternoon"
                        else -> "Good evening"
                    }
                    findViewById<TextView>(R.id.greetingText)?.text =
                        if (name.isNotEmpty()) "$greet, $name!" else "$greet!"
                } catch (_: Exception) {
                }
                updateCloudStatus()
                updateEngineStatus()
                syncWakeControls()
                if (wakeSwitch.isChecked) setWakeEnabled(true)
                logActivity("First-run setup done")
                Toast.makeText(this, "All set — say “Hey Mitsu” anytime", Toast.LENGTH_SHORT).show()
                speakGreeting()
            }
            .setNegativeButton("Skip for now") { _, _ ->
                prefs().edit().putBoolean("setup_done", true).apply()
            }
            .setCancelable(false)
            .show()
    }


    @Volatile private var pilotRunning = false

    private fun pilotGoalFrom(text: String): String? {
        val t = text.trim()
        val m = Regex(
            """^(?:pilot(?:\s+mode)?|drive\s+(?:my\s+)?phone|control\s+(?:my\s+)?phone)\s*[:\-]?\s+(.+)$""",
            RegexOption.IGNORE_CASE).find(t)
        return m?.groupValues?.get(1)?.trim()?.takeIf { it.isNotEmpty() }
    }

    /** Pilot loop: numbered screen -> model plan -> guarded steps ->
     *  re-read screen. Runs on a worker thread; risky clicks confirm. */
    private fun runPilot(goal: String) {
        val svc = MitsuAccessibilityService.instance
        if (svc == null) {
            finishAssistant(
                "Pilot needs Mitsu's accessibility service. Enable it in " +
                    "Settings \u2192 Accessibility (button below), then ask again.")
            return
        }
        if (!cloudMode() && engine.loadedPath == null) {
            finishAssistant(
                "Pilot needs a brain: turn on cloud AI in Settings or load " +
                    "an on-device model in Models first.")
            return
        }
        if (pilotRunning) {
            finishAssistant("Pilot is already running — say \u201Cstop\u201D to halt it.")
            return
        }
        pilotRunning = true
        val bubble = startThinking()
        val cloud = cloudMode()
        Thread {
            var doneText = ""
            var history = "Request: $goal"
            try {
                for (round in 1..PilotRunner.MAX_ROUNDS) {
                    if (!pilotRunning || svc.pilotStopRequested) {
                        doneText = "Pilot stopped — you have control again."
                        break
                    }
                    runOnUiThread { bubble.text = "\u25CF \u25CF \u25CF  \u00B7 pilot step $round" }
                    val screen = svc.pilotScreenText()
                    val prompt = history + "\n\nScreen:\n" + screen.take(3500)
                    val reply = if (cloud) {
                        CloudEngine.chatOnce(
                            cloudBase(), cloudKey(), cloudModel(),
                            listOf(
                                CloudEngine.Msg("system", PilotRunner.SYSTEM_PROMPT),
                                CloudEngine.Msg("user", prompt)))
                    } else {
                        engine.chatOnce(
                            (if (round == 1) prompt else prompt),
                            systemExtra = PilotRunner.SYSTEM_PROMPT)
                    }
                    val plan = PilotRunner.parsePlan(reply)
                    if (plan.isEmpty()) {
                        doneText = "Pilot couldn't plan a next step from that screen."
                        break
                    }
                    var acted = false
                    for ((kind, payload) in plan) {
                        if (!pilotRunning || svc.pilotStopRequested) {
                            doneText = "Pilot stopped — you have control again."
                            break
                        }
                        when (kind) {
                            "done" -> { doneText = payload.ifBlank { "Done." }; break }
                            "say" -> {
                                candidates(payload)
                                history += "\nMitsu said: $payload"
                            }
                            "open" -> {
                                val r = PhoneActions.handle(
                                    this@MainActivity, "open $payload")
                                history += "\nopen $payload -> ${r ?: "opened"}"
                                acted = true
                                break // new screen next round
                            }
                            "click" -> {
                                val n = payload.toIntOrNull()
                                if (n == null) continue
                                if (PilotRunner.needsConfirm(kind, payload, screen)) {
                                    if (!confirmPilotStep("Tap: ${screenLine(screen, n)}")) {
                                        history += "\nclick $n -> user said no"
                                        continue
                                    }
                                }
                                val ok = svc.pilotClick(n)
                                history += "\nclick $n -> $ok"
                                acted = true
                                break // screen changed; re-read
                            }
                            "type" -> {
                                val parts = payload.split("\u0001")
                                val n = parts.firstOrNull()?.toIntOrNull()
                                val txt = parts.getOrNull(1) ?: ""
                                val ok = n != null && svc.pilotType(n, txt)
                                history += "\ntype $n -> $ok"
                                acted = true
                                break
                            }
                            "scroll" -> {
                                svc.pilotScroll(payload == "down")
                                history += "\nscroll $payload"
                                acted = true
                                break
                            }
                            "press" -> {
                                if (payload == "home") svc.pilotPressHome()
                                else svc.pilotPressBack()
                                history += "\npress $payload"
                                acted = true
                                break
                            }
                        }
                        if (doneText.isNotBlank()) break
                    }
                    if (doneText.isNotBlank()) break
                    if (!acted) {
                        doneText = "Pilot made no progress on that screen."
                        break
                    }
                }
                if (doneText.isBlank()) doneText = "Pilot stopped after ${PilotRunner.MAX_ROUNDS} steps."
            } catch (t: Throwable) {
                doneText = "Pilot hit a problem: ${t.message ?: "unknown error"}"
            } finally {
                pilotRunning = false
                svc.pilotStopRequested = false
            }
            runOnUiThread { finishAssistant(doneText, bubble) }
        }.start()
    }

    private fun candidates(text: String) {
        // Speaking is handled by finishAssistant/voice at the end; mid-loop
        // "say" lines are summarized in the final reply via history.
    }

    private fun screenLine(screen: String, n: Int): String =
        screen.lines().getOrNull(n) ?: "?"

    /** Blocking Yes/No on the UI thread (called from the pilot thread). */
    private fun confirmPilotStep(step: String): Boolean {
        val latch = java.util.concurrent.CountDownLatch(1)
        val answer = java.util.concurrent.atomic.AtomicBoolean(false)
        runOnUiThread {
            AlertDialog.Builder(this)
                .setTitle("Pilot wants to: $step")
                .setMessage("Allow this step? Nothing risky runs without your Yes.")
                .setPositiveButton("Yes") { _, _ ->
                    answer.set(true); latch.countDown()
                }
                .setNegativeButton("No") { _, _ ->
                    answer.set(false); latch.countDown()
                }
                .setOnCancelListener {
                    answer.set(false); latch.countDown()
                }
                .show()
        }
        latch.await(120, java.util.concurrent.TimeUnit.SECONDS)
        return answer.get()
    }

    private fun sendUserText(text: String) {
        val sess = current ?: return
        if (sess.title == "New chat") {
            sess.title = text.take(42).ifBlank { "New chat" }
            chatTitle.text = sess.title
        }
        sess.messages.add(ChatMessage("user", text))
        sess.updated = System.currentTimeMillis()
        addBubble("user", text, msgIndex = sess.messages.lastIndex)
        persistCurrent()
        logActivity("You: " + text.take(48))

        // Pilot: drive other apps step-by-step (needs accessibility).
        val pilotGoal = pilotGoalFrom(text)
        if (pilotGoal != null) {
            runPilot(pilotGoal)
            return
        }

        if (text.equals("stop", ignoreCase = true)) {
            pilotRunning = false
            prefs().edit().putBoolean("handsfree", false).apply()
            voice.stopSpeaking()
            finishAssistant("Conversation stopped.")
            return
        }

        // Web browsing / research (standalone, on-device lookups).
        val webJob: Pair<String, String>? =
            if (WebTools.isLatestAndroid(text)) "latest_android" to ""
            else WebTools.researchQuery(text)?.let { "research" to it }
                ?: WebTools.searchQuery(text)?.let { "search" to it }
                ?: WebTools.browseUrl(text)?.let { "browse" to it }
        if (webJob != null) {
            val (kind, arg) = webJob
            val bubble = startThinking()
            Thread {
                try {
                    val reply = when (kind) {
                        "latest_android" -> WebTools.latestAndroidAnswer(
                            android.os.Build.VERSION.RELEASE.orEmpty()
                        )
                        "research" -> WebTools.research(arg)
                        "browse" -> WebTools.browse(arg)
                        else -> WebTools.searchSummary(arg)
                    }
                    runOnUiThread { finishAssistant(reply, bubble) }
                } catch (t: Throwable) {
                    runOnUiThread {
                        finishAssistant(
                            "Web request failed: ${t.message ?: "network error"}", bubble
                        )
                    }
                }
            }.start()
            return
        }

        // Deterministic phone commands first (call, torch, apps, ...).
        val handled = try {
            PhoneActions.handle(this, text)
        } catch (t: Throwable) {
            "That didn't work: ${t.message ?: "error"}"
        }
        if (handled != null) {
            finishAssistant(handled)
            return
        }

        if (!cloudMode() && engine.loadedPath == null) {
            finishAssistant(
                "No model is loaded yet, so I can only do phone actions " +
                    "(try: call Mom · message Ravi running late · torch on · " +
                    "open WhatsApp · battery? · \"what's on my screen\"). " +
                    "Open the Models tab to download my on-device brain, or turn on " +
                    "cloud AI in Settings — after that I can chat fully."
            )
            return
        }
        runAgent(sess)
    }

    /**
     * Agent loop (desktop-style): the model may emit one tool JSON per
     * turn; we execute it on the phone / web and feed the observation
     * back, up to AgentRunner.MAX_STEPS rounds. Runs on a worker thread.
     */
    private fun runAgent(sess: ChatSession) {
        val bubble = startThinking()
        val cloud = cloudMode()
        Thread {
            try {
                val messages = mutableListOf<CloudEngine.Msg>()
                if (cloud) {
                    messages.add(
                        CloudEngine.Msg(
                            "system",
                            AgentRunner.SYSTEM_PROMPT + " " + Personality.styleFor(this)
                        )
                    )
                    sess.messages.takeLast(12).forEach {
                        messages.add(CloudEngine.Msg(it.role, it.text))
                    }
                }
                var prompt: String? = null
                var finalText = ""
                var lastObs = ""
                for (step in 1..AgentRunner.MAX_STEPS) {
                    runOnUiThread { bubble.text = "● ● ●  · working (step $step)" }
                    val reply = if (cloud) {
                        CloudEngine.chatOnce(cloudBase(), cloudKey(), cloudModel(), messages)
                    } else {
                        engine.chatOnce(prompt ?: sess.messages.last().text)
                    }
                    val parsed = AgentRunner.parseToolCall(reply)
                    if (parsed == null) {
                        finalText = reply.trim()
                        break
                    }
                    val (tool, args) = parsed
                    logActivity("Agent: $tool")
                    val obs = executeTool(tool, args)
                    lastObs = obs
                    val observation = "Observation from $tool: $obs"
                    if (cloud) {
                        messages.add(CloudEngine.Msg("assistant", reply))
                        messages.add(
                            CloudEngine.Msg(
                                "user",
                                observation +
                                    "\n\nContinue: emit the next tool JSON or answer the user in plain text."
                            )
                        )
                    }
                    prompt = observation +
                        "\n\nContinue: emit the next tool JSON or answer the user in plain text."
                    if (step == AgentRunner.MAX_STEPS) {
                        finalText = "I used $tool — $obs\n\n(That's as far as I can go in one go; ask me to continue if needed.)"
                    }
                }
                val doneText = finalText.ifBlank { lastObs.ifBlank { "Done." } }
                runOnUiThread { finishAssistant(doneText, bubble) }
            } catch (t: Throwable) {
                runOnUiThread {
                    finishAssistant(
                        "The agent hit a problem: ${t.message ?: "unknown error"}", bubble
                    )
                }
            }
        }.start()
    }

    private fun executeTool(name: String, args: org.json.JSONObject): String {
        fun a(k: String, def: String = "") = args.optString(k, def)
        return try {
            when (name) {
                "call" -> PhoneActions.handle(
                    this, "call " + a("name").ifBlank { a("number") }
                ) ?: "Call needs a contact name or number."
                "message" -> PhoneActions.handle(
                    this, "message ${a("name")} ${a("text")}"
                ) ?: "Message needs a name and text."
                "open_app" -> PhoneActions.handle(
                    this, "open ${a("app")}"
                ) ?: "No matching app found."
                "torch" -> PhoneActions.handle(
                    this, if (args.optBoolean("on", true)) "torch on" else "torch off"
                ) ?: "Torch unavailable."
                "alarm" -> PhoneActions.handle(
                    this, "alarm at ${a("time")} ${a("label")}"
                ) ?: "Could not set the alarm."
                "photo" -> PhoneActions.handle(this, "take a photo") ?: "Camera unavailable."
                "battery" -> PhoneActions.handle(this, "battery?") ?: "Battery unknown."
                "time" -> PhoneActions.handle(this, "what time is it") ?: ""
                "date" -> PhoneActions.handle(this, "today") ?: ""
                "volume" -> PhoneActions.handle(
                    this, "volume " + a("action", "up")
                ) ?: "Volume unchanged."
                "brightness" -> PhoneActions.handle(
                    this, "brightness " + args.optInt("value", 50)
                ) ?: "Brightness unchanged."
                "calculate" -> PhoneActions.handle(
                    this, "calculate " + a("expression")
                ) ?: "Calculation failed."
                "web_search" -> WebTools.searchSummary(a("query"))
                "browse" -> WebTools.browse(a("url"))
                "lock_screen" -> PhoneActions.handle(
                    this, "lock the screen"
                ) ?: "Couldn't lock the screen."
                "notifications" -> PhoneActions.handle(
                    this, "read my notifications"
                ) ?: "No notifications visible."
                "read_screen" -> PhoneActions.handle(
                    this, "what's on my screen"
                ) ?: "Screen reading unavailable."
                "tap" -> PhoneActions.handle(this, "tap " + a("text")) ?: "Tap failed."
                "type" -> PhoneActions.handle(this, "type " + a("text")) ?: "Typing failed."
                else -> "Unknown tool: $name"
            }
        } catch (t: Throwable) {
            "Tool $name failed: ${t.message ?: "error"}"
        }
    }

    /** Record an assistant reply (optionally into an existing streaming bubble). */
    private fun finishAssistant(text: String, bubble: TextView? = null) {
        stopThinking()
        val sess = current
        if (sess != null) {
            sess.messages.add(ChatMessage("assistant", text))
            sess.updated = System.currentTimeMillis()
            if (sess.title == "New chat" && sess.messages.size > 1) {
                sess.title = sess.messages.firstOrNull { it.role == "user" }
                    ?.text?.take(42) ?: sess.title
                chatTitle.text = sess.title
            }
            persistCurrent()
        }
        if (bubble != null) {
            bubble.alpha = 1f
            bubble.textSize = 16f
            bubble.setTextColor(Color.parseColor("#e7e7ea"))
            bubble.text = text
        } else addBubble("assistant", text, msgIndex = sess?.messages?.lastIndex ?: -1)
        logActivity("Replied: " + text.replace("\n", " ").take(56))
        if (prefs().getBoolean("speak", true)) voice.speak(text)
        scrollDown()
    }

    private fun addSystem(text: String) {
        addBubble("system", text)
        scrollDown()
    }

    private fun animationsEnabled(): Boolean {
        return try {
            Settings.Global.getFloat(contentResolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f) > 0f
        } catch (_: Exception) {
            true
        }
    }

    private fun startThinking(): TextView {
        val tv = addBubble("assistant", "● ● ●")
        tv.setTextColor(Color.parseColor("#7db9ff"))
        thinkingView = tv
        if (animationsEnabled()) {
            thinkingAnimator = ObjectAnimator.ofFloat(tv, "alpha", 1f, 0.35f).apply {
                duration = 620
                repeatCount = ObjectAnimator.INFINITE
                repeatMode = ObjectAnimator.REVERSE
                start()
            }
        }
        return tv
    }

    private fun stopThinking() {
        try { thinkingAnimator?.cancel() } catch (_: Exception) {}
        thinkingAnimator = null
        thinkingView = null
    }

    private fun addBubble(role: String, text: String, animate: Boolean = true, msgIndex: Int = -1): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 16f
        tv.setLineSpacing(0f, 1.18f)
        tv.setPadding(dp(16), dp(11), dp(16), dp(11))
        val density = resources.displayMetrics.density
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        )
        lp.topMargin = (10 * density).toInt()
        lp.bottomMargin = (2 * density).toInt()
        val maxW = (resources.displayMetrics.widthPixels * 0.86).toInt()
        lp.width = LinearLayout.LayoutParams.WRAP_CONTENT
        when (role) {
            "user" -> {
                val palette = Accent.current(this)
                val r = dp(18).toFloat()
                val grad = android.graphics.drawable.GradientDrawable(
                    android.graphics.drawable.GradientDrawable.Orientation.TL_BR,
                    intArrayOf(palette.accent, palette.deep)
                ).apply {
                    shape = android.graphics.drawable.GradientDrawable.RECTANGLE
                    cornerRadii = floatArrayOf(r, r, r, r, r, r, dp(6).toFloat(), dp(6).toFloat())
                }
                tv.background = grad
                tv.setTextColor(Color.WHITE)
                lp.gravity = Gravity.END
            }
            "system" -> {
                tv.background = null
                tv.setTextColor(Color.parseColor("#9a9aa3"))
                tv.textSize = 13f
                lp.gravity = Gravity.CENTER_HORIZONTAL
            }
            else -> {
                tv.background = ContextCompat.getDrawable(this, R.drawable.bubble_ai)
                tv.setTextColor(Color.parseColor("#e7e7ea"))
                lp.gravity = Gravity.START
            }
        }
        tv.layoutParams = lp
        tv.maxWidth = maxW
        msgList.addView(tv)
        if (role == "user" || role == "assistant") {
            tv.setOnLongClickListener { v ->
                val popup = android.widget.PopupMenu(this, v)
                popup.menu.add(0, 1, 0, "Copy")
                if (role == "user" && msgIndex >= 0) {
                    popup.menu.add(0, 2, 0, "Edit & resend")
                }
                if (role == "assistant") popup.menu.add(0, 3, 0, "Speak")
                popup.menu.add(0, 4, 0, "Share")
                popup.menu.add(0, 5, 0, "Delete message")
                popup.setOnMenuItemClickListener { item ->
                    when (item.itemId) {
                        1 -> {
                            val cm = getSystemService(android.content.ClipboardManager::class.java)
                            cm?.setPrimaryClip(
                                android.content.ClipData.newPlainText("Mitsu", tv.text)
                            )
                            Toast.makeText(this, "Copied", Toast.LENGTH_SHORT).show()
                        }
                        2 -> editUserMessage(msgIndex, tv.text.toString())
                        3 -> voice.speak(tv.text.toString())
                        4 -> {
                            val send = Intent(Intent.ACTION_SEND).apply {
                                type = "text/plain"
                                putExtra(Intent.EXTRA_TEXT, tv.text.toString())
                            }
                            startActivity(Intent.createChooser(send, "Share"))
                        }
                        5 -> deleteMessageBubble(tv, role, msgIndex)
                    }
                    true
                }
                popup.show()
                true
            }
        }
        if (animate && animationsEnabled()) {
            try {
                tv.startAnimation(
                    AnimationUtils.loadAnimation(this, R.anim.bubble_in)
                )
            } catch (_: Exception) {
            }
        }
        return tv
    }

    private fun scrollDown() {
        msgScroll.post { msgScroll.fullScroll(ScrollView.FOCUS_DOWN) }
    }

    private fun editUserMessage(index: Int, text: String) {
        val sess = current ?: return
        if (index !in sess.messages.indices) return
        while (sess.messages.size > index) {
            sess.messages.removeAt(sess.messages.lastIndex)
        }
        sess.updated = System.currentTimeMillis()
        persistCurrent()
        renderCurrentSession()
        inputText.setText(text)
        inputText.setSelection(text.length)
        inputText.requestFocus()
        Toast.makeText(this, "Edit, then Send to regenerate from here", Toast.LENGTH_SHORT).show()
    }

    private fun deleteMessageBubble(tv: TextView, role: String, msgIndex: Int) {
        val sess = current
        if (sess != null) {
            val idx = if (msgIndex in sess.messages.indices &&
                sess.messages[msgIndex].role == role
            ) {
                msgIndex
            } else {
                sess.messages.indexOfFirst { it.role == role && it.text == tv.text.toString() }
            }
            if (idx >= 0) {
                sess.messages.removeAt(idx)
                sess.updated = System.currentTimeMillis()
                persistCurrent()
            }
        }
        (tv.parent as? android.view.ViewGroup)?.removeView(tv)
    }

    private fun renderCurrentSession() {
        msgList.removeAllViews()
        val sess = current
        chatTitle.text = sess?.title ?: "Mitsu"
        // Cap + no entry animation for history: re-inflating a long
        // transcript with per-bubble animations froze the UI on launch.
        val history = sess?.messages?.takeLast(60).orEmpty()
        if ((sess?.messages?.size ?: 0) > history.size) {
            addBubble("system", "Showing your ${history.size} most recent messages.", animate = false)
        }
        val baseIdx = (sess?.messages?.size ?: 0) - history.size
        history.forEachIndexed { hi, m ->
            addBubble(m.role, m.text, animate = false, msgIndex = baseIdx + hi)
        }
        if ((sess?.messages?.size ?: 0) == 0) {
            addSystem(
                "Hi, I'm Mitsu on your phone. Ask me things, or try phone " +
                    "commands like “call Mom”, “torch on”, “open WhatsApp”, " +
                    "“battery?”, “calculate 15% of 240”. Download a model in " +
                    "the Models tab for full offline chat, or switch on " +
                    "cloud AI in Settings. Say “Hey Mitsu” to talk hands-free " +
                    "once wake word is on."
            )
            addSuggestions()
        }
        scrollDown()
    }

    private fun showSessions() {
        persistCurrent()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(6), dp(14), dp(6))
        }
        if (sessions.isEmpty()) {
            box.addView(TextView(this).apply {
                text = "No chats yet."
                setTextColor(Color.parseColor("#9a9aa3"))
                setPadding(0, dp(12), 0, dp(12))
            })
        }
        var dialog: AlertDialog? = null
        sessions.forEach { s ->
            val whenText = java.text.DateFormat.getDateTimeInstance(
                java.text.DateFormat.SHORT, java.text.DateFormat.SHORT
            ).format(java.util.Date(s.updated))
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(6), dp(10), dp(6), dp(10))
            }
            val label = TextView(this).apply {
                val mark = if (s.id == current?.id) "✓ " else ""
                text = "$mark${s.title}  ·  $whenText  ·  ${s.messages.size} msgs"
                textSize = 15f
                setTextColor(Color.parseColor("#e7e7ea"))
                layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                setOnClickListener {
                    current = s
                    renderCurrentSession()
                    updateHomeCards()
                    dialog?.dismiss()
                }
                setOnLongClickListener {
                    showRenameSession(s) { dialog?.dismiss(); showSessions() }
                    true
                }
            }
            val del = TextView(this).apply {
                text = "🗑"
                textSize = 18f
                setPadding(dp(10), dp(6), dp(6), dp(6))
                setOnClickListener { confirmDeleteSession(s) { dialog?.dismiss(); showSessions() } }
            }
            row.addView(label)
            row.addView(del)
            box.addView(row)
        }
        dialog = AlertDialog.Builder(this)
            .setTitle("Chats — tap to open · long-press to rename")
            .setView(box)
            .setNegativeButton("Close", null)
            .create()
        dialog.show()
    }

    private fun confirmDeleteSession(s: ChatSession, after: () -> Unit) {
        AlertDialog.Builder(this)
            .setTitle("Delete this chat?")
            .setMessage("\u201C${s.title}\u201D and its ${s.messages.size} messages will be removed on this phone. This can't be undone.")
            .setPositiveButton("Delete") { _, _ ->
                sessions.remove(s)
                if (current?.id == s.id) {
                    if (sessions.isEmpty()) sessions.add(ChatSession())
                    current = sessions.first()
                    renderCurrentSession()
                }
                persistAll()
                updateHomeCards()
                Toast.makeText(this, "Chat deleted", Toast.LENGTH_SHORT).show()
                after()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun showRenameSession(s: ChatSession, after: () -> Unit) {
        val input = EditText(this).apply {
            setText(s.title)
            setSelection(s.title.length)
        }
        AlertDialog.Builder(this)
            .setTitle("Rename chat")
            .setView(input)
            .setPositiveButton("Save") { _, _ ->
                val name = input.text.toString().trim()
                if (name.isNotEmpty()) {
                    s.title = name.take(80)
                    s.updated = System.currentTimeMillis()
                    persistAll()
                    renderCurrentSession()
                }
                after()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // --------------------------------------------------------------- sessions

    private fun loadSessions() {
        // Parse history off the main thread: a long chat file used to
        // stall launch for seconds on slower devices.
        val seed = ChatSession()
        sessions = mutableListOf(seed)
        current = seed
        Thread {
            val loaded = HistoryStore.loadAll(this)
            if (loaded.isNotEmpty()) {
                runOnUiThread {
                    sessions = loaded
                    current = loaded.first()
                    renderCurrentSession()
                    updateHomeCards()
                }
            }
        }.start()
    }

    private fun persistCurrent() {
        // sessions list already holds the same object references.
        persistAll()
    }

    private fun persistAll() {
        val snapshot = sessions.toList()
        Thread { HistoryStore.saveAll(this, snapshot) }.start()
    }

    // -------------------------------------------------------------------- tabs

    // FrameLayout child order in both phone and tablet layouts:
    // home(0), chat(1), models(2), activity(3), settings(4).
    // Visibility is toggled on the FrameLayout's actual children — ground
    // truth, immune to include/id resolution quirks on any Android version.
    private var railButtons: MutableList<Button> = mutableListOf()
    private var syncingNav = false
    private var currentPane = 0

    private fun paneFrame(): android.widget.FrameLayout =
        findViewById(R.id.paneFrame)

    private var paneViews: List<View> = emptyList()

    private fun showPane(index: Int) {
        currentPane = index
        // Attach/detach panes instead of toggling visibility: on some
        // devices (Android 16 / Vivo) GONE panes kept drawing through
        // retained hardware layers. A detached view cannot draw.
        // Pane views are captured once at wiring time (before the first
        // detach), because after detaching, frame.childCount is 1 and
        // index-based lookup would break.
        val frame = paneFrame()
        val target = paneViews.getOrNull(index)
        android.util.Log.i(
            "MitsuNav",
            "showPane($index) children=${frame.childCount} " +
                "target=${target?.javaClass?.simpleName}#${target?.let { System.identityHashCode(it).toString(16) }}"
        )
        if (target == null) return
        frame.removeAllViews()
        target.visibility = View.VISIBLE
        frame.addView(target)
        // No pane-switch animation: detach/attach + animation layers
        // caused half-drawn mixed frames on some devices.
        if (index == 1) scrollDown()
        syncNavSelection(index)
    }

    private fun syncNavSelection(index: Int) {
        if (syncingNav) return
        syncingNav = true
        try {
            val itemId = when (index) {
                0 -> R.id.nav_home
                1 -> R.id.nav_chat
                2 -> R.id.nav_models
                3 -> R.id.nav_activity
                else -> R.id.nav_voice
            }
            findViewById<BottomNavigationView?>(R.id.bottomNav)?.selectedItemId = itemId
            restyleRail(index)
        } catch (_: Exception) {
        } finally {
            syncingNav = false
        }
    }

    private fun restyleRail(selected: Int) {
        val palette = Accent.current(this)
        val paneOfButton = listOf(0, 1, 4, 2, 3) // rail order -> pane index
        railButtons.forEachIndexed { i, btn ->
            val active = paneOfButton.getOrElse(i) { -1 } == selected
            btn.setTextColor(
                if (active) palette.accent2 else Color.parseColor("#9a9aa3")
            )
            btn.background = if (active) {
                ContextCompat.getDrawable(this, R.drawable.chip_bg)
            } else null
        }
    }

    private fun wireNavigation() {
        // Capture pane roots while all are still attached (showPane(0)
        // at the end of onCreate detaches the rest).
        try {
            val frame = paneFrame()
            paneViews = (0 until frame.childCount).map { frame.getChildAt(it) }
        } catch (_: Exception) {
            paneViews = emptyList()
        }
        val nav = findViewById<BottomNavigationView?>(R.id.bottomNav)
        applyNavTint(Accent.current(this))
        nav?.setOnItemSelectedListener { item ->
            val index = when (item.itemId) {
                R.id.nav_home -> 0
                R.id.nav_chat -> 1
                R.id.nav_voice -> 4
                R.id.nav_models -> 2
                else -> 3
            }
            showPane(index)
            if (index == 4) scrollSettingsToVoice()
            true
        }
        val rail = findViewById<LinearLayout?>(R.id.navRail)
        if (rail != null) {
            val items = listOf(
                "⌂  Home" to 0,
                "💬  Chat" to 1,
                "〰  Voice" to 4,
                "⬡  Models" to 2,
                "☰  Activity" to 3
            )
            for ((label, index) in items) {
                val b = Button(this).apply {
                    text = label
                    textSize = 15f
                    gravity = Gravity.START or Gravity.CENTER_VERTICAL
                    setPadding(dp(16), dp(12), dp(16), dp(12))
                    setBackgroundColor(Color.TRANSPARENT)
                    setOnClickListener {
                        showPane(index)
                        if (index == 4) scrollSettingsToVoice()
                    }
                }
                railButtons.add(b)
                rail.addView(b)
            }
        }
        // Initial pane is shown at the end of onCreate (see showPane(0) call
        // there) so wiring can still findViewById inside every pane.
    }

    private fun applyNavTint(palette: Accent.Palette) {
        try {
            val nav = findViewById<BottomNavigationView?>(R.id.bottomNav) ?: return
            val states = arrayOf(
                intArrayOf(android.R.attr.state_selected),
                intArrayOf()
            )
            val colors = intArrayOf(palette.accent2, Color.parseColor("#9a9aa3"))
            nav.itemIconTintList = ColorStateList(states, colors)
            nav.itemTextColor = ColorStateList(states, colors)
        } catch (_: Exception) {
        }
    }

    private fun scrollSettingsToVoice() {
        try {
            val scroller = findViewById<ScrollView>(R.id.settingsPane)
            val target = findViewById<Switch>(R.id.switchWake)
            scroller.post { scroller.smoothScrollTo(0, target.top - dp(12)) }
        } catch (_: Exception) {
        }
    }

    // ------------------------------------------------------------------- home

    private val activityLog = mutableListOf<String>()

    private fun logActivity(text: String) {
        try {
            val ts = java.text.SimpleDateFormat("HH:mm", java.util.Locale.US)
                .format(java.util.Date())
            activityLog.add(0, "$ts  $text")
            while (activityLog.size > 60) activityLog.removeAt(activityLog.lastIndex)
            renderActivity()
            updateHomeCards()
        } catch (_: Exception) {
        }
    }

    private fun renderActivity() {
        try {
            findViewById<TextView>(R.id.activityText)?.text =
                if (activityLog.isEmpty()) "Nothing yet."
                else activityLog.joinToString("\n")
        } catch (_: Exception) {
        }
    }

    private fun updateHomeCards() {
        try {
            val totalMsgs = sessions.sumOf { it.messages.size }
            findViewById<TextView>(R.id.memorySub)?.text =
                "${sessions.size} chat(s) · $totalMsgs messages on this phone"
            findViewById<TextView>(R.id.activitySub)?.text =
                activityLog.firstOrNull()?.substringAfter("  ")?.take(30)
                    ?: "Nothing yet"
        } catch (_: Exception) {
        }
    }

    private fun wireHome() {
        try {
            findViewById<TextView>(R.id.greetingText)?.text = greetingText()
        } catch (_: Exception) {
        }
        val gotoChat: () -> Unit = {
            showPane(1)
            inputText.requestFocus()
        }
        findViewById<View>(R.id.homeMessageBar)?.setOnClickListener { gotoChat() }
        findViewById<Button>(R.id.btnSendHome)?.setOnClickListener { gotoChat() }
        findViewById<TextView>(R.id.btnHomeMic)?.setOnClickListener {
            showPane(1)
            startVoiceInput()
        }
        val convoBtn = findViewById<TextView>(R.id.btnHomeConvo)
        fun refreshConvoChip() {
            val on = prefs().getBoolean("handsfree", false)
            convoBtn?.setTextColor(
                if (on) Accent.current(this).accent2 else Color.parseColor("#e7e7ea")
            )
            convoBtn?.text = if (on) "💬 Conversation on" else "💬 Conversation"
        }
        convoBtn?.setOnClickListener {
            val next = !prefs().getBoolean("handsfree", false)
            prefs().edit().putBoolean("handsfree", next).apply()
            refreshConvoChip()
            if (next) {
                addSystem("Hands-free conversation on — reply out loud, then keep talking. Say “stop” to end.")
                showPane(1)
                startVoiceInput()
            } else {
                voice.stopSpeaking()
                addSystem("Hands-free conversation off.")
            }
        }
        refreshConvoChip()
        findViewById<TextView>(R.id.btnHomeWake)?.setOnClickListener {
            val sw = findViewById<Switch>(R.id.switchWake)
            sw.isChecked = !sw.isChecked
        }
        // Voice card mirrors settings switches.
        val homeSpeak = findViewById<CheckBox>(R.id.homeSpeak)
        val homeWake = findViewById<CheckBox>(R.id.homeWakeCheck)
        homeSpeak?.isChecked = prefs().getBoolean("speak", true)
        homeSpeak?.setOnCheckedChangeListener { _, checked ->
            prefs().edit().putBoolean("speak", checked).apply()
            findViewById<Switch>(R.id.switchSpeak)?.let { if (it.isChecked != checked) it.isChecked = checked }
            if (!checked) voice.stopSpeaking()
        }
        homeWake?.isChecked = WakeWordService.isRunning(this)
        homeWake?.setOnCheckedChangeListener { _, checked ->
            setWakeEnabled(checked)
        }
        findViewById<Button>(R.id.btnTestMic)?.setOnClickListener {
            showPane(1)
            startVoiceInput()
        }
        // Models card mirrors.
        val homeCloud = findViewById<Switch>(R.id.homeCloudSwitch)
        homeCloud?.isChecked = cloudMode()
        homeCloud?.setOnCheckedChangeListener { _, checked ->
            prefs().edit().putBoolean("cloud_mode", checked).apply()
            findViewById<Switch>(R.id.switchCloud)?.let {
                if (it.isChecked != checked) it.isChecked = checked
            }
            updateCloudStatus(); updateEngineStatus()
        }
        findViewById<View>(R.id.homeModelsAll)?.setOnClickListener { showPane(2) }
        findViewById<View>(R.id.homeModelRow)?.setOnClickListener { showPane(2) }
        findViewById<View>(R.id.homeProviderRow)?.setOnClickListener { showPane(2) }
        findViewById<View>(R.id.homeVoiceAll)?.setOnClickListener {
            showPane(4)
            scrollSettingsToVoice()
        }
        findViewById<View>(R.id.cardFleet)?.setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle("Agent Fleet")
                .setMessage(
                    "The fleet (parallel coding agents) runs on your desktop Mitsu " +
                        "and will appear here with device link — a later release. " +
                        "On this phone, Mitsu answers with the on-device or cloud model above."
                )
                .setPositiveButton("Got it", null)
                .show()
        }
        findViewById<View>(R.id.cardMemory)?.setOnClickListener {
            val total = sessions.sumOf { it.messages.size }
            AlertDialog.Builder(this)
                .setTitle("Memory on this phone")
                .setMessage(
                    "${sessions.size} chat(s), $total messages stored locally in the app. " +
                        "Desktop memory sync arrives with device link."
                )
                .setPositiveButton("Got it", null)
                .show()
        }
        findViewById<View>(R.id.cardActivity)?.setOnClickListener { showPane(3) }
        findViewById<View>(R.id.cardSettings)?.setOnClickListener { showPane(4) }
        findViewById<View>(R.id.cardDocs)?.setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle("Talking to phone Mitsu")
                .setMessage(
                    "Try:\n• call Mom · message Ravi running late\n" +
                        "• open WhatsApp · take a photo\n" +
                        "• torch on/off · alarm at 7:30 Wake me\n" +
                        "• battery? · volume up · brightness 50\n" +
                        "• calculate 15% of 240\n" +
                        "• read my notifications · what's on my screen\n" +
                        "• tap Send · type hello there (accessibility on)\n" +
                        "• search web for <topic> · research <topic>\n" +
                        "• browse https://example.com\n\n" +
                        "Voice: tap 🎤 or say “Hey Mitsu” after enabling wake word in Settings."
                )
                .setPositiveButton("Got it", null)
                .show()
        }
        findViewById<View>(R.id.cardAbout)?.setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle("Mitsu for Android")
                .setMessage(
                    "On-device chat, voice and phone control.\n" +
                        "Models run fully offline (LiteRT-LM) or via cloud providers you configure. " +
                        "Desktop Mitsu v1.0.72 — phone link coming later."
                )
                .setPositiveButton("Got it", null)
                .show()
        }
        findViewById<View>(R.id.cardUsbLink)?.setOnClickListener { openDesktopLink() }
        findViewById<Button>(R.id.btnWebBack)?.setOnClickListener { closeDesktopLink() }
        findViewById<Button>(R.id.btnWebReload)?.setOnClickListener {
            findViewById<android.webkit.WebView>(R.id.webView)?.reload()
        }
        findViewById<Button>(R.id.btnClearActivity)?.setOnClickListener {
            activityLog.clear()
            renderActivity()
            updateHomeCards()
        }
        // System voice name for the voice card (fills in once TTS reports).
        // NOTE: no initTts() here — TextToSpeech binding on the main thread
        // stalls some devices for seconds. speak() inits lazily.
        Thread {
            Thread.sleep(1200)
            val names = voice.voiceNames()
            val picked = names.firstOrNull { it.contains("en", true) } ?: names.firstOrNull()
            if (picked != null) {
                runOnUiThread {
                    findViewById<TextView>(R.id.voiceName)?.text = picked
                }
            }
        }.start()
        syncHomeModelCard()
        updateHomeCards()
        renderActivity()
    }

    // ---------------------------------------------------------- USB desktop link

    private var webReady = false

    private fun openDesktopLink() {
        val webPane = findViewById<View>(R.id.webPane) ?: return
        val webView = findViewById<android.webkit.WebView>(R.id.webView) ?: return
        if (!webReady) {
            webReady = true
            webView.settings.javaScriptEnabled = true
            webView.settings.domStorageEnabled = true
            webView.settings.databaseEnabled = true
            webView.webViewClient = object : android.webkit.WebViewClient() {
                override fun onPageFinished(view: android.webkit.WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    findViewById<TextView>(R.id.webError)?.visibility = View.GONE
                    findViewById<TextView>(R.id.webUrlText)?.text = url ?: ""
                }

                override fun onReceivedError(
                    view: android.webkit.WebView?,
                    request: android.webkit.WebResourceRequest?,
                    error: android.webkit.WebResourceError?
                ) {
                    super.onReceivedError(view, request, error)
                    if (request?.isForMainFrame == true) {
                        val err = findViewById<TextView>(R.id.webError)
                        err?.visibility = View.VISIBLE
                        err?.text =
                            "Can't reach desktop Mitsu at 127.0.0.1:8765.\n\n" +
                                "On your PC:\n" +
                                "1. Run:  mitsu serve\n" +
                                "2. Run:  mitsu usb-link\n" +
                                "3. Keep this phone connected by USB (USB debugging on).\n\n" +
                                "Then tap ⟳ to retry."
                    }
                }
            }
        }
        webPane.visibility = View.VISIBLE
        val cur = webView.url
        if (cur.isNullOrBlank() || cur == "about:blank") {
            webView.loadUrl("http://127.0.0.1:8765/")
        }
        logActivity("Opened desktop Mitsu (USB link)")
    }

    private fun closeDesktopLink() {
        findViewById<View>(R.id.webPane)?.visibility = View.GONE
    }

    private fun syncHomeModelCard() {
        try {
            val providerName = findViewById<TextView>(R.id.homeProviderName)
            val providerSub = findViewById<TextView>(R.id.homeProviderSub)
            val modelName = findViewById<TextView>(R.id.homeModelName)
            if (cloudMode()) {
                providerName?.text = "Cloud — ${cloudModel()}"
                val host = try { Uri.parse(cloudBase()).host ?: cloudBase() } catch (_: Exception) { cloudBase() }
                providerSub?.text = host
                modelName?.text = cloudModel()
            } else {
                providerName?.text = "On-device model"
                val loaded = engine.loadedPath
                if (loaded != null) {
                    providerSub?.text = "Loaded · fully offline"
                    modelName?.text = File(loaded).name
                } else {
                    providerSub?.text = "Download one in Models"
                    modelName?.text = "No model loaded"
                }
            }
        } catch (_: Exception) {
        }
    }

    // ------------------------------------------------------------------ accent

    private fun applyAccent(palette: Accent.Palette, rerender: Boolean = true) {
        Accent.save(this, palette)
        try {
            val orb = findViewById<View>(R.id.orbDot)
            if (orb is CoreOrbView) {
                orb.accentColor = palette.accent
                orb.accent2Color = palette.accent2
                orb.deepColor = palette.deep
            } else if (orb is TextView) {
                orb.setTextColor(palette.accent)
            }
            (findViewById<View>(R.id.coreOrb) as? CoreOrbView)?.let {
                it.accentColor = palette.accent
                it.accent2Color = palette.accent2
                it.deepColor = palette.deep
            }
            (findViewById<View>(R.id.waveView) as? WaveView)?.accentColor = palette.accent
            findViewById<Button>(R.id.btnSend)?.backgroundTintList =
                ColorStateList.valueOf(palette.deep)
            findViewById<Button>(R.id.btnSendHome)?.backgroundTintList =
                ColorStateList.valueOf(palette.accent)
            applyNavTint(palette)
            buildAccentRow()
            if (rerender) renderCurrentSession()
        } catch (_: Exception) {
        }
    }

    private fun buildAccentRow() {
        try {
            val row = findViewById<LinearLayout>(R.id.accentRow) ?: return
            row.removeAllViews()
            val current = Accent.current(this)
            for (p in Accent.ALL) {
                val dot = TextView(this).apply {
                    text = if (p.name == current.name) "✓" else ""
                    gravity = Gravity.CENTER
                    setTextColor(Color.WHITE)
                    textSize = 16f
                    contentDescription = p.label
                }
                val size = dp(42)
                val lp = LinearLayout.LayoutParams(size, size)
                lp.marginEnd = dp(10)
                dot.layoutParams = lp
                val shape = android.graphics.drawable.GradientDrawable().apply {
                    shape = android.graphics.drawable.GradientDrawable.OVAL
                    setColor(p.accent)
                    if (p.name == current.name) {
                        setStroke(dp(3), Color.WHITE)
                    }
                }
                dot.background = shape
                dot.setOnClickListener {
                    applyAccent(p)
                    Toast.makeText(this, "Accent: ${p.label}", Toast.LENGTH_SHORT).show()
                    logActivity("Accent changed to ${p.label}")
                }
                row.addView(dot)
            }
        } catch (_: Exception) {
        }
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private fun makeChip(label: String, onClick: () -> Unit): Button {
        val b = Button(this)
        b.text = label
        b.textSize = 13f
        b.setTextColor(Color.parseColor("#e7e7ea"))
        b.background = ContextCompat.getDrawable(this, R.drawable.chip_bg)
        b.setPadding(dp(16), dp(8), dp(16), dp(8))
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        )
        lp.marginEnd = dp(8)
        b.layoutParams = lp
        b.setOnClickListener { onClick() }
        return b
    }

    private fun fillInput(template: String) {
        inputText.setText(template)
        inputText.setSelection(template.length)
        inputText.requestFocus()
    }

    private fun buildQuickRow() {
        val row = findViewById<LinearLayout>(R.id.quickRow) ?: return
        row.removeAllViews()
        row.addView(makeChip("📞 Call") { fillInput("call ") })
        row.addView(makeChip("💬 Message") { fillInput("message ") })
        row.addView(makeChip("🔦 Torch") { sendUserText("torch on") })
        row.addView(makeChip("⏰ Alarm") { fillInput("alarm at 7:30 ") })
        row.addView(makeChip("📸 Photo") { sendUserText("take a photo") })
        row.addView(makeChip("🔋 Battery") { sendUserText("battery?") })
        row.addView(makeChip("☀ Brightness") { fillInput("brightness ") })
        row.addView(makeChip("🕐 Time") { sendUserText("what time is it") })
    }

    private fun addSuggestions() {
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.START
            setPadding(0, dp(10), 0, dp(4))
        }
        wrap.addView(makeChip("📞 Call Mom") { fillInput("call Mom") })
        wrap.addView(makeChip("🔦 Torch on") { sendUserText("torch on") })
        msgList.addView(wrap)
        val wrap2 = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.START
        }
        wrap2.addView(makeChip("🔋 Battery?") { sendUserText("battery?") })
        wrap2.addView(makeChip("✉ Read notifications") { sendUserText("read my notifications") })
        msgList.addView(wrap2)
        if (animationsEnabled()) {
            try {
                wrap.startAnimation(AnimationUtils.loadAnimation(this, R.anim.fade_slide_up))
                wrap2.startAnimation(AnimationUtils.loadAnimation(this, R.anim.fade_slide_up))
            } catch (_: Exception) {
            }
        }
    }

    // ------------------------------------------------------------------ models

    private fun wireModels() {
        modelsList.addView(modelStatus)
        try {
            val gpuSwitch = findViewById<Switch>(R.id.switchGpu)
            gpuSwitch.isChecked = prefs().getBoolean("gpu_backend", false)
            gpuSwitch.setOnCheckedChangeListener { _, checked ->
                prefs().edit().putBoolean("gpu_backend", checked).apply()
                modelStatus.text = if (checked) {
                    "GPU acceleration on — applies when you (re)load a model. Falls back to CPU if unsupported."
                } else {
                    "CPU backend — applies when you (re)load a model."
                }
                logActivity(if (checked) "GPU backend on" else "CPU backend")
            }
        } catch (_: Exception) {
        }
        refreshModelRows()
    }

    private fun refreshModelRows() {
        // Keep the status line (first child), rebuild model rows below it.
        while (modelsList.childCount > 1) modelsList.removeViewAt(1)
        for (model in ModelStore.CATALOG) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                setPadding(dp(14), dp(12), dp(14), dp(12))
                background = ContextCompat.getDrawable(this@MainActivity, R.drawable.card_bg)
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                )
                lp.bottomMargin = dp(12)
                layoutParams = lp
            }
            val info = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
            val nameTv = TextView(this).apply {
                text = model.name
                setTextColor(Color.WHITE)
                textSize = 16f
                setTypeface(typeface, android.graphics.Typeface.BOLD)
            }
            val blurbTv = TextView(this).apply {
                text = "${model.blurb}  (${model.sizeLabel()})"
                setTextColor(Color.parseColor("#b8c7dd"))
                textSize = 13f
            }
            val statusTv = TextView(this).apply {
                textSize = 12f
                setTextColor(Color.parseColor("#7db9ff"))
            }
            info.addView(nameTv); info.addView(blurbTv); info.addView(statusTv)
            info.layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
            row.addView(info)

            val downloaded = ModelStore.isDownloaded(this, model)
            val isLoaded = engine.loadedPath == ModelStore.fileFor(this, model).absolutePath
            val btn = Button(this)
            btn.text = when {
                isLoaded -> "Loaded ✓"
                downloaded -> "Load"
                else -> "Download"
            }
            btn.isEnabled = !isLoaded
            btn.setOnClickListener {
                if (downloaded) {
                    loadModel(model, statusTv)
                } else {
                    downloadModel(model, btn, statusTv)
                }
            }
            row.addView(btn)
            if (downloaded && !isLoaded) {
                val del = Button(this).apply { text = "Delete" }
                del.setOnClickListener {
                    if (engine.loadedPath == ModelStore.fileFor(this@MainActivity, model).absolutePath) {
                        Thread { engine.unload() }.start()
                    }
                    ModelStore.delete(this@MainActivity, model)
                    refreshModelRows(); updateEngineStatus()
                }
                row.addView(del)
            }
            statusTv.text = when {
                isLoaded -> "Loaded — Mitsu is thinking on-device."
                downloaded -> "Downloaded ✓ ready to load."
                else -> "Not downloaded yet."
            }
            modelsList.addView(row)
        }
        updateEngineStatus()
    }

    private fun downloadModel(model: CatalogModel, btn: Button, statusTv: TextView) {
        btn.isEnabled = false
        btn.text = "Downloading…"
        val bar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal)
        bar.isIndeterminate = false
        bar.max = 1000
        modelsList.addView(bar)
        Thread {
            try {
                val f = ModelStore.download(this, model) { done, total ->
                    runOnUiThread {
                        bar.progress = if (total > 0) (done * 1000 / total).toInt() else 0
                        statusTv.text = "Downloading… ${done / (1024 * 1024)} / ${total / (1024 * 1024)} MB"
                    }
                }
                runOnUiThread {
                    bar.visibility = android.view.View.GONE
                    btn.isEnabled = true
                    btn.text = "Load"
                    statusTv.text = "Downloaded ✓ — tap Load."
                    modelStatus.text = "Model downloaded: ${model.name}"
                    loadModel(model, statusTv, f)
                }
            } catch (t: Throwable) {
                runOnUiThread {
                    bar.visibility = android.view.View.GONE
                    btn.isEnabled = true
                    btn.text = "Download"
                    statusTv.text = "Download failed: ${t.message ?: "network error"}"
                }
            }
        }.start()
    }

    private fun loadModel(model: CatalogModel, statusTv: TextView, file: File? = null) {
        val target = file ?: ModelStore.fileFor(this, model)
        val useGpu = prefs().getBoolean("gpu_backend", false)
        statusTv.text = "Loading model into memory…"
        val startedAt = System.currentTimeMillis()
        Thread {
            try {
                engine.load(target.absolutePath, useGpu = useGpu, styleLine = Personality.styleFor(this))
                val secs = (System.currentTimeMillis() - startedAt) / 1000
                prefs().edit().putString("loaded_model", model.fileName).apply()
                runOnUiThread {
                    statusTv.text = "Loaded ✓ (${engine.lastBackend}, ${secs}s)"
                    modelStatus.text = "Model loaded: ${model.name}"
                    updateEngineStatus()
                    refreshModelRows()
                    addSystem("On-device brain ready (${model.name}). I'm fully offline now.")
                }
            } catch (t: Throwable) {
                runOnUiThread {
                    statusTv.text = "Load failed: ${t.message ?: "error"}"
                }
            }
        }.start()
    }

    private fun updateEngineStatus() {
        engineStatus.text = if (cloudMode()) {
            val host = try { Uri.parse(cloudBase()).host ?: cloudBase() } catch (_: Exception) { cloudBase() }
            "Cloud · ${cloudModel()} · $host"
        } else {
            val loaded = engine.loadedPath
            if (loaded != null) {
                "On-device model loaded · ${File(loaded).name} · fully offline"
            } else {
                "No model loaded — open Models to download my offline brain"
            }
        }
        modelStatus.text = engineStatus.text
        syncHomeModelCard()
        try {
            when {
                cloudMode() -> {
                    statusPill.text = "● CLOUD"
                    statusPill.setTextColor(Color.parseColor("#7fc08d"))
                }
                engine.loadedPath != null -> {
                    statusPill.text = "● ON-DEVICE"
                    statusPill.setTextColor(Color.parseColor("#7fc08d"))
                }
                else -> {
                    statusPill.text = "● NO MODEL"
                    statusPill.setTextColor(Color.parseColor("#e07a7a"))
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun updateCloudStatus() {
        val status = findViewById<TextView>(R.id.cloudStatus) ?: return
        status.text = if (cloudMode()) {
            val host = try { Uri.parse(cloudBase()).host ?: cloudBase() } catch (_: Exception) { cloudBase() }
            "Cloud ON: ${cloudModel()} via $host" +
                if (cloudKey().isBlank()) " (no key needed)" else " (key saved)"
        } else {
            "Cloud OFF — the on-device model answers. " +
                "Pollinations is free and needs no key; OpenRouter/custom need yours."
        }
    }

    private fun showCloudConfig() {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 24, 48, 8)
        }
        fun field(hint: String, value: String, password: Boolean = false): EditText =
            EditText(this).apply {
                this.hint = hint
                setText(value)
                textSize = 14f
                if (password) inputType = android.text.InputType.TYPE_CLASS_TEXT or
                    android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
            }
        val baseField = field("Base URL", cloudBase())
        val modelField = field("Model", cloudModel())
        val keyField = field("API key (blank = keyless)", cloudKey(), password = true)
        val presets = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        fun preset(label: String, base: String, model: String) {
            val b = Button(this).apply { text = label }
            b.setOnClickListener {
                baseField.setText(base)
                modelField.setText(model)
            }
            presets.addView(b)
        }
        preset("Pollinations", "https://text.pollinations.ai/openai", "openai-fast")
        preset("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash")
        preset("OpenRouter", "https://openrouter.ai/api/v1", "openai/gpt-4o-mini")
        preset("Custom", cloudBase(), cloudModel())
        box.addView(TextView(this).apply {
            text = "Any OpenAI-compatible endpoint. Key is stored encrypted on this phone only."
            setPadding(0, 0, 0, 12)
        })
        box.addView(presets)
        box.addView(baseField)
        box.addView(modelField)
        box.addView(keyField)
        AlertDialog.Builder(this)
            .setTitle("Cloud provider")
            .setView(box)
            .setPositiveButton("Save") { _, _ ->
                var base = baseField.text.toString().trim().trimEnd('/')
                if (base.endsWith("/chat/completions")) {
                    base = base.removeSuffix("/chat/completions").trimEnd('/')
                }
                prefs().edit()
                    .putString("cloud_base", base)
                    .putString("cloud_model", modelField.text.toString().trim())
                    .apply()
                try {
                    cloudSecrets.edit()
                        .putString("cloud_key", keyField.text.toString().trim())
                        .apply()
                } catch (_: Exception) {
                }
                updateCloudStatus()
                updateEngineStatus()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // ---------------------------------------------------------------- settings

    private fun wireSettings() {
        val speakSwitch = findViewById<Switch>(R.id.switchSpeak)
        val wakeSwitch = findViewById<Switch>(R.id.switchWake)
        val rateSeek = findViewById<SeekBar>(R.id.rateSeek)
        val wakeStatus = findViewById<TextView>(R.id.wakeStatus)

        speakSwitch.isChecked = prefs().getBoolean("speak", true)
        speakSwitch.setOnCheckedChangeListener { _, checked ->
            prefs().edit().putBoolean("speak", checked).apply()
            try {
                findViewById<CheckBox>(R.id.homeSpeak)?.let {
                    if (it.isChecked != checked) it.isChecked = checked
                }
            } catch (_: Exception) {
            }
            if (!checked) voice.stopSpeaking()
        }
        val cloudSwitch = findViewById<Switch>(R.id.switchCloud)
        cloudSwitch.isChecked = cloudMode()
        cloudSwitch.setOnCheckedChangeListener { _, checked ->
            prefs().edit().putBoolean("cloud_mode", checked).apply()
            try {
                findViewById<Switch>(R.id.homeCloudSwitch)?.let {
                    if (it.isChecked != checked) it.isChecked = checked
                }
            } catch (_: Exception) {
            }
            updateCloudStatus()
            updateEngineStatus()
            logActivity(if (checked) "Cloud mode on" else "Cloud mode off")
            addSystem(
                if (checked) "Cloud mode on — answers come from ${cloudModel()}."
                else "Cloud mode off — on-device model answers (load one in Models)."
            )
        }
        findViewById<Button>(R.id.btnCloudConfig).setOnClickListener { showCloudConfig() }
        updateCloudStatus()
        val ratePref = prefs().getInt("tts_rate", 100)
        rateSeek.progress = ratePref
        voice.speechRate = ratePref / 100f
        rateSeek.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                voice.speechRate = progress.coerceAtLeast(10) / 100f
            }
            override fun onStartTrackingTouch(seekBar: SeekBar?) {}
            override fun onStopTrackingTouch(seekBar: SeekBar?) {
                prefs().edit().putInt("tts_rate", rateSeek.progress).apply()
            }
        })

        // Mitsu voice: picker + pitch + test.
        voice.voiceName = prefs().getString("tts_voice", null)
        val pitchPref = prefs().getInt("tts_pitch", 100)
        voice.pitch = pitchPref / 100f
        try {
            val pitchSeek = findViewById<SeekBar>(R.id.pitchSeek)
            pitchSeek.progress = pitchPref.coerceIn(50, 200)
            pitchSeek.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                    voice.pitch = progress.coerceAtLeast(50) / 100f
                }
                override fun onStartTrackingTouch(seekBar: SeekBar?) {}
                override fun onStopTrackingTouch(seekBar: SeekBar?) {
                    val v = pitchSeek.progress.coerceIn(50, 200)
                    prefs().edit().putInt("tts_pitch", v).apply()
                    voice.pitch = v / 100f
                }
            })
        } catch (_: Exception) {
        }
        try {
            val spinner = findViewById<Spinner>(R.id.voiceSpinner)
            val placeholder = listOf(prefs().getString("tts_voice", null) ?: "System default voice")
            val adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, placeholder)
            spinner.adapter = adapter
            Thread {
                var names = emptyList<String>()
                for (attempt in 0..7) {
                    try { Thread.sleep(if (attempt == 0) 800 else 700) } catch (_: Exception) {}
                    names = voice.voiceNames()
                    if (names.isNotEmpty()) break
                }
                if (names.isNotEmpty()) {
                    runOnUiThread {
                        val combined = listOf("Dante (male voice)") + names
                        val ad = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, combined)
                        spinner.adapter = ad
                        val saved = prefs().getString("tts_voice", null)
                        val idx = names.indexOf(saved)
                        spinner.setSelection(if (saved.isNullOrBlank() || saved == "Dante" || idx < 0) 0 else idx + 1)
                    }
                }
            }.start()
            spinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, pos: Int, id: Long) {
                    val name = parent?.getItemAtPosition(pos)?.toString()
                    if (!name.isNullOrBlank() && name.startsWith("Dante")) {
                        prefs().edit().putString("tts_voice", "Dante").apply()
                        voice.voiceName = "Dante"
                    } else if (!name.isNullOrBlank() && name != "System default voice") {
                        prefs().edit().putString("tts_voice", name).apply()
                        voice.voiceName = name
                    }
                }
                override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
            }
        } catch (_: Exception) {
        }
        try {
            findViewById<Button>(R.id.btnTestVoice).setOnClickListener {
                voice.speak("Hi, I'm Mitsu. This is my voice.")
                logActivity("Voice test")
            }
        } catch (_: Exception) {
        }

        wakeSwitch.isChecked = WakeWordService.isRunning(this)
        wakeStatus.text = when {
            WakeWordService.isRunning(this) -> "Listening for “Hey Mitsu”…"
            WakeWordService.isModelReady(this) -> "Wake-word model ready. Turn on to allow always-on listening."
            else -> "Download the wake-word model, then turn listening on."
        }
        wakeSwitch.setOnCheckedChangeListener { _, checked ->
            setWakeEnabled(checked)
        }

        try {
            val styleGroup = findViewById<RadioGroup>(R.id.wakeStyleGroup)
            when (prefs().getString("wake_style", "island")) {
                "gemini" -> styleGroup.check(R.id.rbStyleGemini)
                "app" -> styleGroup.check(R.id.rbStyleApp)
                else -> styleGroup.check(R.id.rbStyleIsland)
            }
            styleGroup.setOnCheckedChangeListener { _, checkedId ->
                val style = when (checkedId) {
                    R.id.rbStyleGemini -> "gemini"
                    R.id.rbStyleApp -> "app"
                    else -> "island"
                }
                prefs().edit().putString("wake_style", style).apply()
                logActivity("Wake style: $style")
                if (style != "app" &&
                    Build.VERSION.SDK_INT >= Build.VERSION_CODES.M &&
                    !Settings.canDrawOverlays(this)
                ) {
                    wakeStatus.text = "Island needs “Display over other apps” — tap the floating island permission button below."
                }
            }
        } catch (_: Exception) {
        }
        findViewById<Button>(R.id.btnPermOverlay).setOnClickListener {
            try {
                startActivity(
                    Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:$packageName"))
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            } catch (_: Exception) {
            }
        }

        findViewById<Button>(R.id.btnWakeModel).setOnClickListener {
            downloadWakeModel(wakeStatus)
        }
        findViewById<Button>(R.id.btnPermMic).setOnClickListener {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), 43)
        }
        findViewById<Button>(R.id.btnPermAccess).setOnClickListener {
            try {
                startActivity(
                    Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            } catch (_: Exception) {
            }
        }
        findViewById<Button>(R.id.btnPermNotif).setOnClickListener {
            try {
                startActivity(
                    Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            } catch (_: Exception) {
            }
        }
        findViewById<Switch>(R.id.switchBareWake)?.apply {
            isChecked = prefs().getBoolean("wake_bare_name", false)
            setOnCheckedChangeListener { _, checked ->
                prefs().edit().putBoolean("wake_bare_name", checked).apply()
                Toast.makeText(
                    this@MainActivity,
                    if (checked) "Bare “Mitsu” now wakes Mitsu too"
                    else "Bare-name wake off (needs “Hey Mitsu”)",
                    Toast.LENGTH_SHORT).show()
            }
        }
        findViewById<Button>(R.id.btnCheckUpdate)?.setOnClickListener {
            Toast.makeText(this, "Checking for updates…", Toast.LENGTH_SHORT).show()
            Thread {
                try {
                    val info = Updater.fetchLatest()
                    runOnUiThread {
                        when {
                            info == null -> Toast.makeText(
                                this, "No release found (offline?)", Toast.LENGTH_LONG).show()
                            Updater.isNewer(info.tag, Updater.currentVersion()) ->
                                AlertDialog.Builder(this)
                                    .setTitle("Mitsu ${info.tag} is available")
                                    .setMessage("Download and install it now? Android will ask to confirm.")
                                    .setPositiveButton("Update") { _, _ ->
                                        if (Updater.downloadAndInstall(this, info)) {
                                            Toast.makeText(this, "Downloading update…", Toast.LENGTH_LONG).show()
                                        } else {
                                            Toast.makeText(this, "Download could not start", Toast.LENGTH_LONG).show()
                                        }
                                    }
                                    .setNegativeButton("Later", null)
                                    .show()
                            else -> Toast.makeText(
                                this, "You're on the latest version (${Updater.currentVersion()})",
                                Toast.LENGTH_LONG).show()
                        }
                    }
                } catch (t: Throwable) {
                    runOnUiThread {
                        Toast.makeText(this, "Update check failed: ${t.message}", Toast.LENGTH_LONG).show()
                    }
                }
            }.start()
        }
        findViewById<Button>(R.id.btnPermBattery).setOnClickListener {
            try {
                startActivity(
                    Intent(
                        Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                        Uri.parse("package:$packageName")
                    ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            } catch (_: Exception) {
                try {
                    startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                } catch (_: Exception) {
                }
            }
        }
        findViewById<TextView>(R.id.aboutText).text =
            "Mitsu for Android v1.0.72 — on-device chat, voice and phone control. " +
                "Offline model: ${engine.loadedPath?.let { File(it).name } ?: "none loaded"}. " +
                "Chats stay on this phone."
    }

    private var applyingWake = false

    private fun syncWakeControls() {
        val on = WakeWordService.isRunning(this)
        try { findViewById<CheckBox>(R.id.homeWakeCheck)?.let { if (it.isChecked != on) it.isChecked = on } } catch (_: Exception) {}
        try { findViewById<Switch>(R.id.switchWake)?.let { if (it.isChecked != on) it.isChecked = on } } catch (_: Exception) {}
    }

    private fun syncWakeSwitchFromService() = syncWakeControls()

    /** Single path for both wake toggles (Home checkbox + Settings switch). */
    private fun setWakeEnabled(checked: Boolean) {
        if (applyingWake) return
        applyingWake = true
        try {
            prefs().edit().putBoolean("wake_enabled", checked).apply()
            if (!checked) {
                stopService(Intent(this, WakeWordService::class.java))
            } else if (!WakeWordService.isModelReady(this)) {
                Toast.makeText(this, "Download the wake-word model first (Voice settings)", Toast.LENGTH_LONG).show()
                prefs().edit().putBoolean("wake_enabled", false).apply()
            } else if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), 43)
                prefs().edit().putBoolean("wake_enabled", false).apply()
            } else {
                startWakeService()
                try {
                    val pm = getSystemService(android.os.PowerManager::class.java)
                    if (pm != null && !pm.isIgnoringBatteryOptimizations(packageName) &&
                        !prefs().getBoolean("battery_asked", false)
                    ) {
                        prefs().edit().putBoolean("battery_asked", true).apply()
                        startActivity(
                            Intent(
                                Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                                Uri.parse("package:$packageName")
                            ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        )
                    }
                } catch (_: Exception) {
                }
            }
        } finally {
            applyingWake = false
        }
        // Reflect the requested state on whichever control is attached
        // (service start is async, so trust the request when eligible).
        val effective = WakeWordService.isRunning(this) ||
            (checked && WakeWordService.isModelReady(this) &&
                ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
                    PackageManager.PERMISSION_GRANTED)
        applyingWake = true
        try {
            try { findViewById<CheckBox>(R.id.homeWakeCheck)?.let { it.isChecked = effective } } catch (_: Exception) {}
            try { findViewById<Switch>(R.id.switchWake)?.let { it.isChecked = effective } } catch (_: Exception) {}
        } finally {
            applyingWake = false
        }
        try {
            findViewById<TextView>(R.id.wakeStatus)?.text = when {
                WakeWordService.isRunning(this) -> "Listening for \u201CHey Mitsu\u2026\u201D"
                WakeWordService.isModelReady(this) -> "Wake-word model ready. Turn on to allow always-on listening."
                else -> "Download the wake-word model, then turn listening on."
            }
        } catch (_: Exception) {
        }
    }

    private fun startWakeService() {
        val intent = Intent(this, WakeWordService::class.java)
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(intent)
            } else {
                startService(intent)
            }
        } catch (_: Exception) {
        }
    }

    private fun downloadWakeModel(statusTv: TextView) {
        statusTv.text = "Downloading wake-word model (124 MB)…"
        Thread {
            try {
                val zipUrl = "https://alphacephei.com/vosk/models/vosk-model-en-us-0.22-lgraph.zip"
                val tmpZip = File(cacheDir, "vosk.zip")
                // Browser UA required: the host answers Java's default Agent
                // with an error page instead of the zip (same trap as before).
                var conn = URL(zipUrl).openConnection() as HttpURLConnection
                var redirects = 0
                while (true) {
                    conn.connectTimeout = 30_000
                    conn.readTimeout = 120_000
                    conn.instanceFollowRedirects = false
                    conn.setRequestProperty(
                        "User-Agent",
                        "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 " +
                            "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36 MitsuAndroid"
                    )
                    val code = conn.responseCode
                    if (code in 300..399 && redirects < 6) {
                        val loc = conn.getHeaderField("Location")
                        conn.disconnect()
                        if (loc.isNullOrBlank()) break
                        conn = (URL(URL(zipUrl), loc).openConnection() as HttpURLConnection)
                        redirects++
                        continue
                    }
                    if (code !in 200..299) {
                        conn.disconnect()
                        throw IllegalStateException("HTTP $code downloading wake-word model")
                    }
                    break
                }
                android.util.Log.i("WakeDownload", "HTTP ${conn.responseCode} len=${conn.contentLengthLong}")
                conn.inputStream.use { input ->
                    tmpZip.outputStream().use { out -> input.copyTo(out) }
                }
                conn.disconnect()
                val dest = WakeWordService.modelDir(this)
                val staging = File(filesDir, "vosk-model.tmp")
                if (staging.exists()) staging.deleteRecursively()
                staging.mkdirs()
                var extracted = 0
                ZipInputStream(tmpZip.inputStream()).use { zis ->
                    var entry = zis.nextEntry
                    while (entry != null) {
                        extracted++
                        // Strip the archive's top-level model folder generically
                        // (vosk-model-small-.../, vosk-model-en-us-0.22-lgraph/, ...).
                        val rel = if (entry.name.startsWith("vosk-model") && entry.name.contains("/")) {
                            entry.name.substringAfter("/")
                        } else {
                            entry.name
                        }
                        if (rel.isNotBlank() && !rel.contains("..")) {
                            val outFile = File(staging, rel)
                            if (entry.isDirectory) {
                                outFile.mkdirs()
                            } else {
                                outFile.parentFile?.mkdirs()
                                outFile.outputStream().use { zis.copyTo(it) }
                            }
                        }
                        zis.closeEntry()
                        entry = zis.nextEntry
                    }
                }
                if (extracted == 0) {
                    throw IllegalStateException(
                        "Downloaded file was not a valid model archive (HTTP page?)"
                    )
                }
                if (dest.exists()) dest.deleteRecursively()
                if (!staging.renameTo(dest)) {
                    staging.copyRecursively(dest, overwrite = true)
                    staging.deleteRecursively()
                }
                tmpZip.delete()
                runOnUiThread {
                    statusTv.text = if (WakeWordService.isModelReady(this)) {
                        "Wake-word model ready — turn on “Hey Mitsu” listening."
                    } else {
                        "Download finished but the model looks incomplete — try again."
                    }
                }
            } catch (t: Throwable) {
                android.util.Log.e("WakeDownload", "wake-word download failed", t)
                runOnUiThread {
                    statusTv.text = "Wake-word download failed: ${t.message ?: "network error"}"
                }
            }
        }.start()
    }

    // ------------------------------------------------------------------- voice

    private fun startVoiceInput() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED
        ) {
            ActivityCompat.requestPermissions(
                this, arrayOf(Manifest.permission.RECORD_AUDIO), 43
            )
            addSystem("Microphone permission needed for voice — grant it, then tap the mic again.")
            return
        }
        voice.initTts()
        // The wake-word service holds the mic while listening; recording
        // through the system recognizer at the same time fails. Pause it
        // for this dictation and resume afterwards.
        val wasWaking = WakeWordService.isRunning(this) &&
            prefs().getBoolean("wake_enabled", false)
        if (wasWaking) {
            stopService(Intent(this, WakeWordService::class.java))
        }
        fun resumeWake() {
            if (wasWaking) startWakeService()
        }
        val doListen = Runnable {
            val ok = voice.listen(
                onText = { heard ->
                    resumeWake()
                    runOnUiThread {
                        inputText.setText(heard)
                        sendUserText(heard)
                    }
                },
                onError = { msg ->
                    resumeWake()
                    runOnUiThread { addSystem(msg) }
                }
            )
            if (!ok) {
                resumeWake()
                addSystem("Speech recognition isn't available on this device.")
            }
        }
        if (wasWaking) {
            // Give Vosk a moment to release the microphone.
            Thread {
                try { Thread.sleep(450) } catch (_: Exception) {}
                runOnUiThread { doListen.run() }
            }.start()
        } else {
            doListen.run()
        }
    }

    /** A command executed by the wake service in the background: show it
     *  in the chat (the service already spoke the result). */
    private fun showExternalResult(userText: String, assistantText: String) {
        val sess = current
        if (sess != null) {
            sess.messages.add(ChatMessage("user", userText))
            sess.messages.add(ChatMessage("assistant", assistantText))
            sess.updated = System.currentTimeMillis()
            persistCurrent()
        }
        addBubble("user", userText, msgIndex = sess?.messages?.size?.minus(2) ?: -1)
        addBubble(
            "assistant", assistantText,
            msgIndex = sess?.messages?.lastIndex ?: -1
        )
        logActivity("Voice: " + userText.take(48))
        scrollDown()
    }

    private fun registerWakeReceiver() {
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                if (intent?.action == WakeWordService.ACTION_RESULT) {
                    val userText = intent.getStringExtra("user_text")
                    val assistantText = intent.getStringExtra("assistant_text")
                    if (!userText.isNullOrBlank() && !assistantText.isNullOrBlank()) {
                        runOnUiThread { showExternalResult(userText, assistantText) }
                    } else if (!userText.isNullOrBlank()) {
                        // Open-ended chat transcript from the wake service.
                        if (isResumedNow()) {
                            runOnUiThread { sendUserText(userText) }
                        } else {
                            pendingTranscript = userText
                        }
                    }
                    return
                }
                if (intent?.action == WakeWordService.ACTION_WAKE) {
                    if (isResumedNow()) {
                        startVoiceInput()
                    } else {
                        pendingWakeListen = true
                        val launch = Intent(this@MainActivity, MainActivity::class.java).apply {
                            addFlags(
                                Intent.FLAG_ACTIVITY_NEW_TASK or
                                    Intent.FLAG_ACTIVITY_SINGLE_TOP
                            )
                            putExtra(EXTRA_WAKE, true)
                        }
                        try { startActivity(launch) } catch (_: Exception) {}
                    }
                }
            }
        }
        val filter = IntentFilter(WakeWordService.ACTION_WAKE)
        filter.addAction(WakeWordService.ACTION_RESULT)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(
                receiver, filter, Context.RECEIVER_NOT_EXPORTED
            )
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(receiver, filter)
        }
        wakeReceiver = receiver
    }

    private fun isResumedNow(): Boolean {
        val am = getSystemService(ActivityManager::class.java)
        @Suppress("DEPRECATION")
        val top = am?.getRunningTasks(1)?.firstOrNull()?.topActivity
        return top?.className == MainActivity::class.java.name
    }

    companion object {
        private const val EXTRA_WAKE = "mitsu_wake"
    }
}
