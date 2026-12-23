package com.mitsu.app

import android.animation.AnimatorSet
import android.animation.ObjectAnimator
import android.Manifest
import android.app.ActivityManager
import android.content.BroadcastReceiver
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
import com.google.android.material.tabs.TabLayout
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.Switch
import android.widget.TextView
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
    private lateinit var statusPill: TextView
    private var orbAnimator: AnimatorSet? = null
    private var thinkingAnimator: ObjectAnimator? = null
    private var thinkingView: TextView? = null

    // --------------------------------------------------------------- lifecycle

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        bindViews()
        loadSessions()
        wireChat()
        wireTabs()
        wireModels()
        wireSettings()
        buildQuickRow()
        startOrbPulse()
        renderCurrentSession()
        refreshModelRows()
        updateEngineStatus()
        maybeAutoLoadModel()
        syncWakeSwitchFromService()
        registerWakeReceiver()
        if (intent?.getBooleanExtra(EXTRA_WAKE, false) == true) {
            pendingWakeListen = true
        }
    }

    override fun onResume() {
        super.onResume()
        if (pendingWakeListen) {
            pendingWakeListen = false
            startVoiceInput()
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

    private fun sendUserText(text: String) {
        val sess = current ?: return
        if (sess.title == "New chat") {
            sess.title = text.take(42).ifBlank { "New chat" }
            chatTitle.text = sess.title
        }
        sess.messages.add(ChatMessage("user", text))
        sess.updated = System.currentTimeMillis()
        addBubble("user", text)
        persistCurrent()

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

        if (cloudMode()) {
            sendCloud(sess)
            return
        }

        val loaded = engine.loadedPath
        if (loaded == null) {
            finishAssistant(
                "No model is loaded yet, so I can only do phone actions " +
                    "(try: call Mom · message Ravi running late · torch on · " +
                    "open WhatsApp · battery? · \"what's on my screen\"). " +
                    "Open the Models tab to download my on-device brain — " +
                    "after that I can chat fully offline."
            )
            return
        }
        val bubble = startThinking()
        val full = StringBuilder()
        engine.chat(
            text,
            onToken = { piece ->
                full.append(piece)
                runOnUiThread {
                    stopThinking()
                    bubble.text = full.toString()
                    scrollDown()
                }
            },
            onDone = {
                runOnUiThread {
                    finishAssistant(full.toString().ifBlank { "…" }, bubble)
                }
            },
            onError = { err ->
                runOnUiThread {
                    finishAssistant(
                        "The on-device model ran into a problem: ${err.message ?: "unknown error"}",
                        bubble
                    )
                }
            }
        )
    }

    private fun sendCloud(sess: ChatSession) {
        val history = sess.messages.map { CloudEngine.Msg(it.role, it.text) }
        val bubble = startThinking()
        val full = StringBuilder()
        Thread {
            CloudEngine.chat(
                cloudBase(), cloudKey(), cloudModel(), history,
                onToken = { piece ->
                    full.append(piece)
                    runOnUiThread {
                        stopThinking()
                        if (bubble.text.toString() != full.toString()) bubble.text = full.toString()
                        scrollDown()
                    }
                },
                onDone = {
                    runOnUiThread {
                        finishAssistant(full.toString().ifBlank { "…" }, bubble)
                    }
                },
                onError = { msg ->
                    runOnUiThread {
                        finishAssistant("Cloud chat failed: $msg", bubble)
                    }
                }
            )
        }.start()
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
        if (bubble != null) bubble.text = text else addBubble("assistant", text)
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

    private fun startOrbPulse() {
        if (!animationsEnabled()) return
        val orb = findViewById<TextView>(R.id.orbDot) ?: return
        val sx = ObjectAnimator.ofFloat(orb, "scaleX", 1f, 1.22f)
        val sy = ObjectAnimator.ofFloat(orb, "scaleY", 1f, 1.22f)
        sx.repeatCount = ObjectAnimator.INFINITE
        sx.repeatMode = ObjectAnimator.REVERSE
        sy.repeatCount = ObjectAnimator.INFINITE
        sy.repeatMode = ObjectAnimator.REVERSE
        sx.duration = 1400
        sy.duration = 1400
        orbAnimator = AnimatorSet().apply {
            playTogether(sx, sy)
            start()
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

    private fun addBubble(role: String, text: String): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 15f
        tv.setPadding(36, 22, 36, 22)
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
                tv.background = ContextCompat.getDrawable(this, R.drawable.bubble_user)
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
        if (animationsEnabled()) {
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

    private fun renderCurrentSession() {
        msgList.removeAllViews()
        val sess = current
        chatTitle.text = sess?.title ?: "Mitsu"
        sess?.messages?.forEach { addBubble(it.role, it.text) }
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
        val titles = sessions.map { s ->
            val whenText = java.text.DateFormat.getDateTimeInstance(
                java.text.DateFormat.SHORT, java.text.DateFormat.SHORT
            ).format(java.util.Date(s.updated))
            "${s.title}  ·  $whenText"
        }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("Chats")
            .setItems(titles) { _, which ->
                current = sessions.getOrNull(which)
                renderCurrentSession()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // --------------------------------------------------------------- sessions

    private fun loadSessions() {
        sessions = HistoryStore.loadAll(this)
        if (sessions.isEmpty()) {
            sessions.add(ChatSession())
        }
        current = sessions.first()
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

    private fun wireTabs() {
        val chat = findViewById<View>(R.id.chatPane)
        val models = findViewById<View>(R.id.modelsPane)
        val settings = findViewById<View>(R.id.settingsPane)
        val panes = listOf(chat, models, settings)
        val tabs = findViewById<TabLayout>(R.id.tabLayout)
        listOf("Chat", "Models", "Settings").forEach { tabs.addTab(tabs.newTab().setText(it)) }
        fun show(index: Int) {
            panes.forEachIndexed { i, pane ->
                pane.visibility = if (i == index) View.VISIBLE else View.GONE
            }
            val shown = panes[index]
            if (animationsEnabled()) {
                try {
                    shown.startAnimation(
                        AnimationUtils.loadAnimation(this, R.anim.fade_slide_up)
                    )
                } catch (_: Exception) {
                }
            }
            if (index == 0) scrollDown()
        }
        tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
            override fun onTabSelected(tab: TabLayout.Tab?) {
                show(tab?.position ?: 0)
            }
            override fun onTabUnselected(tab: TabLayout.Tab?) {}
            override fun onTabReselected(tab: TabLayout.Tab?) {}
        })
        show(0)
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
        statusTv.text = "Loading model into memory…"
        Thread {
            try {
                engine.load(target.absolutePath)
                prefs().edit().putString("loaded_model", model.fileName).apply()
                runOnUiThread {
                    statusTv.text = "Loaded ✓"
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

    private fun maybeAutoLoadModel() {
        val name = prefs().getString("loaded_model", null) ?: return
        val model = ModelStore.CATALOG.firstOrNull { it.fileName == name } ?: return
        if (!ModelStore.isDownloaded(this, model)) return
        Thread {
            try {
                engine.load(ModelStore.fileFor(this, model).absolutePath)
                runOnUiThread { updateEngineStatus() }
            } catch (_: Throwable) {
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
            if (!checked) voice.stopSpeaking()
        }
        val cloudSwitch = findViewById<Switch>(R.id.switchCloud)
        cloudSwitch.isChecked = cloudMode()
        cloudSwitch.setOnCheckedChangeListener { _, checked ->
            prefs().edit().putBoolean("cloud_mode", checked).apply()
            updateCloudStatus()
            updateEngineStatus()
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

        wakeSwitch.isChecked = WakeWordService.isRunning(this)
        wakeStatus.text = when {
            WakeWordService.isRunning(this) -> "Listening for “Hey Mitsu”…"
            WakeWordService.isModelReady(this) -> "Wake-word model ready. Turn on to allow always-on listening."
            else -> "Download the wake-word model, then turn listening on."
        }
        wakeSwitch.setOnCheckedChangeListener { _, checked ->
            if (checked) {
                if (!WakeWordService.isModelReady(this)) {
                    wakeStatus.text = "Download the wake-word model first (button below)."
                    wakeSwitch.isChecked = false
                    return@setOnCheckedChangeListener
                }
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                    != PackageManager.PERMISSION_GRANTED
                ) {
                    ActivityCompat.requestPermissions(
                        this, arrayOf(Manifest.permission.RECORD_AUDIO), 43
                    )
                    wakeSwitch.isChecked = false
                    return@setOnCheckedChangeListener
                }
                startWakeService()
                wakeStatus.text = "Listening for “Hey Mitsu”…"
            } else {
                stopService(Intent(this, WakeWordService::class.java))
                wakeStatus.text = "Wake word off."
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

    private fun syncWakeSwitchFromService() {
        try {
            findViewById<Switch>(R.id.switchWake).isChecked =
                WakeWordService.isRunning(this)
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
        statusTv.text = "Downloading wake-word model (41 MB)…"
        Thread {
            try {
                val zipUrl = "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
                val tmpZip = File(cacheDir, "vosk.zip")
                val conn = URL(zipUrl).openConnection() as HttpURLConnection
                conn.instanceFollowRedirects = true
                conn.connectTimeout = 30_000
                conn.readTimeout = 120_000
                conn.inputStream.use { input ->
                    tmpZip.outputStream().use { out -> input.copyTo(out) }
                }
                val dest = WakeWordService.modelDir(this)
                val staging = File(filesDir, "vosk-model.tmp")
                if (staging.exists()) staging.deleteRecursively()
                staging.mkdirs()
                ZipInputStream(tmpZip.inputStream()).use { zis ->
                    var entry = zis.nextEntry
                    while (entry != null) {
                        val rel = entry.name
                            .removePrefix("vosk-model-small-en-us-0.15/")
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
        val ok = voice.listen(
            onText = { heard ->
                runOnUiThread {
                    inputText.setText(heard)
                    sendUserText(heard)
                }
            },
            onError = { msg -> runOnUiThread { addSystem(msg) } }
        )
        if (!ok) addSystem("Speech recognition isn't available on this device.")
    }

    private fun registerWakeReceiver() {
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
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
