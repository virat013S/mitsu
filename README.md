# Mitsu

Mitsu is a desktop assistant that stays out of the way until you talk to it. It
runs a small local server, opens a window (or a browser tab), and keeps a mic
open for normal speech. You can also type. Replies can be spoken aloud.

The voice stack runs on your machine. The model is your choice: a local Ollama
model by default, or a hosted provider if you add a key. Nothing requires an
account to get started.

It is closer to a desktop sidekick than a chat page: it can remember small
things, find files, open real apps, look at your screen when you ask, run tasks,
and work in a project folder. It is a normal app you install and run, named
Mitsu and nothing else.

## What's new in 1.0.81

**Self-contained desktop installs (no manual steps).**
Every desktop format now bundles ffmpeg/ffprobe, pins a compatible
`av` for faster-whisper, and the Windows installer installs the
Microsoft Edge WebView2 runtime when it's missing. The `.deb` and
the source installer declare their system dependencies (ffmpeg,
PortAudio, AppIndicator) up front; a missing pip/ensurepip is
bootstrapped automatically, and a missing tray namespace fails
softly instead of looking like a crash.

**Mitsu's own browser, inside Mitsu.**
The Browser dock (Alt+B) is a full main-area window showing the same
live Chromium page Mitsu drives — with Mitsu's *own* profile and
logins, headless by default so no separate browser window ever pops
up. You can click, scroll and type in it or take over to the real
window; when a site needs a login, Mitsu opens it there, asks you to
sign in inside its browser, then continues the task itself. The
autonomous loop can search, open, outline, click and type in pages,
see the screen (`look_at_screen`), and click by sight
(`click_by_sight`, approval-gated).

**It understands goals, not just commands.**
State a goal in your own words ("create an aternos server for me")
and Mitsu decides the steps, tools and skills itself: site/service
goals go to the web work loop, coding goals to the build pipeline,
diagnostics to the deskwork loop. A loop guard stops repeated or
ping-ponging steps, tool outputs are secret-redacted, risky steps
wait for your approval, and every finished loop leaves a local
trace. Every prompt carries a standing self-awareness block: who
Mitsu is, who you are (profile + remembered facts), which
provider/model is answering, and a recap of this conversation.

**More channels and tools.**
Discord (allowlisted user/channel, bots ignored) and Telegram
(including voice-note transcription) channels; a Google connector
(`mitsu connect google`, Gmail + Calendar OAuth, tokens stored
0600); an OpenAI-compatible API (`/v1/models`,
`/v1/chat/completions`, streaming supported); Docker-sandbox code
execution (`mitsu sandbox`, refuses to run untrusted code on the
host); SQL read-only queries; PDF text extraction; TF-IDF +
fuzzy/hashing-vector document-memory search; trace-driven skill
optimizer (`mitsu optimize`); routing evals and benches
(`mitsu eval`, `mitsu bench`); starter presets (`mitsu init
--preset`); a telemetry card; one-shot chat reminders; calendar
.ics import (`mitsu calendar import`, file or URL); and speaker
verification against the enrolled voiceprint (reported by server
transcription, optional voice-only gating).

**Honest context meter.**
The ctx meter now shows each model's real window: OpenRouter
models use the provider-reported `context_length`, Ollama models
their native context, everything else a labeled fallback table.
"ctx 1.1k / 256k" is not an error — Mitsu sends its short history
window (system + memory + last turns), not the model's full 256K,
so low percentages are normal.

## What's new in 1.0.76

**Android app — wake word that works in the background, setup, and voice.**
"Hey Mitsu" now runs as a real background assistant: one free-form Vosk
recognizer (larger English model, voice-recognition mic source, software
gain for quiet speech) fuzzy-matches the wake phrase — including common
mishearings of the name — and, in Dynamic Island or Gemini-sheet style,
captures and executes the command *in the service* (call, message, open
apps, torch, lock the screen, alarms, web search/browse) and speaks the
result, without the app being open. The island needs the "display over
other apps" permission; without it, commands still run and speak.
First launch asks for your name, personality preset, wake style, and
permissions. Startup speaks a time-of-day greeting ("Good afternoon,
Mitsuki! What are we working on?"). Settings gained a **Mitsu voice**
section: system voice picker (including the male **Dante** preset),
pitch, speech rate, and a test-voice button. Also: lock-the-screen by
voice (accessibility or device-admin, user-approved), fuzzy contact
matching for misheard names ("dead" → Dad), latest-version questions
answered from live web sources instead of stale model memory, chat
session delete/rename and long-press message options (copy, edit &
resend, speak, share, delete), a Gemini cloud preset, GPU-acceleration
toggle for on-device models, and 429/503 retry on throttled gateways.

**Desktop — runs at login, wake opens the app, email drafting.**
`mitsu autostart` now starts the background server at login
(`mitsu serve`, or `mitsu autostart --remove` to undo). The wake-word
toggle is remembered across restarts, and saying the wake word with no
Mitsu window open launches the app window against the running server.
"Write an email to my boss for holiday" drafts the email with the model
and opens it prefilled in Gmail's compose window — never sent for you.

**More agentic loops: pilot driving, briefings, deep research.**
Deskwork loops now carry a loop guard (repeated or ping-ponging tool
calls are warned about, then stopped). Ask for a morning/daily briefing
and Mitsu combines unread Gmail, your scheduled routines, today's
headlines and a system snapshot into one spoken-friendly summary.
"Research X" runs the multi-source research engine from chat with
cited sources. "Pilot mode: …" lets the deskwork loop drive the real
GUI — typing text, pressing keys and pasting into apps — one
approval-gated step at a time, continuing from each verified result.
Unmatched goals in your own words go to the same autonomous work loop —
Mitsu picks the tools, skills and order itself (risky steps still ask
first, and a loop guard stops repeated or ping-ponging steps; tool
outputs are secret-redacted and every finished loop leaves a local
trace). Persistent read-only **operatives** can watch a goal on a
schedule, keep their own notes between ticks, and report back
(`mitsu operative add|list|run|remove`, or ask in chat). One-shot
chat reminders ("remind me in 30 minutes to stretch"), skill installs
from a folder or git URL (`mitsu skills install …`, approval-gated in
chat), browser page outlines for grounded clicking, and calendar
events from a local `calendar.ics` in briefings round out the set.
The loop can also see the screen (`look_at_screen`, vision-grounded
`click_by_sight`, coordinate clicks), run untrusted code only inside a
network-less Docker sandbox (`run_sandbox` / `mitsu sandbox`), and
search a local TF-IDF document-memory index. Briefings prefer a
connected Google account (Gmail/Calendar via OAuth, `mitsu connect
google`) and add music now-playing plus disk/load health; a Telegram
channel (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) can drive Mitsu by
message, agent runs leave local traces with skill-usage stats
(`mitsu skills stats`), routing decisions have an offline eval suite
(`mitsu eval`), and speaker verification against the enrolled
voiceprint is available (`mitsu voiceprint verify`, reported by
server transcription).

## What it does

- Listens continuously after startup. There is no wake word by default. The mic
  pauses while Mitsu is speaking so it does not answer itself. An optional
  wake word answers only to "mitsu", matched against a voiceprint you enroll
  yourself (no pretrained named-assistant model is included).
- Speaks with a local Piper voice. Speech recognition uses faster-whisper.
- Uses the Ollama model you pick. Auto mode falls back to an installed chat
  model when nothing is selected. No local model is required or bundled.
- Streams local replies token by token instead of making you wait for the whole
  answer.
- Talks to OpenAI, OpenRouter, Gemini, Anthropic, OpenCode Zen/Go, Pollinations,
  and any OpenAI-compatible endpoint. Keys live in the OS keychain.
- Finds files on disk and opens apps, folders, files, and websites for real.
  It reports the path or app it used, and says so when nothing matched.
- Gives you personal terminal sessions inside Mitsu. Open the Terminal dock
  with the header button or `Alt+T`, create tabs, type commands, send Ctrl+C,
  clear output, and keep the GUI controls alongside it. Commands Mitsu itself
  sends to a terminal wait for your approval with a preview.
- Diagnoses and fixes local computer problems on the real machine. When you
  describe a broken device or say "look at it yourself" / "use the terminal
  yourself", Mitsu runs actual approval-gated checks, reads their output, and
  either asks the selected model for the next step or follows a built-in
  diagnostic plan if the model is unavailable or refuses. It never answers a
  local problem by claiming it is a cloud AI with no access, and never narrates
  fake actions it did not run.
- Answers OS, hardware, disk, Bluetooth, Wi-Fi, and top CPU process questions
  from real read-only probes (`/etc/os-release`, `/proc/cpuinfo`,
  `/proc/meminfo`, `lspci`, `bluetoothctl`, `nmcli`, `ps`) instead of letting
  a chat model guess specs
  or invent terminal output. Missing tools or failed probes are reported as
  failures. Plain chat replies are also checked in code: a fabricated stage
  direction, shell block, or "I ran `…`" claim is never shown as real work —
  the proposed command becomes an approval request, or Mitsu plainly says
  nothing ran. Old fabricated turns are filtered out of chat history.
- Has a real multi-step coding agent that reads, writes, runs, and verifies
  project code in a folder you choose. It can pause, resume, or cancel, and
  reports failed checks instead of calling a broken project done. While it
  works, Mitsu can pause and ask you a clarifying question in the chat, and
  you can switch the active task's provider/model from the Live task model
  card without starting over.
- Speaks real Language Server Protocol with installed language servers for
  diagnostics, definitions, references, hover, symbols, completions, and
  approval-gated rename — in the Code intelligence card, through
  `/api/codeintel/*`, and as agent tools inside coding tasks.
- Runs real git workflows: read-only status, diff, log, branches, stashes, and
  PR list plus approval-gated stage, commit, branch, stash, push, and pull
  request creation — in the Git card, through `/api/git/*`, and as agent tools.
  Git runs with fixed argument vectors (never a shell) inside your home or
  workspace.
- Connects to real Model Context Protocol (MCP) servers over stdio or
  Streamable HTTP and exposes their tools, resources, and prompts — in the MCP
  servers card, as coding-agent tools, through `/api/mcp/*`, and in chat with
  “mcp servers” / “mcp tools <server>” / “call mcp <server> <tool> {…}”.
  Adding/removing servers and every tool call use one-shot approval tokens and
  are audited; destructive tools are classified sensitive.
- Supports declarative plugins: a folder with `plugin.json` can add skills and
  MCP servers. Install a local folder, `.zip` or `.tar.gz` from the Plugins
  card with approval, toggle it on/off, or uninstall managed plugins. Archives
  are validated against path traversal, symlinks, absolute paths, and size
  limits before anything lands in your plugin folder.
- Runs a real multi-agent fleet in parallel: a planning agent splits a goal
  into 2–5 specialist subtasks (or you pick the specialists), workers run
  concurrently in their own child tasks, research workers cite fresh web
  search results, and a synthesis turn merges the surviving reports. Start it
  from the Agent fleet card, `/fleet <goal>`, or “use the fleet to …”; workers
  only read and report and never touch files or run commands.
- Hands real coding work to OpenCode in your workspace when you ask for it
  (`/work fix the failing test`). OpenCode reads, edits, and runs the project;
  Mitsu reports what it changed and which tools it used.
- Remembers first-person facts from normal conversation (name, work, location,
  preferences) without waiting for "remember". Passwords, keys, and recovery
  codes are never stored.
- Can look at the screen when you ask a visual question. The request is the
  permission; frames are not kept.
- Changes personality in Settings: friendly, professional, playful, sarcastic,
  angry, calm, minimal, or your own custom instructions. The style changes how
  it talks, never what it is allowed to do.
- Has short-term and long-term memory, tasks, research, file tools, and a
  multi-step coding agent that builds projects in a real folder.
- Asks once before a shell command, file write, or screenshot. The approval is
  a one-shot token; there is no silent execution.
- Has a separate superuser console for commands that need it. It is locked
  until you set a pass phrase, every run is logged, and a destructive-command
  blocklist applies.

## Desktop actions

You talk to it normally. These are real actions, not suggestions:

```text
find hee-hee_hanush in my disk
open brave
open ~/Documents/resume.pdf
open ~/Documents
open report.pdf with LibreOffice
open github.com
open terminal
open a terminal and run git status
read ~/notes.md
list my Downloads
what's on my screen?
run echo hello
write hello to notes.txt
type hello into Kate
press ctrl+alt+t
copy hello there to the clipboard
what's on my clipboard?
move draft.txt to Documents
copy draft.txt to backup.txt
rename draft.txt to final.txt
make a folder called invoices
delete old.txt
save this to a file named notes.txt
write an email to my boss for holiday
open browser and type mitsu desktop agent
open brave and search for arch linux news
go to github.com
go to example.com in firefox
turn up the volume
set the volume to 30
pause the music
dim the brightness
lock the screen
focus brave
close brave
battery status
what are my system specs?
which operating system am i using?
which wifi network am i connected to?
show my bluetooth devices
which processes are using the most cpu?
replace hello with goodbye in notes.txt
add "print('hi')" to hello.py
fix the greeting in app.py
```

- **Disk search** compares the name you give against files and folders under
  your home and workspace. It uses `fd` when available, then Unix `find`, then
  a Python walk on Windows. Results are real paths with size and date. A miss
  is reported as a miss.
- **Open anything** resolves what you name and actually starts it: installed
  apps, files, folders, and URLs. "open brave" opens the browser app, while
  "go to github.com" opens the website; "open ~/Documents" opens the folder in
  the file manager; "open report.pdf with LibreOffice" starts that named app
  instead of the default handler. A missing path or unknown app is reported
  plainly rather than answered with "opened".
- **App launching** reads the installed `.desktop` entries instead of passing a
  spoken phrase to `gtk-launch`. "chrome" resolves to Chromium when Chrome is
  not installed, and the reply names what opened. Windows and macOS fall back
  to their native launchers. "open terminal" means Mitsu's own Terminal dock,
  not an external terminal app; ask for a named terminal such as
  "open alacritty" to launch one externally.
- **Terminal apps** (`.desktop` entries with `Terminal=true`, such as `btop`,
  `nvim`, `yazi`, `vim`) and bare CLI/TUI executables on `PATH` (such as
  `lazygit`, `git`, `less`) open inside a real terminal window — `alacritty`,
  `kitty`, `foot`, or whichever terminal your desktop defaults to — with a
  UTF-8 locale (`C.UTF-8`) so box drawing and TUI rendering work. The launch
  reports its real result: if no terminal emulator can start, Mitsu says so
  instead of pretending a window opened.
- **Plain URLs** hand off to your default browser (`xdg-open`) without taking
  over an already-open window or asking for approval. Only a named browser or
  a page Mitsu needs to read drives a managed browser window.
- **Desktop input** types text into the focused window or a named app, presses
  key combinations (`ctrl+alt+t`, `super`, `F5`, `page down`), and reads or
  writes the clipboard. Typing and key presses need one approval; a copy or a
  clipboard read runs directly because it changes nothing.
- **File operations** move, copy, rename, and trash real files and create
  folders. Each change is approval-gated. Deletions go to the XDG trash, with a
  manual trash fallback on mounts where `gio trash` refuses (such as `/tmp`);
  nothing is silently deleted for good.
- **Browser control** opens the browser you actually use: Brave, Chrome,
  Edge, Vivaldi, Opera, or Chromium from the desktop's `https` association,
  in a maximized real window. A browser you name wins over the default, so
  "open brave and search for arch linux news" drives Brave even when another
  browser owns `https`. A bare "open the browser" uses that browser's own
  default search engine, read from its profile (Brave Search for Brave,
  Google for Chrome/Chromium, and so on), not a hardcoded search host. Mitsu
  clicks the engine's search box, types the query with a human delay, presses
  Enter, reads the results, and returns the links plus a screenshot. It then
  asks the compositor to bring that window to the front and reports whether
  that worked; a window that stays off-screen is not described as visible.
  Firefox and Safari cannot be scripted; Mitsu opens the page in that browser
  and reads it with a hidden Chromium when one is installed, so the answer
  never claims to have typed where it could not.
  Mitsu keeps one browser window across turns. It drives the profile you
  already use — your bookmarks, extensions, and signed-in sites — rather than
  a lookalike profile with none of them. Chromium allows one process per
  profile, so when your browser is already open Mitsu asks once before
  closing and reopening it, and asks it to restore your tabs. Your own
  browsing is never silently taken over.
- **Unread Gmail** is read from your own browser profile: "what are my
  unread emails? describe them" opens Gmail, collects the unread rows, and
  describes sender, subject, snippet, and time. No Google API key or OAuth
  client is needed. If Chromium is already open, approve its one restart and
  the same profile comes back with your tabs and Gmail session intact.
  Reading changes nothing. Sending, replying, and deleting are not performed
  by this reader and still go through the normal approval flow.
- **Other AIs on request** say "ask Claude to…", "use Gemini to…", "take
  help of another AI", or "get a second opinion from DeepSeek". Mitsu sends
  the request to that provider and labels the answer with the provider and
  model. If the named model cannot answer (no key, empty balance), Mitsu says
  so and, when another configured AI is available, labels that answer as the
  fallback instead of pretending it came from the one you named. Saying "use
  Gemini to build a page" runs the local build pipeline with that model.
- **Reconnects keep the answer.** If the window's connection drops while a
  reply is being written, Mitsu finishes it and holds it for two minutes; the
  answer appears when the window reconnects instead of vanishing.
- **Attachments** take any image, video, PDF, or text/code file from the
  paperclip in the composer. Mitsu reads text directly, sends images to a
  vision model, and samples evenly spaced frames from videos. Files are saved
  under `~/.local/share/mitsu/uploads` and the original is never modified.
- **Video call** opens the webcam in a modal and sends one small (384px)
  frame at a time to the vision model, which describes your expression and
  surroundings. Frames are not recorded or stored. It uses the same vision
  model as screen awareness (`lfm3`/`llava`/`moondream` locally). The first
  look can take longer while the local model loads; later looks are much
  faster, and every request has a hard timeout with a readable error.
- **Coding** requests that name a file are drafted and written with approval.
  "Build me a …" starts Mitsu's own coding agent in a real folder instead of
  opening OpenCode. It works in the same loop a developer does: list and read
  files, write or edit them, run project commands, see the output, fix what
  fails, and pass an independent syntax check before it finishes. Every step
  appears live in Activity and the task log, and you can pause or cancel it
  there. If a provider is busy, it retries and falls back to another configured
  model, logging which model answered; if nothing could be written, the empty
  starter folder is removed rather than left behind as a fake project. An
  explicit `/work` or `opencode …` request still runs the OpenCode CLI headless.
- **System controls** change the real machine and read the result back:
  volume up/down/set/mute, play/pause/next/previous, brightness up/down/set,
  screen lock, battery, Wi-Fi and Bluetooth status. Turning Wi-Fi or Bluetooth
  on or off asks for approval first. A missing tool is reported by name.
- **Local troubleshooting** handles broken hardware and system problems with
  real commands instead of a generic checklist or a denial. See
  [Local troubleshooting](#local-troubleshooting).
- **Windows** can be focused or closed by app name. Closing is approval-gated,
  and closing the browser Mitsu opened closes only that browser window. On
  Linux it queries the real compositor — Hyprland (`hyprctl`) or niri — verifies
  that focus actually changed or the window actually disappeared, and reports
  an unsupported compositor as a clear gap. Windows and macOS use their native
  focus calls.
- **Screen awareness** captures the whole virtual desktop at native
  resolution — every monitor, no shrinking — so small text is still legible.
  "what's on my screen?" sends those pixels to the vision model and discards
  them afterwards; nothing is written to disk.
- **Direct file edits** replace text or add lines without handing the job to
  another agent. "replace X with Y in file" shows the match count and waits for
  approval; "add X to file" appends it.
- **Drafted code** asks the current model for a complete file, shows a preview,
  and keeps a `.mitsu.bak` copy before a full rewrite. The write still needs
  your approval.
- **Risky actions** (shell command, file write, screenshot) put a card in the
  window first. Allow once runs that one action; Cancel discards it. The
  approval token is revoked after use.
- **Sensitive files** such as `.env`, `.ssh`, keychains, and password stores
  are skipped by search and refused by read, even if asked directly.
- If a small local model returns a placeholder such as `auto-ok`, Mitsu retries
  once with a direct instruction and otherwise says it did not get an answer.
  It does not show the placeholder as if it were a reply.

```text
solve my computer problem, my bluetooth doesn't work with my earphones
fix my wifi
why is my microphone not working?
check my disk space
you can look that by yourself
you have access to the terminal, do it by yourself
done?
```

- **Real checks, one approval at a time.** Mitsu identifies the topic
  (Bluetooth, Wi-Fi, audio, camera, printer, display, disk, performance,
  input devices, packages, USB, or general system health) and queues a safe,
  read-only diagnostic command such as `rfkill list bluetooth` or
  `systemctl status bluetooth` as an approval card. Nothing runs until you
  approve; denying cancels it.
- **Output drives the next step.** After a command finishes, its actual
  stdout/stderr/exit code is recorded and sent as an observation to the model
  you selected in Settings. The model can call one JSON tool per turn —
  `run_command`, `read_file`, `list_files`, `search_files`, `write_file`,
  `edit_file`, or `finish`. Read-only tools run directly; every command, write,
  and edit waits for its own one-click approval. Chained approvals appear in
  the same chat and keep your speech preference. If the model proposes a
  destructive command on the blocklist, Mitsu refuses it and tells the model
  why instead of running it.
- **Honest fallback, no silent local switch.** If the selected model is
  rate-limited or temporarily unavailable, Mitsu retries once, then tries
  another configured model (never silently switching a cloud choice to local
  Ollama). If the model still fails or replies with prose/refusal instead of a
  tool call, Mitsu continues with the built-in diagnostic plan for that topic.
  When a read-only check shows an obvious fix (for example rfkill reports
  Bluetooth soft-blocked), Mitsu proposes that exact fix as the next approval;
  it never claims a fix was applied unless the command actually ran and
  succeeded.
- **Honest summaries and status.** Every final answer lists the real checks
  and their output excerpts, states plainly when only read-only checks ran and
  no changes were made, and reports each change as succeeded or failed. Asking
  "done?", "did you fix it?", or "status" re-attaches the pending approval if
  one is waiting, and otherwise reports whether the last run actually changed
  anything. Denying a queued approval records that the run stopped there (with
  the checks and changes that really happened before it), and a status
  question with nothing running is answered locally instead of being handed to
  a chat model. A fresh request like "fix my bluetooth" still starts new work
  even with a result on record.
- **No cloud-AI denial or fake narration.** Mitsu runs locally on your machine
  with real approval-gated terminal, filesystem, app, and desktop tools. Its
  prompt in every personality preset — including Minimal and Custom — forbids
  claiming it is a cloud AI with no local access, telling you to paste commands
  it can run itself, or writing fake stage directions such as
  `*(Running a quick diagnostic check...)*`. Follow-up phrases like "look at
  it yourself" resolve to the recent problem topic from conversation memory and
  continue the real approval flow.

## Terminal sessions

Mitsu has a built-in Terminal dock alongside the rest of the UI. Open it from
the **Terminal** button in the header, the Terminal card in the Activity rail,
or with `Alt+T`. The desktop GUI stays available while it is open.

- **Session tabs** — `+ New` starts a personal shell session, tabs switch
  between sessions, `Close` ends the active one, and `Hide` collapses the dock
  while sessions keep running. You can keep up to eight sessions open.
- **Interactive input** — type a command and press Enter. Up/Down walks your
  local input history. `Ctrl+C` interrupts the foreground command (the Ctrl+C
  button does the same), `Clear` wipes only the visible scrollback, and the
  output pane auto-follows new output until you scroll up.
- **Safe output** — shell output is plain text. ANSI colours, cursor moves,
  OSC title/link sequences, backspaces, carriage returns, and tabs are decoded
  or stripped before display, and the browser renders it as text rather than
  HTML, so terminal output cannot inject markup or scripts.
- **Agent commands need approval** — "open a terminal and run git status"
  creates the session, queues the command as `terminal_run` with a preview,
  and sends nothing until you approve. Denying sends nothing. Destructive
  commands on the blocklist are refused before a session is created. A session
  closed before approval returns an honest "terminal missing" result.
- **Real shells, confined folders** — on Linux/macOS each session is a real
  shell attached to a PTY; Windows falls back to a pipe-backed shell. The
  starting folder is confined to your home directory or the workspace. Mitsu
  picks `bash --norc --noprofile`, then `zsh -f`, then `sh` instead of a
  prompt-probing shell like fish that would stall in a bounded text view. Set
  `MITSU_TERMINAL_SHELL` to override the choice (for example
  `MITSU_TERMINAL_SHELL="bash --norc --noprofile"`).
- **UTF-8 locale** — each session forces `LANG`/`LC_ALL`/`LC_CTYPE` to
  `C.UTF-8` when the inherited locale is not UTF-8 (for example `LANG=en_IN`),
  so CLI and TUI apps such as `btop` start and render correctly.
- **In-memory only** — sessions live for the life of the app process and are
  closed when Mitsu exits. No terminal transcript is written to disk. The
  original one-shot HTTP runner (`POST /api/terminal/run`) is still available
  and remains approval-gated.

## Coding work

Mitsu edits files itself. Small, exact changes run through the direct editor:

```text
replace the old timeout with 30 in config.py
add "import os" to main.py
fix the greeting in app.py
```

For a broader change, Mitsu asks the model you already selected for the
complete new file, shows you a preview, and writes it only after you approve.
The previous file is kept as `<name>.mitsu.bak`, so a bad draft is easy to
undo. This is ordinary Mitsu work; OpenCode is not required.

### Building a project

Ask in plain language, type it in the Build panel, or call `POST /api/build`:

```text
build me a pomodoro timer web app
build a python cli calculator with tests
```

Mitsu creates a new folder under your workspace (`~/Mitsu Workspace` by
default, or the folder you give it) and runs its coding agent there. The agent
has a small set of tools — list files, read, write, edit, search, run a command,
finish — and sees the result of each call before choosing the next one. It
reads the starter scaffold, replaces the placeholder files, runs syntax checks,
and if anything fails it gets the exact error and fixes it. Syntax verification
runs in-process for Python and through Node for JavaScript; a project cannot be
marked complete while checks fail. Workspace paths are confined to the project
folder, `.git` and path escapes are refused, destructive system commands are
blocked, and the write grant is revoked when the build ends.

Each build is a normal task: progress, current step and output appear in the
Tasks list, the Build panel updates live, and pause, resume, or cancel work at
any time. If the selected provider is rate-limited or unreachable, Mitsu tries
a transient retry, then another configured model, and records the switch in the
task log. A cancelled or failed build that wrote nothing removes its empty
folder.

OpenCode is still available when you want its own agent loop:

```text
/work add a docstring to greet.py and run the tests
opencode update the README install steps
```

That path shows the folder and model first, runs OpenCode there, and returns
its summary and the tools it used. It defaults to OpenCode's free model so it
does not spend paid credits without asking. Set `MITSU_OPENCODE_MODEL` to use
a different one:

```bash
MITSU_OPENCODE_MODEL=opencode/big-pickle mitsu
```

Browser control needs Playwright plus a Chromium-family browser or its own
download. It follows the desktop default (`xdg-settings` on Linux,
LaunchServices on macOS, `UserChoice` on Windows); set `MITSU_BROWSER` to a
name or absolute path to override that. Firefox and Safari are opened through
the OS rather than silently replaced. If nothing usable is installed, the
reply says so instead of pretending a window opened.

### Clarifying questions and mid-task model switching

A coding or troubleshooting loop can stop and ask you a question instead of
guessing. The question appears as a card in the chat with any suggested
options; pick one or type your own answer, and the same task continues with
what you said. Asking does not spend or create an approval token.

The **Live task model** card in the Activity rail can switch the provider and
model of whatever coding task or local troubleshooting loop is running right
now. The switch is logged, takes
effect on the next model turn of that task, and leaves queued approvals and
questions waiting; a task already running on another model is never silently
restarted. When no task is active the choice is remembered for the next desk
troubleshooting turn. REST: `POST /api/tasks/{task_id}/model`,
`POST /api/model/switch`, `GET /api/agents/live`; WebSocket:
`model.switch`, `question`, `question.answer`. Pending questions are at
`GET /api/questions` and answered with `POST /api/questions/{id}/answer`.

## Code intelligence

Mitsu talks to real language servers over stdio JSON-RPC and keeps one warm
per project root. Open the **Code intelligence** card in the Activity rail,
or call `/api/codeintel/*` directly.

- **Queries** — diagnostics, definitions, references, hover, document
  symbols, workspace symbols, and completions. The card asks for a source
  file (and optional workspace root) plus 1-based line and column for
  position queries.
- **Rename** — asks for approval first, then applies the server's edits
  inside the workspace. Edits outside the allowed workspace or inside `.git`
  are refused, overlapping edits are rejected before any file is written, and
  the approval token is consumed once.
- **Servers** — no language server is bundled. Mitsu discovers servers on
  `PATH` and lists what it found (and the exact install hint for anything
  missing) at the top of the card and at `GET /api/codeintel/servers`.
  Supported: Python (pyright-langserver, basedpyright, pylsp,
  jedi-language-server, ruff), JavaScript/TypeScript
  (typescript-language-server, vtsls), C/C++ (clangd), Rust
  (rust-analyzer), Go (gopls), JSON, YAML, Shell, HTML, CSS, Lua, Ruby, PHP,
  Java, Markdown, and SQL. Set `MITSU_LSP_<KEY>` (keys: `PYTHON`,
  `TYPESCRIPT`, `C_CPP`, `RUST`, `GO`, `JSON`, `YAML`, `SHELL`, `HTML`,
  `CSS`, `LUA`, `RUBY`, `PHP`, `JAVA`, `MARKDOWN`, `SQL`) to override the
  command for a language.
- **Agent tools** — `code_diagnostics`, `code_definition`, `code_references`,
  `code_hover`, `code_symbols`, and `code_rename` use the same servers inside
  a coding task. When no server is installed for a file type the tool returns
  the install hint, and the agent falls back to compiler/interpreter checks
  rather than retrying blindly.
- **Boundaries** — source paths and workspace roots must stay under your home
  directory or the workspace folder, server crashes/timeouts become readable
  errors, and language server processes are shut down when Mitsu exits. In
  this environment only `clangd` is installed; other languages report their
  install hint until you add a server.

## Git workflows

Mitsu runs real git workflows inside a repository under your home directory
or workspace, using fixed argument vectors (never a shell). Open the **Git**
card in the Activity rail, or call `/api/git/*`.

- **Read-only, no approval** — status (branch, upstream ahead/behind, staged,
  unstaged, untracked, conflicted, last commit, stashes), diff (working tree,
  staged, revision, path, context), log, branch list, stash list, and open PR
  list through `gh`.
- **Approval-gated changes** — stage all or chosen paths, commit (optionally
  staging all first or amending), create and switch to a branch, stash
  push/pop/apply/drop, push to a remote (optionally setting upstream), and
  create a pull request. Push and PR creation are marked sensitive. Every
  mutation consumes a one-shot approval token, writes an audit-history entry,
  and refuses with a clear error when the token is missing, denied, or already
  spent.
- **Guard rails** — the folder and repository root must stay inside your home
  directory or the workspace folder; option-like pathspecs, `..` escapes,
  control characters, and invalid branch/remote/revision names are rejected
  before git runs. Nothing force-pushes or rewrites history.
- **Pull requests** need the GitHub CLI (`gh`) installed and authenticated
  (`gh auth login`). Without it Mitsu reports the install hint rather than
  pretending a PR exists. Pushes work against any configured remote.
- **Coding agent tools** — inside a task workspace that is a git repository
  the agent can call `git_status`, `git_diff`, `git_log`, `git_branch`,
  `git_stage`, `git_commit`, `git_stash`, `git_push`, and `git_pr`; mutations
  use the task's existing workspace grant.
- **Legacy endpoint** — `POST /api/git` still accepts read-only `status`,
  `diff`, `log`, and `branch`/`branches`. Mutating subcommands are rejected
  there and must use the structured approval-gated endpoints above.

## Wake word

There is no wake word by default, and no pretrained named-assistant wake
model is bundled. If you enable **Wake word** in the left sidebar, Mitsu
answers only to "mitsu" using a voiceprint of your own voice:

1. Open the **Wake word** card in the left sidebar and click **Enroll my
   voice** three times, saying "mitsu" each time.
2. Mitsu stores local MFCC templates in `~/.local/share/mitsu/wake_mitsu.json`
   (no audio is saved or sent anywhere) and matches rolling microphone frames
   against them with DTW.
3. Turn on the **Wake word** toggle. Without a mic recorder (`parecord` or
   `arecord`) or three enrolled samples, the toggle reports the real reason
   instead of pretending to listen. **Clear voiceprint** removes the stored
   samples.
4. The toggle is remembered: a server started by login autostart resumes
   listening on its own. Saying the wake word with no Mitsu window open
   launches the app window (against the already-running server) instead
   of speaking into the void.

## Skills

Mitsu reads skills from these folders, in order:

1. `$MITSU_SKILLS_DIRS` (colon-separated), when set
2. `~/.config/mitsu/skills`
3. skill folders contributed by enabled plugins
4. `~/.config/opencode/skills`
5. its own built-ins

That means every skill installed for OpenCode is available to Mitsu with no
copying. The Skills panel in Settings lists all of them (OpenCode, your own,
and built-ins), with search and an on/off switch. All are enabled by default.

Only the skill that matches the message is added to the prompt. Loading all
255 OpenCode skills at once would overflow a small local model, so Mitsu does
not do that. A clear name wins:

```text
use the pdf skill to merge these files
/skill pptx make a five-slide deck about Arch Linux
/skills
```

Common document and writing tasks (PDF, slides, spreadsheets, Word, diagrams,
frontend design, code review, debugging, tests, research) are matched
automatically. Security and reverse-engineering skills are never auto-loaded
from an ordinary sentence; name them explicitly.

`/work` already runs OpenCode in your workspace, so it sees the same skills
there, including any helper files that live beside `SKILL.md`.

## MCP servers

Mitsu is a real Model Context Protocol client. It speaks JSON-RPC 2.0 directly
(no MCP SDK is bundled) over two transports:

- **stdio** — runs a command (for example `python3 -m my_mcp_server`) and
  exchanges newline-delimited JSON-RPC on its stdin/stdout, with stderr captured
  for error messages.
- **Streamable HTTP** — posts JSON-RPC to an `http://` or `https://` URL with
  optional headers, handles JSON or SSE replies, and tracks `Mcp-Session-Id` and
  `MCP-Protocol-Version`.

Manage servers in the **MCP servers** card in the left sidebar: add a name,
transport, command/arguments or URL/headers, enable or disable it, list its
tools, and call a tool with a JSON arguments object. Configuration lives in
`~/.local/share/mitsu/mcp.json` (or under `$MITSU_DATA_DIR`). Environment values
and header values are stored locally and never sent back by the API or UI —
responses show only key names and counts.

Approvals and audit:

- Adding, updating, or removing a server needs a one-shot approval token.
- Every `tools/call` needs a live approval token. Tools marked destructive in
  their MCP annotations are queued at `sensitive`; other tools at `confirm`.
  Calls are recorded in the audit log.
- Listing servers/tools, connecting lazily, and reading resources or prompts
  need no approval.
- Disabling or removing a server closes its warm connection; Mitsu's shutdown
  closes every child process.

In coding tasks the agent has `mcp_servers`, `mcp_tools`, and `mcp_call` tools
and can call a tool directly as `mcp__<server>__<tool>`. In chat try:

```text
mcp servers
mcp tools filesystem
call mcp filesystem read_file {"path": "README.md"}
```

The REST surface is `/api/mcp/servers` (GET/POST),
`/api/mcp/servers/<name>` (DELETE), `/api/mcp/servers/<name>/toggle`,
`/api/mcp/servers/<name>/tools`, `/api/mcp/call`,
`/api/mcp/servers/<name>/resources`, `/api/mcp/resources/read`,
`/api/mcp/servers/<name>/prompts`, and `/api/mcp/prompts/get`. Approval-gated
routes consume and revoke the token even when the request fails.

Limitations: Mitsu does not implement MCP's interactive OAuth flow, sampling,
or server-initiated GET streams. Stdio servers run as your user with the
environment you configure, so add only servers you trust.

## Plugins

A plugin is a folder with a `plugin.json` manifest that declaratively adds
skills and MCP server configs:

```json
{
  "name": "my-plugin",
  "version": "1.0.0",
  "description": "What this adds",
  "skills": "skills",
  "mcp": [
    {"name": "my-tools", "transport": "stdio",
     "command": "python3", "args": ["server.py"]}
  ]
}
```

`skills` is optional (defaults to a `skills/` folder when present), and can be
a relative folder or a list of relative folders. Each skill subfolder must
contain `SKILL.md` (or `skill.md`). `mcp` is optional and each entry uses the
same fields as a user MCP server. Paths must stay inside the plugin folder.

Plugin folders are read from `$MITSU_PLUGIN_DIRS` (separated by your platform's
path separator) when set, otherwise `~/.config/mitsu/plugins`. The **Plugins**
card in the sidebar lists plugins and their contributed skills and MCP servers,
lets you toggle them on or off, and installs or uninstalls plugins with
approval.

Installing accepts a local folder, `.zip`, or `.tar.gz`/`.tgz`, validates the
manifest and every archive member (no path traversal, absolute paths, symlinks,
or special files; limits of 64 MB archive, 30 MB extracted, 8 MB per file, 600
files), then copies it into the first plugin folder. Mitsu remembers which
plugins it installed in `~/.local/share/mitsu/plugin_installs.json`; it will
not overwrite or uninstall a plugin folder that was placed there by hand.
Enable flags live in `~/.local/share/mitsu/plugins.json`.

Enabled plugins contribute their skill folders to the Skills list (source
`plugin`) and their MCP servers to the MCP catalog (source `plugin:<name>`).
Your own MCP server wins a name conflict, and among plugins the first one wins.
Plugins do not execute Python code themselves — they are manifests plus files;
any MCP server they declare still goes through the same approval-gated tool
calls.

REST routes: `GET /api/plugins`, `POST /api/plugins/install` (approval),
`POST /api/plugins/<name>/toggle`, and `DELETE /api/plugins/<name>` (approval).
In chat, `list plugins` shows installed plugins.

## Agent fleet

The **Agent fleet** card in the sidebar runs a multi-agent orchestration on
one goal:

1. A planning agent splits the goal into 2–5 independent subtasks naming one
   built-in specialist per subtask (`general`, `coding`, `planning`,
   `debugging`, `docs`, `research`). If its reply is not usable JSON, or the
   planner call fails, Mitsu uses a deterministic specialist split instead.
2. Specialist workers run in parallel (up to 4 at once by default, configurable
   to 2–4 in the card) in their own child tasks with status, logs, and output.
   `research` workers first gather real web search results and pass source URLs
   into the report and synthesis prompt.
3. A synthesis turn combines the surviving reports into one answer, noting
   disagreements and keeping source URLs. If synthesis fails, the card and chat
   fall back to a structured report of the specialist outputs.

Start it from the card (type a goal, optionally check specific specialists;
leave all unchecked to let the planner split it, choose max workers and whether
to synthesize), with `/fleet <goal>` in chat, or by asking “use the fleet to …”,
“have your agents research …”, or “run parallel agents to …”. When started
from chat, the final report is posted back into the chat as a Mitsu message.

Workers only read, reason, search, and report. They never write files, run
commands, or claim work that was not done. Each worker and the planner use the
same provider/model as the run, with the same locality-safe fallback boundary
as chat: a local Ollama run never falls back to a cloud provider, and a cloud
run never silently switches to Ollama. Active fleet runs are included in
mid-run model switching (`POST /api/model/switch`, `POST /api/tasks/<id>/model`,
WebSocket `model.switch`): in-flight calls finish on their model, waiting
workers and synthesis switch to the new one. Runs can be cancelled from the
card, `/stop`, or the API, and the parent task supports pause/resume/cancel.

REST routes: `GET /api/fleet` (recent run summaries + specialist list),
`POST /api/fleet/start` (`goal`, optional `provider`/`model`, `subtasks`,
`max_workers`, `synthesize`, `origin`), `GET /api/fleet/<run_id>`, and
`POST /api/fleet/<run_id>/cancel`. WebSocket events: `fleet.plan`,
`fleet.worker` (running/completed/failed updates), and `fleet.done`.

Limits: up to 6 subtasks per run, 4 parallel workers, 30 runs kept in memory
per server process (finished runs are pruned first), and worker outputs are
truncated before synthesis. A failed worker is isolated and noted in the final
report; the run fails only if every worker fails.

## Personality

Settings → Personality changes how Mitsu talks. It does not change what Mitsu
can do: the action layer, approvals, and honesty rules are the same in every
style.

- **Friendly** (default), **Professional**, **Playful**, **Sarcastic**,
  **Angry**, **Calm**, **Minimal**.
- **Custom** — write your own instructions, for example: "dry, fast, no praise
  — answer first, explain after."

The choice is saved in your profile and applies from the next message. You can
also pick it on the first-run screen. Angry is a style, not abuse: Mitsu may
grumble and be blunt, but it will not insult you, threaten you, or refuse a
reasonable request.

## Local and cloud

Mitsu has two kinds of brain, and you can switch at any time in Settings →
Model:

- **Local** — Ollama on this machine. No account, no key, works offline. The
  model is whatever you have installed.
- **Cloud** — a hosted provider: OpenAI, OpenRouter, Gemini, Anthropic,
  OpenCode Zen/Go, Pollinations, or any OpenAI-compatible endpoint. Cloud models
  are larger and usually faster; a key is needed except for Pollinations.
- **Auto** — local first. It uses Ollama when it is available and falls back to
  keyless Pollinations when it is not. It does not spend a paid key unless you
  pick that provider.

The selected provider/model is used for local troubleshooting turns too: the
model receives each approved command's real output to choose the next step. A
cloud selection is never silently replaced by local Ollama; if the selected
model cannot answer, Mitsu retries or falls back only to another configured
model, and otherwise continues with its built-in diagnostic plan.

The pill in the header shows what the current turn uses: `local`, `cloud`, or
`auto`. It follows the provider you selected, not whether Ollama happens to be
running. Switching takes one click and applies to the next message; there is no
restart.

Keys are probed with a small request before a provider appears in the picker,
and are stored in the OS keychain. A provider that cannot answer is hidden
instead of failing every turn.

## Requirements

- Python 3.11 or newer
- A microphone and speakers for voice (typing works without them)
- Linux is the main development target. Tagged releases also ship Windows x64,
  Linux arm64, macOS arm64 builds and an Android APK. macOS x64 is supported
  from source only.
- Ollama is optional. Without it, Mitsu falls back to keyless Pollinations.

## Operating systems

Everything in the table is covered by the test suite or by the three-platform
CI build. "Works" means Mitsu does it itself; no manual step beyond installing.

| Capability | Linux x64 | Linux arm64 | Windows x64 | macOS arm64 | macOS x64 |
|---|---|---|---|---|---|
| Server + web UI | yes | yes | yes | yes | yes |
| Native window (WebKit/WebView2) | yes | yes | yes | yes | yes |
| Tray icon | yes | yes | yes | yes | yes |
| Open apps, files, folders, URLs | yes | yes | yes | yes | yes |
| Browser control (type + search) | yes | yes | yes | yes | yes |
| File edit / code draft | yes | yes | yes | yes | yes |
| Auto-memory | yes | yes | yes | yes | yes |
| Notifications | notify-send | notify-send | PowerShell toast | osascript | osascript |
| Login autostart | .desktop | .desktop | HKCU Run | LaunchAgent | LaunchAgent |
| Whisper listening | yes | yes | yes | yes | yes |
| Piper speech | yes | **no** | yes | **needs Rosetta** | yes |
| Packaged build | yes | yes | yes | yes | no |

**Android** ships as a sideload APK from GitHub releases (Play Store later).
It is a standalone on-phone app, not a remote control: chat runs on an
on-device model you download in-app (LiteRT-LM bundles, fully offline), or
switch to cloud providers (Pollinations keyless, OpenRouter, or any
OpenAI-compatible endpoint with your key, stored encrypted on the phone).
Speech in/out uses the system recognizer and voices; "Hey Mitsu" wake-word
listening runs on-device (Vosk, larger English model) as a foreground
microphone service that keeps listening in the background — in island,
Gemini-sheet, or full-app style — captures the command itself, executes
it, and speaks the result. Phone actions — calls, messages, email and
browser intents, opening apps/games, torch, alarms, volume/brightness,
locking the screen, calculator, reading notifications and the screen,
tapping/typing in other apps — are handled locally before the model
sees the text, the same split as the desktop agent, with fuzzy contact
matching for misheard names. The app greets you out loud on launch
("Good morning/afternoon/evening, <your name>! What are we working
on?"), first launch runs a setup for name, personality, wake style and
permissions, and Settings → Mitsu voice picks the speaking voice
(including the male Dante preset), pitch and rate. Minimum Android 8;
accessibility, overlay and notification access are opt-in in Android
Settings. Connecting the phone to a desktop Mitsu (device link) comes
later.

Every tagged release launches the packaged app with `--help`, runs `doctor`,
and starts its server to check `/api/health` and the UI on Linux x64, Windows
x64, and macOS arm64. That proves the server and web UI start on those
systems. The native window, tray, desktop integrations, microphone, camera,
and browser takeover are implemented per platform and covered by unit tests,
but the headless CI smoke does not open a window or use a device. Check those
once on the target machine. The Android APK is smoke-launched in CI.

The two gaps are Piper's own release matrix, not Mitsu: upstream ships
`piper_linux_x86_64` and `piper_macos_x64` only. On Linux arm64 (Raspberry Pi,
Asahi) speech is unavailable until Piper publishes an arm64 build; listening
still works. On Apple Silicon, install Rosetta 2 (`softwareupdate --install-rosetta`)
and the x64 Piper binary runs under it.

Android is a separate codebase under `android/` (Kotlin, LiteRT-LM for the
on-device brain, Vosk for the wake word); it shares no server with the
desktop build and works without one.

## Install

```bash
git clone https://github.com/virat013S/mitsu
cd mitsu
./install
mitsu
```

The installer works from any shell. It creates a user-level virtual environment,
installs the Python package, and downloads the voice models into the Mitsu data
directory. It may ask for sudo once to install system packages such as ffmpeg;
it does not run sudo silently and does not store your password.

Windows:

```bat
git clone https://github.com/virat013S/mitsu
cd mitsu
install.bat
mitsu
```

macOS:

```bash
git clone https://github.com/virat013S/mitsu
cd mitsu
./install
brew install sox ffmpeg
mitsu
```

The first launch opens a short setup screen. The voice models download once.
After that, listening and speaking work offline. The installer also adds Mitsu
to the application menu with its own icon. After an upgrade, run
`mitsu autostart` once if the launcher still shows a cached placeholder.

## Packaged builds

Tagged releases include portable builds made by GitHub Actions:

- Linux x64/arm64: the `.AppImage` runs anywhere (`./mitsu-linux-*.AppImage`);
  the `.deb` installs on Debian/Ubuntu (`sudo apt install ./mitsu_*.deb`,
  adds a menu entry and `/usr/bin/mitsu`). The `.tar.gz` remains for manual
  installs.
- Windows x64: `mitsu-windows-x64-setup.exe` is the installer (per-user,
  shortcuts, uninstaller). The plain `.zip` also works without installing.
  If SmartScreen warns, choose **More info -> Run anyway**. The installer
  installs the Microsoft Edge WebView2 runtime automatically when it is
  missing, and ffmpeg/ffprobe ship inside the app bundle.
- Android: `app-release.apk` (debug-signed sideload build) — enable
  "install unknown apps" for your browser/file manager, then open the APK.
  Play Store later. **APK builds are currently paused** (the CI job is
  gated behind the `BUILD_ANDROID` repo variable); desktop formats are
  unaffected.
- macOS arm64: unzip `Mitsu.app`, then open it. The first launch needs
  right-click -> Open (or System Settings -> Privacy & Security -> Open
  Anyway) because the build is unsigned and not notarized. Grant
  Microphone, Camera, Screen Recording, and Accessibility when macOS asks;
  without them voice, the video call, screenshots, or window control stay off.
  The zip is Apple Silicon only — Intel Macs use the source install.

The packaged builds carry Python, the runtime dependencies, and bundled
ffmpeg/ffprobe, so they do not need a separate Python install or manual
system tools for audio/video. They use the same `~/.local/share/mitsu` data
directory and the same first-run setup as a source install. Voice models are
still downloaded on first use, not baked into the archive. Sizes are larger
than before because ffmpeg/ffprobe (and, on Windows, the WebView2
bootstrapper) ship inside the bundle.

To build one locally:

```bash
python3 -m pip install -e ".[voice,native,tray]"
python3 -m pip install "pyinstaller>=6.10,<7"
python3 packaging/build.py
```

The output lands in `dist/`. The script starts the packaged server and checks
`/api/health` and the UI before it writes the archive. The workflow is in
`.github/workflows/build.yml`.

## Local models

Mitsu uses Ollama at `http://127.0.0.1:11434` by default. If Ollama is installed
but stopped, Mitsu starts `ollama serve` as your user; it never asks for sudo or
an API key for local models.

Mitsu does not assume a model name. Open Settings, then Model, and pick any
model that is already installed. Auto mode uses the first installed chat model
when you have not picked one. The model list only shows what is on disk.

If you have no models yet, pull one you want:

```bash
ollama pull <model>
```

The selected model is loaded when the server starts and kept warm for 30
minutes. Pulling a model from the app's model library is optional.

The provider and model chosen in Settings are used for chat. A cloud model
you pinned is never silently swapped for local Ollama: if it is rate-limited
(`429`), out of balance (`402`), returns `503`, or times out, Mitsu reports
which provider failed and why. When another configured cloud provider is
available it may answer instead, and the reply is labelled with the provider
and model that actually answered. If nothing can answer, the error is shown
plainly rather than filled with a local reply. The same boundary holds in
reverse: when you pick local Ollama, an unreachable server or missing model is
reported as that local error (with a `ollama list` hint) and your message is
never sent to a cloud provider as a fallback. Cloud use is always your choice.
While a response is pending the status pill shows `WORKING`; there is no
synthetic 2.5-second "waiting for the model" notice.

Useful environment variables:

```bash
OLLAMA_HOST=http://127.0.0.1:11434
MITSU_OLLAMA_MODEL=<installed-model>  # optional auto override
MITSU_OLLAMA_NUM_CTX=8192          # context window
MITSU_OLLAMA_NUM_PREDICT=512       # reply token cap
MITSU_OLLAMA_KEEP_ALIVE=30m
MITSU_OLLAMA_THINK=1               # allow thinking on models that support it
MITSU_OLLAMA_WARM=0                # skip startup warm-up
```

## Hosted providers

Open Settings → Model, choose a provider, and paste a key. Mitsu probes it with
a small request before adding it to the picker; a provider that cannot answer
stays hidden instead of failing every turn. Keys live in the OS keychain.

Picking a provider explicitly pins it. Switching back to auto is always one
click. If a pinned cloud provider is rate-limited or out of balance, Mitsu says
which provider failed, why, and how long to wait before retrying. It may let
another configured cloud provider answer instead, and the reply is labelled
with the provider that actually answered. That alternate gets a short deadline
(9 seconds for the first substitute, 12 seconds overall), so one slow second
choice cannot stall the turn. Mitsu never silently swaps a cloud choice for the
local Ollama model. The local path is covered under
[Local models](#local-models).

## Connecting Google (Gmail + Calendar)

```bash
mitsu connect google
```

This opens a browser sign-in (Google's installed-app OAuth flow on
loopback). Before the first run, create your own OAuth client —
Google requires it, Mitsu ships none:

1. Go to Google Cloud Console -> APIs & Services -> Credentials.
2. Create an **OAuth client ID** of type **Desktop app**.
3. Enable the **Gmail API** and **Google Calendar API** for the project.
4. Download the client JSON and save it as
   `~/.config/mitsu/google_client.json`:
   `{"installed":{"client_id":"...","client_secret":"..."}}`
   (or set `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`).
5. Run `mitsu connect google`, sign in in the browser window that
   opens, and approve. Tokens are stored at
   `~/.local/share/mitsu/google_token.json` (0600) and refreshed
   automatically. `mitsu connect status` / `disconnect` manage it.

Until connected (or on any failure), briefings fall back to the
signed-in Mitsu browser for Gmail and a local `calendar.ics`
(`mitsu calendar import <file.ics|url>`) for calendar events.

## Commands

```bash
mitsu                 # open the app
mitsu serve           # browser UI only
mitsu doctor          # paths, voice, mic, providers
mitsu say "hello"     # speak through the server voice
mitsu listen          # one mic turn in the terminal
mitsu chat            # one terminal chat turn
mitsu autostart       # install a login entry (--remove undoes it)
mitsu su status       # superuser state
mitsu skills list     # list skills; also: install <folder|git-url>, stats
mitsu operative add <name> <goal...> [--every SECONDS]
mitsu operative list|enable|disable|remove|run <name>
mitsu sandbox "print(41+1)"   # run code in the Docker sandbox
mitsu connect google  # Google OAuth sign-in (Gmail + Calendar)
mitsu connect status|disconnect
mitsu calendar import <file.ics|url>
mitsu eval            # offline routing evals
mitsu bench           # evals with latency/token/cost estimates
mitsu optimize [--dry-run]  # trace-driven tuning from recorded runs
mitsu init --preset <name>  # chat-simple|code-assistant|morning-digest|deep-research
mitsu voiceprint verify     # check the enrolled speaker on a 3s mic sample
mitsu usb-link        # forward a connected phone to this server (adb)
```

Inside the app, `/` opens the command list. `Enter` sends, `Shift+Enter` adds a
new line, `Alt+T` opens the Terminal dock, `Alt+B` opens the Browser
dock, and `Esc` stops speech or closes a panel.

## Files and privacy

- Profile, memory, logs, and downloaded voices live in `~/.local/share/mitsu`.
  Set `MITSU_DATA_DIR` to move them.
- API keys go to the OS keychain. The fallback file is readable only by your
  user.
- Screen captures happen only for an explicit visual question and are not saved.
- Terminal sessions are in memory only and their shells are ended when Mitsu
  exits; no transcript is written.
- Superuser commands require an unlocked session and are written to `su.log`.
  There is no silent sudo path.
- The server binds to `127.0.0.1` by default.

## Development

```bash
python3 -m pytest -q
python3 -m mitsu --no-tray serve
```

The UI is plain HTML/CSS/JS in `ui/`. The backend is FastAPI in
`mitsu/server/api.py`. Providers are behind `mitsu/providers/base.py`; the local
Ollama path is in `mitsu/providers/builtin.py` and
`mitsu/providers/registry.py`.

Known errors and their fixes are in [docs/ERRORS.md](docs/ERRORS.md).

## Disclaimers and honest limits

Read this before relying on Mitsu for anything important:

- **Verification is partial.** The automated suite covers routing,
  tools, browser control, voice plumbing, and packaging logic with
  stubs — it does not prove the GUI, microphone, camera, or a real
  provider answer on your machine. CI smoke-launches the packaged
  server/doctor/health check on Linux x64/ARM64 and Windows x64
  headlessly. **Windows and macOS GUI runtime are not yet tested on
  real hardware** by the maintainers; the Windows installer and
  native window are implemented but should be sanity-checked on a
  real Windows machine (window, mic, WebView2, tray). macOS builds
  are currently paused (no macOS artifacts in recent releases).
- **Connectors need your credentials.** Google (`mitsu connect
  google`), Discord (`DISCORD_BOT_TOKEN`), and Telegram
  (`TELEGRAM_BOT_TOKEN`) are implemented and unit-tested with fakes,
  but they only work live after you supply your own client/bot
  credentials and sign in. Without them Mitsu falls back to the
  signed-in browser / local calendar.ics and says so.
- **Context meter is an estimate.** Token counts use a ~4
  chars/token estimate, and window sizes come from the provider
  (OpenRouter/Ollama) or a labeled fallback table. A low
  percentage (e.g. "1.1k / 256k") is normal: Mitsu sends only its
  short history window each turn, not the model's full context.
- **Agents act, but cautiously.** Shell commands, file writes,
  GUI input, and email drafts are approval-gated; email is never
  sent for you. Code execution of untrusted snippets runs only
  inside the Docker sandbox (network-less, capped) and refuses to
  run on the host if Docker is unavailable. Operatives are
  read-only by design. Loop guards stop repeated/ping-ponging
  steps but cannot make a weak model right — review diagnostics
  output before trusting a fix.
- **Memory is local and fallible.** Remembered facts come from
  automatic extraction and can be wrong (delete mistakes in
  Settings -> Memory). Document search is TF-IDF + fuzzy/hash
  scoring, not embeddings. Traces and profiles stay in
  `~/.local/share/mitsu`; nothing is uploaded by Mitsu itself.
- **Voice limits.** Wake-word and speaker checks use your enrolled
  voiceprint and on-device models; accuracy varies with mic,
  noise, and distance. Server-mic speaker verification is reported
  per transcription; browser-mic text carries no audio to verify.
- **Third-party services** (Ollama models, cloud providers,
  Discord/Telegram/Google APIs, ffmpeg builds) have their own
  terms, rate limits, and outages. Mitsu never silently swaps a
  pinned provider for a local model or vice versa; failures are
  reported with the provider/model that actually answered.
- **Android is a separate, paused track.** The APK exists in
  recent releases before the pause; phone mic/cloud issues are
  known and Android work is deferred. Desktop features above do
  not imply the phone app behaves the same way today.

## License

MIT. See [LICENSE](LICENSE).
