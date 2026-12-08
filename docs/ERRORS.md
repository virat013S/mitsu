# Errors and fixes

This is the list I keep while building Mitsu. It covers messages the app can
show, what causes them, and what to do. If a new error shows up, it gets added
here with the fix.

## Voice and microphone

| Symptom | Cause | Fix |
|---|---|---|
| `mic: (heard nothing - mic may be muted or missing)` | The selected input is muted, disconnected, or is a silent virtual device | Run `mitsu doctor`, check the input in `pavucontrol`, then try Mic again |
| MIC DOCTOR shows `peak<400` on every source | The input is muted or no live mic is connected | Unmute the input, plug in a mic, and run MIC DOCTOR again. No restart is needed |
| MIC DOCTOR shows `peak=32768` but Whisper hears nothing | High hardware gain is clipping the input; a large peak is not speech | Lower Capture and Mic Boost in `alsamixer` or `pavucontrol`. Mitsu also detects clipping and lowers capture gain automatically |
| Mic works, then is deaf after a reboot | ALSA restores a high capture gain and the input saturates on its own noise floor | Mitsu detects this and lowers only the capture gain at startup. Set `MITSU_MIC_AUTOFIX=0` to opt out |
| Mic works, then stays deaf after a reboot | The default Pulse source is a Bluetooth headset in A2DP mode and carries no input | Mitsu probes inputs and picks one with signal. Override with `MITSU_MIC_SOURCE=<source>` |
| `browser voice: NO (native window)` | The native webview has no browser speech API | Server voice (Piper) still works. Pick a voice in Settings |
| `no server TTS engine (Piper voice missing and no espeak)` | The Piper engine was not downloaded, only the voice file | Rerun `./install`, or `python3 scripts/install.py`. TTS picks the engine up without a restart |
| `voice: PIPER MISSING` in doctor | Voice files are missing | Rerun the installer; it downloads Piper and the safe voices into the data directory |
| Piper exits with `rc=-6` or `Phonemes must be one codepoint` | The bundled 2023 Piper build cannot read newer voice models | Use Lessac, LJSpeech, Arctic, Kristin, or Dante. The incompatible voices were removed from the catalog |
| `no mic recorder (...)` on macOS | macOS has no `parecord` or `arecord` | `brew install sox ffmpeg`; Mitsu falls back to `sox rec`, then `ffmpeg` |
| TTS engine missing on macOS | There is no prebuilt Piper binary for Darwin | The installer installs `piper-tts` through pip and writes a small `piper` shim |
| Mitsu answers its own greeting or reply | The always-on mic hears the speakers | Capture is cancelled when TTS starts and re-arms 900 ms after speech ends. Transcripts that overlap the last reply are discarded |
| Mitsu answers a random phrase like "I know what I'm going to do" | A noise spike was treated as speech and Whisper hallucinated on silence | The VAD now requires 0.5 s of sustained speech, records up to 12 s, caps a single utterance at 8 s, and drops known hallucinations |
| Always listening seems to never answer | The mic is hearing background speech, Mitsu's own voice, or a noisy room, so VAD waits the whole window and the turn is filtered as an echo | Turn it off with Alt+A or `/always` and type; run MIC DOCTOR; keep the mic away from the speakers. The listen window is now 12 s and a single utterance caps at 8 s |
| Whisper model download fails | HTTPS to Hugging Face is blocked | Set `HF_ENDPOINT=https://hf-mirror.com`, or place the model in the data directory manually |

## Local models and Ollama

| Symptom | Cause | Fix |
|---|---|---|
| Ollama is installed, but the picker asks for an API key | Ollama was stopped, and the old default was cached with an uninstalled model | Local models never open the key dialog. The picker offers "start local Ollama", which runs `ollama serve` as your user. The default re-resolves every 15 s |
| Ollama is selected and every reply says `model not found` | Ollama is running but has no models | Pull any chat model you want (`ollama pull <model>`), then pick it in Settings. Auto stays on keyless cloud until a model is installed |
| The model picker lists models that are not downloaded | The old picker merged a catalog with the live Ollama list | The Ollama picker now shows only installed models. Use the model library to pull new ones |
| Setup asks for one exact model even though other models are installed | Setup checked for a hardcoded tag instead of checking what is on disk | Setup now marks any installed chat model as present and leaves the choice to you |
| Auto switches models for code or research | The old deep route changed models when it saw code words | Auto now uses the installed model you selected, or the first installed chat model. It does not swap per prompt |
| Qwen returns nothing, or spends the whole reply budget thinking | Qwen3 can put its answer after a hidden reasoning block | If you pick Qwen manually, thinking is disabled by default and the reply budget is bounded. Set `MITSU_OLLAMA_THINK=1` to allow it |
| The first local reply takes 5-20 seconds | The model is cold and has to load from disk | Mitsu warms the fast model at server startup and keeps it loaded for 30 minutes. `MITSU_OLLAMA_WARM=0` disables this |
| Local replies appear all at once after a long pause | The old chat path waited for the full completion | Local replies now stream token by token over the WebSocket |
| `auto` answers with `ollama/openai-fast` and a 404 | Auto changed the provider but kept a model name from another provider | Auto pairs the resolved provider with its own installed model. An explicitly chosen model is still honored |
| Always-listening answers come from Pollinations although Ollama is installed | The profile was pinned to the keyless fallback | The default is `auto (local first)` and is saved as `provider_mode=auto`. An explicit pick is saved as manual |
| A local model returns an empty reply | Small model with a long context | Mitsu retries with a shorter context; pick a larger model if it keeps happening |
| Research, build, or screen vision fails with `provider auto` | Those paths passed `auto/auto` straight to a provider | They now resolve auto to a real installed provider and model before the request |

## Providers and keys

| Symptom | Cause | Fix |
|---|---|---|
| A provider is missing from the picker | The startup probe found it locked, keyless, or dead | Choose "other providers (add key)", paste a working key, and it returns after the probe passes |
| `zen ... didn't answer - this came from ...` | The Zen key has no balance or plan; Mitsu handed the turn to a working provider | Add balance or a Go subscription at opencode.ai/zen. The fallback note names the provider that answered |
| `zen: free-tier keys only work inside OpenCode itself` | Zen free keys are locked to OpenCode's own client | Use a funded Zen key, or use another provider |
| `openrouter: rate-limited (free models throttle)` | Free OpenRouter models have per-minute limits | Mitsu fails over to the next free model; the route line names it |
| A hosted provider works in another app but not here | The key is scoped to a different API or the account has no credit | Check the provider dashboard, then paste a key with access to the chat API |
| A correct Gemini/OpenAI key still returns 404 on every chat | The saved model came from another provider (`lfm3-omni:latest` under Gemini), or the picker chose Gemini's `models/...`-prefixed TTS entry | Mitsu now strips the `models/` prefix, filters non-chat models, replaces foreign/retired ids with a provider-safe model, probes catalog alternatives, and fails over on a 404. The route line names the model actually used |
| The Gemini picker starts with a text-to-speech or image model | The live `/models` feed lists audio/image/embedding models first | The picker puts a verified chat catalog first and hides non-chat Gemini models. The probe records the model that actually answered |
| Switching provider keeps the previous provider's model | The key dialog saved whatever model was selected in the old dropdown | The dialog now sends an empty model, lets the server resolve a provider-safe one, and saves what the new picker shows. Choosing a model explicitly now persists it |
| The Skills panel only shows `notes` and `sysinfo` | Mitsu only scanned its own `mitsu/skills` folder | It now reads `~/.config/opencode/skills` (255 skills here), `~/.config/mitsu/skills`, and `MITSU_SKILLS_DIRS`, with `SKILL.md` support. The panel has search and per-skill toggles |
| A security skill is injected into an ordinary sentence | Matching ran on descriptions, so words like "open", "bug", or "search" matched unrelated skills | Auto-loading is limited to general document/writing/dev skills and requires a real name or alias match. Every other skill is available by name: `use the <name> skill` |
| Loading a skill overflows a local model | All 255 skill bodies were considered for the prompt | Only the matching skill (or the one explicitly named) is loaded, capped to 2,600 characters for local models and 5,000 for hosted ones |
| The “Add an API key” provider menu is white-on-white and does not animate | It used a native `<select>`, whose popup is drawn by the OS and ignores the dark theme | It now uses the same themed, animated dropdown as the Settings pickers. Text is visible and the list pops in |
| `(no audio player found)` | No `paplay`, `ffplay`, or similar player is available for server TTS | Install `pipewire-audio` or `ffmpeg` |

## Desktop, security, and tasks

| Symptom | Cause | Fix |
|---|---|---|
| `super user locked - unlock first (/su unlock)` | The unlock window expired | `/su unlock <pass phrase>`. The window is 1-30 minutes |
| `blocked: destructive pattern (see su.log)` | The command matched the blocklist (`rm -rf /`, `mkfs`, pipe-to-shell, and similar) | Run it yourself in a terminal. Mitsu will not automate it |
| `/api/desktop/shot` returns 500 | A permission error escaped the endpoint in an early build | It now returns 403 with the approval message. Pull the current code |
| Mitsu shows a generic blue diamond in the application menu | The `.desktop` entry had no `Icon=` and no theme icon was installed | v1.0.13 installs the Mitsu icon into `~/.local/share/icons/hicolor` and writes `Icon=mitsu`. Re-run `mitsu autostart` after upgrading |
| The screen request says the model cannot read images | The current model is text-only | Pull a vision-capable model (`ollama pull <vision-model>`), or switch to a provider with image support |
| The video call sits on “Looking…” for minutes | The webcam sent 1280×720 frames and the local model generated up to 256 tokens, so one look could take minutes | v1.0.33 sends a 384px frame, caps the answer at 140 tokens, and both client and server time out with an error. The first look is slower while the model loads |
| A task stays in `running` after the app restarts | The old process owned the task | Restart the task from the Activity panel. Task state is not resumed across process restarts |

## Agent actions, disk search, and memory

| Symptom | Cause | Fix |
|---|---|---|
| A disk request is answered with `auto-ok` or another placeholder | The chat path had no tools, so the model invented a reply | Actions now run before the model. Placeholder replies are retried once, then replaced with an honest error instead of being shown |
| "find ... in my disk" returns no paths even though the file exists | Nothing searched the disk; the model only guessed | Search runs `fd` first, then `find`, then a Python walk on Windows. It covers home and the workspace, skips caches and secrets, and reports the real paths |
| Mitsu says it found nothing without looking | The model answered the turn as chat | The deterministic `find` handler runs first, and a real no-match is reported as a no-match, not a guess |
| Disk search freezes the window | The walk ran on the event loop | Search runs in a worker thread with a timeout, and the UI shows a `Searching ...` activity while it runs |
| Search misses hidden files and ignored folders | `fd` honored `.gitignore` and skipped hidden paths | Search passes `--no-ignore --no-ignore-vcs` and goes 12 levels deep |
| `open firefox` says it opened, but no window appears | The old launcher passed the raw name to `gtk-launch` and reported success without checking | Names are resolved from `.desktop` entries and aliases first, then launched. A failed launch returns the real reason and is never reported as success |
| `open settings` opens the wrong app | The fuzzy match picked the first substring it saw | Alias-first resolution. `settings` is KDE System Settings; `chrome` falls back to Chromium with a note |
| `open test.txt` is rejected as a test command | The command matcher matched `test` inside the filename | The file-exists and extension check runs before the command patterns |
| "open it" opens an old file | The last-path slot survived unrelated turns | The slot is cleared when a new turn does not refer to a file |
| Mitsu forgets a fact unless you say "remember" | Memory ran only on an explicit keyword | First-person facts are extracted from normal turns, filtered for secrets, commands, and questions, deduped, and slot-replaced |
| A password or API key is stored as a memory | The extractor had no secret filter | Secrets, tokens, keys, and passwords are rejected before storage |
| A shell command runs without asking | The agent executed the handler directly | Shell commands, file writes, and screenshots return an approval request. The token is one-shot and revoked after use |
| The approval card does nothing | The window only handled normal replies, not the new approval event | `tool.approve` over the WebSocket and `/api/tool/approve` over REST. The modal sends Allow or Cancel and the turn continues with the result |
| Windows crashes at startup with `os.uname` | The app resolver used a Unix-only call | Platform checks use `os.name` and `sys.platform`; Windows uses `os.startfile`, macOS uses `open -a` |
| Windows disk search finds nothing | Only `fd` and `find` were tried | A Python `os.walk` fallback runs on Windows with the same skip list |
| The boot screen's Set up button does nothing | The setup dialog has `z-index: 80`, the splash has `z-index: 100`, so it opened behind the splash | Set up now unlocks audio, dismisses the splash, continues boot, and opens the dialog above it |
| Mitsu claims it opened an app when it did not | The model was allowed to narrate actions | The action layer runs first and reports only what the launcher returned. The persona forbids claiming an action that was not taken |
| Mitsu says "I can't save text directly to a file" | The write handler required an explicit path, so the turn fell through to the model | `save this to a file`, `write this down`, and `create a file` now use a dated note path. A missing name or text gets a direct question, not a refusal |
| "save this to a file named notes.txt" saved a file called "a file" | The generic `write X to Y` pattern treated "a file" as the destination | The save-as and save-to-file patterns run first, and a destination of "file" is treated as missing |
| "open browser" does nothing | The old browser tool only fetched HTML with httpx; it never opened a window | `mitsu/browser/control.py` keeps a visible Chromium session. It opens, types into the search box, presses Enter, reads the results, and returns a screenshot |
| The browser shows a DuckDuckGo bot challenge | DuckDuckGo blocks automated Chromium with a CAPTCHA | `mitsu/browser/engines.py` reads the browser's own default engine from its `Preferences`, so Brave opens Brave Search and Chrome opens Google. Redirect links are decoded back to the real result URLs |
| "open browser" opens a lookalike with no logins | The driver kept a private Mitsu profile | `mitsu/browser/profile.py` resolves the real user-data directory for the browser in use. Bookmarks, extensions, and signed-in sites come along |
| Gmail says "not signed in" while Brave is signed in | Chromium allows one process per profile, so a second launch cannot use the live profile | A locked profile returns a one-shot approval: close Brave, reopen it with the same profile and `--restore-last-session`, then run the original action |
| Gmail bounces to the Google Workspace marketing page | A signed-out `mail.google.com` redirects there instead of to the account chooser | The email reader treats any non-`mail.google.com` Google host as signed out and opens the real sign-in form |
| The browser screenshot never appears in chat | The streaming path only forwarded text and approvals | `image` is passed through the final message event, and the UI renders it under the reply |
| A coding request always offers OpenCode | The work handler treated every code-ish request as an OpenCode job | Direct replace/add edits and model-drafted whole-file edits run first. OpenCode is only used for an explicit `/work` or `opencode ...` request |
| A drafted code edit replaced the whole file with a fragment | A small model returned only the changed lines | Mitsu asks for the complete file, shows a preview, and keeps a `.mitsu.bak` copy before a full rewrite. The user approves the write |
| Activity lines appear only after the work finishes | The streaming path called the agent without an emit callback | The agent now pushes activity into a queue that `reply_stream` drains while the action runs |
| A desktop notification says just `t` / `b` | `tests/test_full.py` called the real `notify-send` during `pytest` | Tests inject a fake sender and `PYTEST_CURRENT_TEST` / `MITSU_NO_NOTIFY=1` suppress real toasts. The chat path never sends replies through `notify-send` |
| Running the tests switches the desktop workspace | `test_workspaces_safe` called the real `focus_work()` | The test stubs the compositor lookup, so it exercises the fallback without moving your windows |
| Running the tests wipes real memory | No `tests/conftest.py`, so a test that saved a `MemoryStore` wrote to `~/.local/share/mitsu/memory.json` | `tests/conftest.py` points `MITSU_DATA_DIR` at a throwaway directory for the whole session |
| “fix X in app.py to return hello” is handed to OpenCode | `_CODE_IN` captured `app.py to return hello` as the path, so the suffix check failed and the request fell through | The path is cut at the first token that looks like a file; the rest joins the task. `_CODE_TARGET` also handles “fix app.py so …” |
| A password typed in chat ends up in `memory.json` | Long-term memory refused secrets, but the raw conversation window was saved verbatim | `MemoryStore.remember_turn` redacts a credential turn and scrubs any echo of the value before writing |
| Mitsu says “I'll keep that password in mind” | The system prompt said nothing about credentials | The prompt now forbids repeating a credential or claiming to remember it |
| “open browser and type …” fails on Windows and macOS | `_chromium()` only searched PATH for Linux binary names; Chrome is never on PATH there | `find_browser()` checks the Windows application folders and `/Applications` on macOS, then falls back to PATH |
| The browser sends a Linux user agent on every OS | The UA string was hardcoded | `_user_agent()` picks the platform token for the host |
| `mitsu autostart` does nothing on macOS | It fell through to the Linux `.desktop` branch | macOS writes a LaunchAgent plist at `~/Library/LaunchAgents/com.mitsu.app.plist` |
| No desktop notification on Windows | `_os_toast` only knew `notify-send` and `osascript` | Windows uses a PowerShell toast through the WinRT API |
| Mitsu opens its own Chromium instead of the browser I actually use | The driver only ever called `find_browser()`, ignoring the desktop association | `mitsu/browser/default.py` resolves the `https` handler per OS and Mitsu drives that browser; `MITSU_BROWSER` overrides it |
| “I typed … into Firefox” when Firefox was never scripted | Firefox and Safari do not expose the DevTools protocol Playwright needs | The real default window is opened through the OS, the page is read by a hidden Chromium when available, and the reply says it opened the results instead of typing |
| The maximized browser still renders a 1280×800 page | The Playwright context forced a fixed viewport | The context uses `no_viewport=True`, so the page follows the real window size |
| “what's on my screen?” misses text on a 4K panel or second monitor | The capture was thumbnailed to 960px (and 1280px in the vision path) | Both paths keep native resolution and capture the whole virtual desktop; a large PNG is re-encoded as JPEG at the same dimensions |
| “open brave and search for arch linux news” says it couldn't find an app called “brave and search for arch linux news” | The browser patterns only knew `browser`, `chrome`, and `chromium`; `brave` fell through to the app launcher, which received the whole phrase | The browser patterns now accept Brave, Firefox, Edge, Safari, Vivaldi, Opera, Chrome, Chromium, and “my/default browser”. A compound “open <browser> and search/type/go” runs in that browser |
| “open brave and search …” opens a plain Brave window and stops | The driver always resolved the desktop default and ignored the browser the user named | `default_target(prefer)` resolves the named browser; `BrowserSession.configure()` switches to it and only then types the query |
| Chat says “I closed the browser” although nothing closed | The local model answered the turn and narrated an action it never ran | The action layer now handles close/focus, and an unmatched action returns a capability reply. The persona forbids claiming any action that is not in the action result |
| “turn up the volume” gets “I can't control the volume” | There was no system action layer, so the turn went to the model | `mitsu/desktop/system.py` changes volume, mute, media, brightness, lock, Wi-Fi, Bluetooth, and battery through the real tools, then reads the new state back |
| The browser opens in a column the user cannot see | niri's scrolling layout placed the new window in a second column, off-screen | After opening or navigating, Mitsu asks niri to focus the matching window and records whether focus worked. The reply says “brought its window to the front” only when the compositor confirms it |
| “set the volume to 30” does nothing | Only relative up/down was implemented | `set_volume()` accepts an absolute percentage and clamps it to 0-150 |
| Turning Wi-Fi off runs immediately | The radio commands were not routed through the approval layer | Wi-Fi and Bluetooth power changes queue a `run_command` action and wait for Allow once |

## Voice commands, tone, and the window

| Symptom | Cause | Fix |
|---|---|---|
| Saying "open Firefox" gets a normal chat reply instead of launching it | The launch handler lived only in the non-streaming reply path, but the window talks over the WebSocket streaming path | Both paths now run the same command handler. The reply says `Opening ...` and the app is launched. A single word, a quoted name, or a path counts; "run the tests" stays a chat turn |
| Mitsu never notices that the voice sounds angry or sad | Tone was inferred from the words alone | The recorder now estimates energy and pitch on the captured audio and tags the turn angry, sad, happy, calm, or neutral. This is a lightweight heuristic, not a trained emotion model |
| The tone is detected but the reply ignores it | The window cleared the tone value before building the message | The tone is copied into the payload first and cleared after sending |
| Closing the window makes Mitsu disappear on Linux | Close hid the window, but the native Linux window has no tray icon to bring it back | Close now minimizes into the dock or taskbar on Linux and macOS. Windows still hides to its tray icon |
| Mitsu argues or lectures when the request is blunt | The base persona allowed pushback, so the tone was treated as an invitation to debate | The persona now forbids arguing, moralizing, and jealousy, and answers the request. An upset tone gets a calm, short reply |
| The provider and model buttons seem dead | Those controls live in the drawer behind the `☰` button, and a custom list needs a click on a row | Click `☰`, then Provider or Model, then a row. This was checked in both Chromium and WebKitGTK, the engine the native window uses |
| The controls snap open with no motion | The drawer and lists had no transition | The drawer slides in, the scrim fades, the lists pop, buttons press, and `☰` rotates 90°. All of it is disabled under reduced-motion |

## Install, updates, and packaging

| Symptom | Cause | Fix |
|---|---|---|
| `mitsu` command not found | The package was not installed into the active environment | `./install`, or `python3 -m pip install -e .`, then restart the shell |
| `install.sh` fails in zsh or fish | An old installer was bash-only | Run `./install` or `python3 scripts/install.py`. Both are shell-independent |
| Window does not open, terminal prints a URL | pywebview or WebView2 is missing | `python3 -m pip install pywebview`; on Linux you may also need `python3-gobject`. The browser UI still works |
| Window fails after an upgrade with `No module named ...` | The old process or an old editable install is still active | `python3 -m pip install -e ".[tray,native,voice,dev]"`, then restart `mitsu` |
| `GLib-GIO-CRITICAL ... g_application_run() cannot acquire the default main context` | Two GLib loops in one process; the tray thread took the main context | Fixed: the window runs alone on Linux and the tray is only used in browser-fallback mode |
| `PyInstaller WinError 5` while rebuilding Windows | A stale `mitsu.exe` is still running under Wine | `wineserver -k`, wait five seconds, rebuild, then `git checkout -- packaging/mitsu.spec` |
| Packaged app prints `invalid choice: from multiprocessing.resource_tracker...` | PyInstaller makes `sys.executable` the app, so Python's resource tracker re-enters the CLI with `-c` | Fixed in `mitsu/__main__.py`: frozen builds handle the tracker command and call `freeze_support()` |
| Linux CI fails with `Cannot uninstall pip ... no RECORD file` | The Linux runtime step exported `/usr/lib/python3/dist-packages` globally, so setup-python imported Debian's pip | Use a `--system-site-packages` venv: pip and typing_extensions come from the venv, while GTK still comes from the distribution |
| Linux CI fails with `cannot import name 'sentinel' from 'typing_extensions'` | Debian's old `typing_extensions.py` was collected from global `dist-packages` and shadowed the build environment | The Linux venv force-installs a modern `typing_extensions` ahead of the system copy |
| Packaged Windows server starts but the smoke test times out | `/api/health` waited for the internet and Ollama while the probe gave up after one second | Health now bounds both external probes to one second; the smoke check allows ten seconds for a cold start |
| `The configuration 'macos-14-arm64-us-default' is not supported` | GitHub retired macOS 14 runners on November 2, 2026 | Build on `macos-15` (arm64) |
| Packaged macOS app opens a blank window | PyInstaller stores data under `Contents/Resources`, not beside the executable | Fixed: the UI lookup also checks `Contents/Resources/ui` |
| A packaged build asks to `pip install` a missing Python package | Frozen builds do not have pip; the dependency was not included in the build | Rebuild with the dependency installed. The source install still uses the setup screen |
| `/work` says OpenCode stopped responding | The OpenCode CLI keeps running after a provider error and never exits | Mitsu reads the event stream line by line, kills the process on an error event, and caps a work run at 90 seconds |
| OpenCode edits the wrong folder | OpenCode reads `PWD` instead of the process working directory | Mitsu sets `PWD` to the approved workspace and passes the same folder as the process cwd |
| `/work` wants to use the whole home folder | No workspace was set in Settings | Mitsu uses the workspace, then the folder named in the request, then `~/Mitsu Workspace`; set a workspace in Settings for a permanent project folder |
| `/work` spends paid API credits | OpenCode used its default paid model | Mitsu defaults to `opencode/deepseek-v4.1-flash-free`; override with `MITSU_OPENCODE_MODEL` |
| OpenCode says it is out of credits or the context is too small | The selected OpenCode model has no quota or a tiny context | Add credits in OpenCode, or set `MITSU_OPENCODE_MODEL` to a model with a larger context. Mitsu reports the error instead of hanging |
| The packaged app cannot open a browser | Playwright or a Chromium binary was not included in the build | Install the `browser` extra (`pip install -e ".[browser]"`) and a system Chromium. Mitsu uses the system browser before downloading one |
| Old answers after an update | The running server keeps the code from process start | Restart `mitsu` |
| The UI still looks like the previous build | The browser cached `app.js` or `styles.css` | Assets are served with `Cache-Control: no-store` and versioned URLs. Hard-refresh one ancient tab if needed |

## Tests

If you change provider routing or voice behavior, run:

```bash
python3 -m pytest -q
```

The suite covers the local model selection, request limits, streamed reply
events, microphone selection, clipping repair, VAD, TTS pause, and the provider
fallback paths.
