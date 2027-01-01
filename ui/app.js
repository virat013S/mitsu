// MITSU HUD — reactor core, voice pipeline, panels. Original code.
const $ = id => document.getElementById(id);
const log = $('log'), act = $('act'), meta = $('meta');
let profile = {}, providers = [], ws = null, wsAlive = false, rec = null;
let streamEl = null, streamBody = null;
let resumePending = false, lastMitsu = '';
let attachments = [], vcStream = null, vcTimer = null, vcBusy = false, vcSpoke = 0;
let state = 'idle'; // idle | listening | speaking | working | error
let lastInteract = Date.now();
let AC = null, analyser = null, audioEl = null, synthOK = false;
// personal browser dock state (shared live viewport with Mitsu)
let browserOpen = false, browserBusy = false, browserView = null, browserPollTimer = null;
let browserClickTimer = null, browserScrollAcc = 0, browserScrollTimer = null;
// personal terminal dock state
let termSessions = [], termActive = '', termSeen = new Set(), termOpen = false;
let termBaselineDone = false, termCreating = false, termOutput = '', termWsPainted = 0;
let termWS = null, termWSId = '', termWSRetry = null, termHistory = [], termHistIdx = 0;
// agent fleet state
let fleetRun = null, fleetPicked = -1, fleetAgents = [], fleetWatchTimer = null;
const FLEET_ACTIVE = ['queued', 'planning', 'running', 'synthesizing'];
// v1.0.58 UI state: terminal view, activity feed, memory, context meter
let termView = 'personal', actEntries = [];
let memData = { short: [], project: {}, long_term: [] };
let ctxData = null, toastTimer = null, settingsTab = 'general', forgetArm = 0;

/* ---------- reactor ---------- */
const cv = $('reactor'), ctx = cv.getContext('2d');
const CX = 260, CY = 260;
let t = 0, wave = new Array(64).fill(0);
function paper() { return document.body.classList.contains('paper'); }
function color() {
  // monochrome HUD: brightness carries state, not hue — in both themes
  if (paper()) return state === 'idle' ? '#a1a1aa' : '#0a0a0b';
  return state === 'idle' ? '#52525b' : '#f4f4f5';
}
function ring(r, dash, speed, w, alpha) {
  ctx.save(); ctx.translate(CX, CY); ctx.rotate(t * speed);
  ctx.strokeStyle = color(); ctx.globalAlpha = alpha; ctx.lineWidth = w;
  ctx.setLineDash(dash); ctx.beginPath(); ctx.arc(0, 0, r, 0, Math.PI * 2); ctx.stroke(); ctx.restore();
}
function draw() {
  t += 0.008 + (state === 'speaking' ? 0.02 : state === 'working' ? 0.012 : 0);
  ctx.clearRect(0, 0, 520, 520);
  const c = color();
  // waveform ring
  ctx.save(); ctx.translate(CX, CY); ctx.strokeStyle = c; ctx.globalAlpha = .9; ctx.lineWidth = 3;
  ctx.beginPath();
  for (let i = 0; i <= 64; i++) {
    const a = (i / 64) * Math.PI * 2, v = wave[i % 64];
    const r = 150 + (state === 'speaking' || state === 'listening' ? v * 46 : Math.sin(t * 3 + i * .4) * 7);
    const x = Math.cos(a) * r, y = Math.sin(a) * r;
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  }
  ctx.closePath(); ctx.stroke(); ctx.restore();
  ring(120, [8, 10], .25, 2, .7); ring(100, [2, 6], -.4, 1.5, .6); ring(190, [30, 14], .12, 2, .5);
  ring(215, [4, 18], -.08, 1, .35);
  // core
  const pulse = 34 + Math.sin(t * (state === 'speaking' ? 9 : 3)) * (state === 'speaking' ? 9 : 4);
  const g = ctx.createRadialGradient(CX, CY, 2, CX, CY, pulse + 22);
  g.addColorStop(0, paper() ? '#0a0a0b' : '#ffffff'); g.addColorStop(.35, c); g.addColorStop(1, 'transparent');
  ctx.globalAlpha = state === 'idle' ? .75 : 1; ctx.fillStyle = g;
  ctx.beginPath(); ctx.arc(CX, CY, pulse + 22, 0, Math.PI * 2); ctx.fill(); ctx.globalAlpha = 1;
  requestAnimationFrame(draw);
}
function setState(s, label) {
  state = s;
  $('state').textContent = (s === 'error' ? '⚠ ' : '') + (label || s.toUpperCase());
  $('state').style.color = color();
}
requestAnimationFrame(draw);
setInterval(() => { $('clock').textContent = new Date().toLocaleTimeString(); }, 1000);

/* ---------- audio: browser voice first, server voice fallback ---------- */
function ensureAC() {
  if (AC) {
    try { if (AC.state === 'suspended') AC.resume(); } catch (e) {}
    return AC;
  }
  try {
    const Ctor = window.AudioContext || window.webkitAudioContext;
    if (!Ctor) return null;
    AC = new Ctor();
    analyser = AC.createAnalyser(); analyser.fftSize = 128;
    if (AC.state === 'suspended') AC.resume();
    return AC;
  } catch (e) { AC = null; return null; }
}
function feedWave() {
  if (!analyser) return; // <audio> fallback path: no analyser node
  const d = new Uint8Array(analyser.frequencyBinCount);
  const tick = () => {
    if (state !== 'speaking' && state !== 'listening') return;
    analyser.getByteFrequencyData(d);
    for (let i = 0; i < 64; i++) wave[i] = d[Math.floor(i * d.length / 64)] / 255;
    setTimeout(tick, 60);
  };
  tick();
}
let speakToken = 0;
function wordsOf(s) {
  return s.toLowerCase().replace(/[^a-z0-9\s]/g, ' ').split(/\s+/).filter(w => w.length > 2);
}
function echoOf(heard) {
  if (!lastSpoken.text || Date.now() - lastSpoken.at > 6000) return false;
  const A = new Set(wordsOf(heard)), B = new Set(wordsOf(lastSpoken.text));
  if (!A.size || !B.size) return false;
  let n = 0; for (const w of A) if (B.has(w)) n++;
  return n / Math.min(A.size, B.size) > 0.7;
}
function abortListen() {
  if (listenAbort) { try { listenAbort.abort(); } catch (e) {} listenAbort = null; }
  fetch('/api/stt/cancel', { method: 'POST' }).catch(() => {});
  if (listening) { listening = false; if (state === 'listening') setState('idle'); }
}
function stopVoice() {
  fetch('/api/stt/resume', { method: 'POST' }).catch(() => {});
  speakToken++;
  try { speechSynthesis && speechSynthesis.cancel(); } catch (e) {}
  try { audioEl && audioEl.pause(); } catch (e) {}
  audioEl = null;
  if (state === 'speaking') setState('idle');
}
function speak(text, force) {
  if ((!$('speak').checked && !force) || !text) return;
  stopVoice(); ensureAC(); setState('speaking');
  lastSpoken = { text, at: Date.now() };
  abortListen();  // never record our own voice
  const my = ++speakToken;
  const done = () => {
    if (my !== speakToken) return;
    lastSpoken.at = Date.now();  // echo window starts when speech ends
    fetch('/api/stt/resume', { method: 'POST' }).catch(() => {});
    setState('idle');
    // always-on ears: re-arm after the room echo decays
    if (always) setTimeout(() => {
      if (always && state === 'idle' && !listening) serverListen(true);
    }, 900);
  };
  // 1) browser voice (Chrome/Firefox) unless forced to server voice
  if (!$('servervoice').checked && 'speechSynthesis' in window && synthOK !== false) {
    try {
      const u = new SpeechSynthesisUtterance(text.slice(0, 600));
      u.rate = (profile.speech_rate || 175) / 175; u.lang = profile.language || 'en';
      const vs = speechSynthesis.getVoices();
      const v = vs.find(v => v.name === profile.voice);
      if (v) u.voice = v;
      u.onend = done;
      // broken backend (e.g. speechSynthesis exists but never speaks):
      // instant error must fall back to the server voice, not go silent
      u.onerror = () => {
        if (my === speakToken && !audioEl &&
            !(speechSynthesis && speechSynthesis.speaking)) serverSpeak(text, done);
        else done();
      };
      speechSynthesis.cancel(); speechSynthesis.speak(u);
      // liveliness for the ring while synth speaks (no analyser available)
      const idle = setInterval(() => {
        if (state !== 'speaking') return clearInterval(idle);
        for (let i = 0; i < 64; i++) wave[i] = .3 + Math.random() * .5;
      }, 90);
      // safety: if nothing speaks in 3s (no backend, e.g. WebKit native), fall through
      // token-guarded so a late timer can never double-speak over real audio
      setTimeout(() => {
        if (my === speakToken && state === 'speaking' && speechSynthesis && !speechSynthesis.speaking && !audioEl)
          serverSpeak(text, done);
      }, 3000);
      return;
    } catch (e) { /* fall through to server */ }
  }
  serverSpeak(text, done);
}
async function serverSpeak(text, done) {
  lastSpoken = { text, at: Date.now() };
  abortListen();
  try {
    const r = await fetch('/api/tts?text=' + encodeURIComponent(text.slice(0, 800)) +
      '&rate=' + (profile.speech_rate || 175) + '&voice=' + (profile.server_voice || 'lessac'));
    if (!r.ok) throw new Error(await r.text());
    const buf = await r.arrayBuffer();
    const ac = ensureAC();
    if (ac && ac.decodeAudioData) {
      const decoded = await ac.decodeAudioData(buf);
      const src = ac.createBufferSource(); src.buffer = decoded;
      src.connect(analyser); analyser.connect(ac.destination);
      src.onended = done; src.start(); feedWave();
      audioEl = { pause: () => { try { src.stop(); } catch (e) {} } };
      return;
    }
    // ancient engines (old WebKit): plain <audio> always plays
    const url = URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
    const el = new Audio();
    el.onended = () => { URL.revokeObjectURL(url); done(); };
    el.onerror = () => { URL.revokeObjectURL(url); done(); };
    audioEl = el;
    el.src = url;
    try { await el.play(); feedWave(); }
    catch (e) { URL.revokeObjectURL(url); done(); }
  } catch (e) {
    addMsg('MITSU', 'Voice backend unreachable: ' + e.message + ' — reply shown as text.');
    done();
  }
}

/* ---------- chat ---------- */
function fmtStamp(ts) {
  const d = new Date(Number(ts) || Date.now());
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}
function paintWho(d, who, sub) {
  const w = d.querySelector('.who'); if (!w) return;
  w.textContent = '';
  const main = document.createElement('span');
  main.textContent = who + (sub ? ' ' + sub : '');
  const tm = document.createElement('span');
  tm.className = 'mtime'; tm.textContent = fmtStamp(d.dataset.ts);
  w.append(main, tm);
}
function msgText(d) {
  const b = d.querySelector('.msgbody');
  return b ? b.textContent : '';
}

function paintRichText(el, text) {
  // Safe subset: fenced code -> boxed <pre>, `code` -> <code>, URLs ->
  // blue clickable links, **bold**. Everything else stays plain text
  // nodes (no innerHTML with model output).
  el.textContent = '';
  const parts = String(text || '').split(/```/);
  parts.forEach((part, pi) => {
    if (pi % 2 === 1) {
      const pre = document.createElement('pre'); pre.className = 'codebox';
      pre.textContent = part.replace(/^[^\n]*\n/, '');
      el.appendChild(pre);
      return;
    }
    const tokens = part.split(/(https?:\/\/[^\s)]+|www\.[^\s)]+|`[^`]+`|\*\*[^*]+\*\*)/g);
    tokens.forEach(tok => {
      if (!tok) return;
      if (/^https?:\/\//.test(tok) || /^www\./.test(tok)) {
        const a = document.createElement('a');
        a.href = tok.startsWith('http') ? tok : 'https://' + tok;
        a.textContent = tok; a.target = '_blank'; a.rel = 'noopener noreferrer';
        a.className = 'msglink';
        el.appendChild(a);
      } else if (tok.startsWith('`') && tok.endsWith('`')) {
        const c = document.createElement('code'); c.className = 'codeinline';
        c.textContent = tok.slice(1, -1); el.appendChild(c);
      } else if (tok.startsWith('**') && tok.endsWith('**')) {
        const strong = document.createElement('strong');
        strong.textContent = tok.slice(2, -2); el.appendChild(strong);
      } else {
        el.appendChild(document.createTextNode(tok));
      }
    });
  });
}

function addMsg(who, text, sub = '') {
  const d = document.createElement('div');
  const mine = who === 'You';
  d.className = 'msg' + (mine ? ' me' : '');
  d.dataset.role = mine ? 'user' : 'mitsu';
  d.dataset.ts = String(Date.now());
  const w = document.createElement('div'); w.className = 'who';
  const b = document.createElement('div'); b.className = 'msgbody';
  paintRichText(b, text);
  d.append(w, b);
  paintWho(d, who, sub);
  d.appendChild(buildMsgActions(d));
  log.appendChild(d); log.scrollTop = log.scrollHeight;
  return d;
}
function prevUserMessage(d) {
  let n = d.previousElementSibling;
  while (n) {
    if (n.classList && n.classList.contains('msg') && n.dataset.role === 'user') return n;
    n = n.previousElementSibling;
  }
  return null;
}
function buildMsgActions(d) {
  const bar = document.createElement('div'); bar.className = 'msgactions';
  const mine = d.dataset.role === 'user';
  const acts = [['copy', 'Copy']];
  if (!mine) acts.push(['speak', 'Speak'], ['regen', 'Regenerate']);
  else acts.push(['edit', 'Edit']);
  acts.push(['remember', 'Remember'], ['delete', 'Delete']);
  acts.forEach(([act, label]) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'mact' + (act === 'delete' ? ' danger' : '');
    b.dataset.act = act; b.textContent = label; b.title = label + ' message';
    b.setAttribute('aria-label', label + ' message');
    b.onclick = e => { e.stopPropagation(); msgAction(d, act, b); };
    bar.appendChild(b);
  });
  return bar;
}
async function msgAction(d, act, btn) {
  const text = msgText(d);
  if (act === 'copy') {
    let ok = false;
    try { await navigator.clipboard.writeText(text); ok = true; } catch (e) {}
    if (!ok) {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.cssText = 'position:fixed;left:-9999px;top:0';
      document.body.appendChild(ta); ta.select();
      try { ok = document.execCommand('copy'); } catch (e) {}
      ta.remove();
    }
    if (ok) {
      const old = btn.textContent; btn.textContent = 'Copied'; btn.classList.add('on');
      setTimeout(() => { btn.textContent = old; btn.classList.remove('on'); }, 1100);
    } else showToast('Copy failed — select the text manually.', 'err');
    return;
  }
  if (act === 'speak') { ensureAC(); speak(text, true); return; }
  if (act === 'regen') {
    const u = prevUserMessage(d);
    const prompt = u ? msgText(u) : '';
    if (!prompt) { showToast('No earlier prompt to regenerate from.', 'err'); return; }
    if (!ws || ws.readyState !== 1) { showToast('Not connected — try again in a moment.', 'err'); return; }
    d.remove();
    sendChat(prompt, { noEcho: true });
    return;
  }
  if (act === 'edit') { editMessage(d); return; }
  if (act === 'remember') {
    try {
      const r = await (await fetch('/api/memory/remember', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fact: text })
      })).json();
      if (r.ok) {
        btn.textContent = 'Remembered'; btn.classList.add('on');
        showToast('Remembered: ' + r.fact.slice(0, 90), 'ok');
        await loadMem();
      } else if (r.duplicate) {
        btn.textContent = 'Remembered'; btn.classList.add('on');
        showToast('Already in memory.');
      } else showToast(r.error || 'Could not remember that.', 'err');
    } catch (e) { showToast('Could not remember that: ' + (e.message || e), 'err'); }
    return;
  }
  if (act === 'delete') {
    if (streamEl === d) { streamEl = null; streamBody = null; }
    d.remove();
    showToast('Removed from view.');
  }
}
function editMessage(d) {
  if (d.querySelector('.msgedit')) return;
  const body = d.querySelector('.msgbody');
  const bar = d.querySelector('.msgactions');
  const old = body.textContent;
  const ta = document.createElement('textarea');
  ta.className = 'msgedit'; ta.value = old; ta.rows = 3;
  ta.setAttribute('aria-label', 'Edit message');
  const row = document.createElement('div'); row.className = 'msgeditrow';
  const cancel = document.createElement('button'); cancel.type = 'button'; cancel.textContent = 'Cancel';
  const save = document.createElement('button'); save.type = 'button'; save.className = 'save'; save.textContent = 'Save & resend';
  row.append(cancel, save);
  body.style.display = 'none';
  if (bar) bar.classList.add('hidden');
  body.after(ta); ta.after(row);
  ta.focus();
  const close = () => { ta.remove(); row.remove(); body.style.display = ''; if (bar) bar.classList.remove('hidden'); };
  cancel.onclick = close;
  save.onclick = () => {
    const v = ta.value.trim();
    if (!v) { showToast('Message is empty.', 'err'); return; }
    body.textContent = v;
    close();
    d.classList.add('flash');
    setTimeout(() => d.classList.remove('flash'), 1000);
    if (!ws || ws.readyState !== 1) { showToast('Not connected — edited locally only.', 'err'); return; }
    sendChat(v, { noEcho: true });
  };
  ta.addEventListener('keydown', e => {
    if (e.key === 'Escape') { e.stopPropagation(); close(); }
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save.click(); }
  });
}
/* ---------- clarifying questions: pause a live loop and resume with the answer ---------- */
const seenQuestions = new Set();
function addQuestionCard(q) {
  if (!q || !q.id || seenQuestions.has(q.id)) return null;
  seenQuestions.add(q.id);
  const card = document.createElement('div');
  card.className = 'qcard';
  card.dataset.qid = q.id;
  const head = document.createElement('div');
  head.className = 'qhead';
  const who = document.createElement('span');
  who.className = 'qwho';
  who.textContent = 'Mitsu needs a detail';
  const kind = document.createElement('span');
  kind.className = 'qkind';
  kind.textContent = (q.agent ? q.agent + ' · ' : '') + 'paused';
  head.append(who, kind);
  card.appendChild(head);
  if (q.context) {
    const c = document.createElement('div');
    c.className = 'qcontext';
    c.textContent = q.context;
    card.appendChild(c);
  }
  const text = document.createElement('div');
  text.className = 'qtext';
  text.textContent = q.question || '';
  card.appendChild(text);
  const opts = Array.isArray(q.options) ? q.options.filter(Boolean) : [];
  if (opts.length) {
    const box = document.createElement('div');
    box.className = 'qopts';
    opts.forEach(o => {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'qopt'; b.textContent = o;
      b.onclick = () => answerQuestion(card, q.id, o);
      box.appendChild(b);
    });
    card.appendChild(box);
  }
  const row = document.createElement('div');
  row.className = 'qrow';
  const inp = document.createElement('input');
  inp.className = 'qinput'; inp.type = 'text';
  inp.placeholder = opts.length ? 'Or type your own answer…' : 'Type your answer…';
  inp.setAttribute('aria-label', "Answer Mitsu's question");
  const send = document.createElement('button');
  send.type = 'button'; send.className = 'qsend'; send.textContent = 'Send';
  send.onclick = () => answerQuestion(card, q.id, inp.value);
  inp.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      answerQuestion(card, q.id, inp.value);
    }
  });
  row.append(inp, send);
  card.appendChild(row);
  const status = document.createElement('div');
  status.className = 'qstatus';
  status.textContent = 'Your answer resumes the agent right where it paused — no approval is spent.';
  card.appendChild(status);
  log.appendChild(card);
  log.scrollTop = log.scrollHeight;
  if (!opts.length) setTimeout(() => { try { inp.focus(); } catch (e) {} }, 30);
  return card;
}
function lockQuestion(card, statusText) {
  card.dataset.answered = '1';
  card.classList.add('answered');
  card.querySelectorAll('button,input').forEach(el => { el.disabled = true; });
  const qk = card.querySelector('.qkind');
  if (qk) qk.textContent = 'answered';
  const st = card.querySelector('.qstatus');
  if (st && statusText) st.textContent = statusText;
}
function answerQuestion(card, qid, raw) {
  if (!card || card.dataset.answered) return;
  const text = String(raw || '').trim();
  if (!text) {
    const inp = card.querySelector('.qinput');
    if (inp) inp.focus();
    return;
  }
  card.dataset.answered = '1';
  card.querySelectorAll('button,input').forEach(el => { el.disabled = true; });
  const st = card.querySelector('.qstatus');
  if (st) st.textContent = 'Answer sent — waiting for the agent to continue…';
  addMsg('You', text);
  if (ws && ws.readyState === 1) {
    try {
      ws.send(JSON.stringify({ type: 'question.answer', id: qid, text,
                               speak: $('speak').checked }));
      return;
    } catch (e) {}
  }
  fetch('/api/questions/' + encodeURIComponent(qid) + '/answer', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, speak: $('speak').checked })
  }).then(r => r.json()).then(r => {
    lockQuestion(card, 'Answered. The agent is continuing.');
    if (r.text) addMsg('MITSU', r.text, r.kind === 'desk' ? 'mitsu/agent' : '');
    if (r.approval) askAgentApproval(r.approval);
    if (r.question) addQuestionCard(r.question);
  }).catch(e => {
    card.dataset.answered = '';
    card.classList.remove('answered');
    card.querySelectorAll('button,input').forEach(el => { el.disabled = false; });
    if (st) st.textContent = 'Could not send the answer: ' + (e.message || e) + ' — try again.';
  });
}
async function refreshQuestions() {
  try {
    const list = await (await fetch('/api/questions')).json();
    (Array.isArray(list) ? list : []).forEach(q => addQuestionCard(q));
  } catch (e) {}
}
let bootResolve = null;
let bootDone = false;
function finishBoot() {
  // Both Start and Set up dismiss the splash. The setup dialog used to open
  // behind #boot (z-index 80 vs 100), so the button looked dead.
  if (bootDone) return;
  bootDone = true;
  $('boot').classList.add('hidden');
  document.body.classList.remove('booting');
  const done = bootResolve;
  bootResolve = null;
  if (done) done();
}
async function boot() {
  const bl = $('bootlog'), lines = ['starting up', 'core ready', 'memory ready', 'providers ready'];
  for (const l of lines) { bl.textContent += l + '\n'; await new Promise(r => setTimeout(r, 180)); }
  $('bootbtn').classList.remove('hidden');
  $('setupbtn').classList.remove('hidden');
  $('bootbtn').onclick = () => { ensureAC(); finishBoot(); };
  await new Promise(res => {
    bootResolve = res;
    if (bootDone) res();  // Set up was clicked between paint and this line
  });
  finishBoot();
  const h = await (await fetch('/api/health')).json();
  $('mode').textContent = h.mode;
  profile = await (await fetch('/api/profile')).json();
  initSettingsControls();
  applyProfileUI();
  providers = await (await fetch('/api/providers?probe=1')).json();
  paintNet();
  await loadPersonalities();
  let defProv = profile.default_provider, defModel = profile.default_model;
  const autoMode = (profile.provider_mode || 'auto') === 'auto';
  if (!autoMode && (defProv === 'auto' || defModel === 'auto')) {
    try {
      const d = await (await fetch('/api/defaults')).json();
      if (defProv === 'auto') defProv = d.provider;
      if (defModel === 'auto') defModel = d.model;
    } catch (e) {}
  }
  fillProviderDD();
  $('provider').value = autoMode ? 'auto'
    : (providers.some(x => x.usable && x.name === defProv)
       ? defProv : (providers.find(x => x.usable) || {}).name || defProv);
  ddPaint('provider');
  await refreshModels();
  if (!autoMode && defModel) {
    $('model').value = defModel; ddPaint('model');
    $('pmodel').textContent = $('provider').value + ' / ' + $('model').value;
  }  // was silently left on the first list entry
  const vs = await (await fetch('/api/voice/status')).json();
  synthOK = 'speechSynthesis' in window;
  ddFill('svoice', vs.server.voices.map(v => ({ v: v.id, label: `${v.label}${v.ready ? '' : ' (missing)'}` })));
  $('svoice').value = profile.server_voice || 'lessac';
  ddPaint('svoice');
  ddFill('c-voice', vs.server.voices.map(v => ({ v: v.id, label: `${v.label}${v.ready ? '' : ' (missing)'}` })));
  $('c-voice').value = profile.server_voice || 'lessac';
  ddPaint('c-voice');
  $('speakup').checked = profile.speak_up !== false;
  $('vstat').textContent = `browser voice: ${synthOK ? 'yes' : 'NO (native window)'} · server voice: ${vs.server.piper ? 'PIPER ✓' : vs.server.espeak ? 'espeak' : 'MISSING'}\nvoices dir: ${(vs.server.voices_dir || '')} (${vs.server.models_found || 0} models · ${(vs.server.voices || []).length} voices)`;
  if (synthOK) speechSynthesis.getVoices();
  try {
    const caps = await (await fetch('/api/desktop/caps')).json();
    $('sys').textContent = `${caps.control.os} · ${caps.control.desktop} · ${caps.control.session}`;
  } catch (e) { $('sys').textContent = 'system: unknown'; }
  if (!profile.completed_onboarding) $('onboard').classList.remove('hidden');
  else {
    await loadSessions(true);  // resume-render last session's turns, if any
    const h = new Date().getHours();
    const part = h < 5 ? 'night' : h < 12 ? 'morning' : h < 18 ? 'afternoon' : 'evening';
    const name = profile.display_name ? `, ${profile.display_name}` : '';
    const g = `Good ${part}${name}. What are we working on?`;
    addMsg('MITSU', g);
    if (profile.speak_up !== false) setTimeout(() => speak(g), 1200);
  }
  buildSuggest();
  $('froot').value = profile.workspace_dir || '';
  $('git-cwd').value = profile.workspace_dir || '';
  $('ci-root').value = profile.workspace_dir || '';
  connect(); loadAuto(); loadSkills(); loadMcp(); loadPlugins(); refreshTasks(); refreshFleet(); loadMem(); loadWake(); refreshOllama(); refreshCheckpoints(); refreshProjectConfig();
  loadActivity(); updateContext(); loadSessions(false);
  refreshQuestions(); fillLiveModels();
  loadCiServers();
  if ((profile.workspace_dir || '').trim()) refreshGit(true);
  refreshTerminals();
  // Open the mic on boot. The Start click already unlocked audio.
  // Opt out in Settings, or with Alt+A / /always.
  if (profile.always_listen !== false) setAlways(true);
  try {
    const w = await (await fetch('/api/wake')).json();
    $('wake').checked = !!w.listening;
    if (!$('wake').checked && !w.available) $('wake').disabled = true;
  } catch (e) {}
  setInterval(refreshTasks, 8000);
  setInterval(refreshTerminals, 4000);
  setInterval(updateContext, 25000);
  // unprompted check-ins: at most one per 30 min, only when speaking is welcome
  let lastHey = Date.now();
  setInterval(() => {
    if (profile.speak_up === false || !$('speak').checked) return;
    if (Date.now() - lastInteract < 30 * 60 * 1000) return;
    if (Date.now() - lastHey < 30 * 60 * 1000) return;
    lastHey = Date.now();
    const nudge = `Still here${profile.display_name ? ', ' + profile.display_name : ''}. Say the word when you need me.`;
    addMsg('MITSU', nudge); speak(nudge);
  }, 60 * 1000);
}
// custom dropdowns: themed button+list driving the hidden native select
// (native popups ignore styling in some engines — this never does)
function ddClose(except) {
  document.querySelectorAll('.dd-list').forEach(l => {
    if (l === except) return;
    l.classList.add('hidden');
    const b = $(l.id.replace(/-list$/, '-btn'));
    if (b) b.setAttribute('aria-expanded', 'false');
  });
}
function ddPaint(id) {
  const sel = $(id), btn = $(id + '-btn'), list = $(id + '-list');
  if (!sel || !btn) return;
  const cur = [...sel.options].find(o => o.value === sel.value);
  btn.textContent = ((cur && cur.textContent) || sel.value || '—') + ' ▾';
  btn.title = (cur && cur.textContent) || sel.value || '';
  if (list) {
    [...list.children].forEach(el => {
      const on = el.dataset.v === sel.value;
      el.classList.toggle('on', on);
      el.setAttribute('aria-selected', on ? 'true' : 'false');
    });
  }
}
function ddBuild(id) {
  const sel = $(id), list = $(id + '-list'), btn = $(id + '-btn');
  if (!sel || !list || !btn) return;
  btn.setAttribute('aria-haspopup', 'listbox');
  btn.setAttribute('aria-expanded', 'false');
  list.setAttribute('role', 'listbox');
  const toggle = e => {
    if (e) e.stopPropagation();
    const willOpen = list.classList.contains('hidden');
    ddClose(list);
    list.classList.toggle('hidden', !willOpen);
    btn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
  };
  btn.onclick = toggle;
  btn.onkeydown = e => {
    if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
      e.preventDefault(); toggle();
      const first = list.querySelector('div'); if (first) first.focus();
    } else if (e.key === 'Escape') { ddClose(); }
  };
  list.onkeydown = e => {
    const items = [...list.children];
    const idx = items.indexOf(document.activeElement);
    if (e.key === 'Escape') { e.stopPropagation(); ddClose(); btn.focus(); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); (items[idx + 1] || items[0])?.focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); (items[idx - 1] || items[items.length - 1])?.focus(); }
    else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      const cur = document.activeElement;
      if (cur && cur.dataset && cur.dataset.v !== undefined) cur.click();
    }
  };
  list.onclick = e => {
    const item = e.target && e.target.closest ? e.target.closest('div') : null;
    const v = item && item.dataset ? item.dataset.v : undefined;
    if (v === undefined) return;
    sel.value = v;
    sel.dispatchEvent(new Event('change'));
    list.classList.add('hidden');
    btn.setAttribute('aria-expanded', 'false');
    ddPaint(id);
  };
  sel.addEventListener('change', () => ddPaint(id));
}
function ddFill(id, items) {
  const sel = $(id), list = $(id + '-list');
  if (!sel || !list) return;
  const keep = sel.value;
  sel.innerHTML = '';
  items.forEach(i => {
    const o = document.createElement('option');
    o.value = i.v; o.textContent = i.label;
    sel.appendChild(o);
  });
  if (keep && [...sel.options].some(o => o.value === keep)) sel.value = keep;
  list.innerHTML = '';
  items.forEach(i => {
    const d = document.createElement('div');
    d.textContent = i.label; d.dataset.v = i.v;
    d.tabIndex = -1; d.setAttribute('role', 'option');
    list.appendChild(d);
  });
  ddPaint(id);
}
document.addEventListener('click', () => ddClose());
ddBuild('provider'); ddBuild('model'); ddBuild('svoice'); ddBuild('key-prov');
ddBuild('personality'); ddBuild('ob-personality');
ddBuild('lm-provider'); ddBuild('lm-model');
ddBuild('akind'); ddBuild('mcp-transport'); ddBuild('fleet-max');
ddBuild('c-theme'); ddBuild('c-density'); ddBuild('c-accent'); ddBuild('c-isolation');
ddBuild('c-lang'); ddBuild('c-voice');
// selects whose options are static HTML still need their themed list filled
['akind', 'mcp-transport', 'fleet-max'].forEach(id => {
  const sel = $(id); if (!sel) return;
  ddFill(id, [...sel.options].map(o => ({ v: o.value, label: o.textContent })));
});
// The header pill says where the brain runs: this machine or a provider.
// Ollama being installed does not make a Gemini turn "local"; the pill
// follows the selected provider, not the machine.
function paintNet() {
  const p = $('provider').value;
  const prov = providers.find(x => x.name === p);
  const net = $('net');
  if (p === 'auto') {
    net.textContent = 'auto';
    net.title = 'Auto: local Ollama first, keyless cloud as fallback';
    return;
  }
  const local = prov ? !!prov.local : p === 'ollama';
  net.textContent = local ? 'local' : 'cloud';
  net.title = local ? 'The model runs on this machine'
                    : `The model runs at ${p}`;
}

// Personality is a saved profile field. The picker and the onboarding screen
// read the same list from the server, so the labels cannot drift.
let personalities = [];
async function loadPersonalities() {
  try {
    personalities = await (await fetch('/api/personalities')).json();
  } catch (e) {
    personalities = [{ id: 'friendly', label: 'Friendly', hint: '' }];
  }
  const items = personalities.map(p => ({ v: p.id, label: p.label }));
  ddFill('personality', items);
  ddFill('ob-personality', items);
  $('personality').value = profile.personality || 'friendly';
  $('ob-personality').value = profile.personality || 'friendly';
  ddPaint('personality'); ddPaint('ob-personality');
  paintPersona();
}
function paintPersona() {
  const id = $('personality').value || 'friendly';
  const p = personalities.find(x => x.id === id);
  $('persona-hint').textContent = p ? p.hint : '';
  const custom = id === 'custom';
  $('persona-custom').classList.toggle('hidden', !custom);
  $('persona-save').classList.toggle('hidden', !custom);
  if (custom) $('persona-custom').value = profile.custom_instructions || '';
}
async function saveProfile() {
  await fetch('/api/profile', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(profile)
  });
}
$('personality').onchange = async () => {
  profile.personality = $('personality').value;
  paintPersona();
  await saveProfile();
};
$('persona-save').onclick = async () => {
  profile.personality = 'custom';
  profile.custom_instructions = $('persona-custom').value.trim();
  await saveProfile();
  $('persona-hint').textContent = 'Saved. Applies from the next message.';
};
let refreshModelsSeq = 0;
async function refreshModels() {
  paintNet();
  const p = $('provider').value;
  const seq = ++refreshModelsSeq;
  if (p === 'auto') {
    let d = { provider: 'auto', model: 'auto' };
    try { d = await (await fetch('/api/defaults')).json(); } catch (e) {}
    if (seq !== refreshModelsSeq || $('provider').value !== p) return;
    ddFill('model', [{ v: 'auto', label: `auto → ${d.provider}/${d.model}` }]);
    $('model').value = 'auto'; ddPaint('model');
    $('pmodel').textContent = `auto → ${d.provider} / ${d.model}`;
    return;
  }
  let list = [];
  try {
    const r = await fetch('/api/models?provider=' + encodeURIComponent(p));
    const data = await r.json();
    if (Array.isArray(data)) list = data;
  } catch (e) {}
  // A slow reply for a provider the user already switched away from must
  // never overwrite the new provider's model list (e.g. OpenRouter's
  // catalog landing while Ollama is selected and rejecting its tag).
  if (seq !== refreshModelsSeq || $('provider').value !== p) return;
  ddFill('model', (list.length ? list : [{ id: profile.default_model || '', installed: true }])
    .map(m => {
      const locked = (p === 'zen' || p === 'go') && m.free;
      return { v: m.id, label: `${m.id}${m.free ? ' FREE' : ''}${locked ? '·OpenCode-app-only' : ''}${m.installed ? '' : ' ○'}` };
    }));
  $('pmodel').textContent = p + ' / ' + ($('model').value || profile.default_model || '');
}
// Live task model: change the model of running coding/desk loops mid-task.
async function fillLiveModels(preferProvider, preferModel) {
  const usable = providers.filter(x => x.usable);
  const pv = $('lm-provider').value;
  const cur = preferProvider
    || (usable.some(x => x.name === $('provider').value) ? $('provider').value
      : (usable.some(x => x.name === pv) ? pv : ((usable[0] || {}).name || '')));
  ddFill('lm-provider', usable.length
    ? usable.map(p => ({ v: p.name, label: p.name }))
    : [{ v: '', label: 'no usable provider' }]);
  if (cur) $('lm-provider').value = cur;
  ddPaint('lm-provider');
  await loadLiveModelList(preferModel);
}
async function loadLiveModelList(preferred) {
  const p = $('lm-provider').value;
  if (!p) {
    ddFill('lm-model', [{ v: '', label: '—' }]);
    return;
  }
  let list = [];
  try {
    const r = await (await fetch('/api/models?provider=' + encodeURIComponent(p))).json();
    if (Array.isArray(r)) list = r;
  } catch (e) {}
  if (!list.length) list = [{ id: profile.default_model || '', installed: true }];
  ddFill('lm-model', list.map(m => {
    const locked = (p === 'zen' || p === 'go') && m.free;
    return { v: m.id, label: `${m.id}${m.free ? ' FREE' : ''}${locked ? '·OpenCode-app-only' : ''}${m.installed === false ? ' ○' : ''}` };
  }));
  const want = preferred || (p === $('provider').value ? $('model').value : '');
  if (want && [...$('lm-model').options].some(o => o.value === want)) {
    $('lm-model').value = want; ddPaint('lm-model');
  }
}
$('lm-provider').addEventListener('change', () => loadLiveModelList());
$('lm-switch').onclick = async () => {
  const p = $('lm-provider').value, m = $('lm-model').value;
  if (!p || !m) { $('lm-out').textContent = 'Pick a provider and model first.'; return; }
  $('lm-switch').disabled = true;
  $('lm-out').textContent = `Switching active work to ${p}/${m}…`;
  try {
    const r = await (await fetch('/api/model/switch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: p, model: m, task: '' })
    })).json();
    if (r.ok) {
      const kinds = (r.changed || []).map(c => {
        let s = c.kind || 'agent';
        if (c.task) s += ' ' + c.task;
        if (c.pending) s += ' ' + c.pending;
        return s;
      });
      $('lm-out').textContent = `Now ${p}/${m} · switched ${kinds.join(', ')}`;
      refreshTasks();
    } else {
      $('lm-out').textContent = r.error || r.detail || 'Nothing is running with a model right now.';
    }
  } catch (e) {
    $('lm-out').textContent = 'Switch failed: ' + (e.message || e);
  }
  $('lm-switch').disabled = false;
};
// Mitsu voice picker — speaks a preview in the new voice
$('svoice').onchange = async () => {
  profile.server_voice = $('svoice').value;
  if ($('c-voice')) { $('c-voice').value = profile.server_voice; ddPaint('c-voice'); }
  await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
  serverSpeak('Voice updated. This is how I sound now.', () => setState('idle'));
};
$('speakup').onchange = async () => {
  profile.speak_up = $('speakup').checked;
  if ($('c-speakup')) $('c-speakup').checked = profile.speak_up;
  await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
};
// provider picker shows only probe-verified working brains.
// Anything locked/keyless/dead hides; "other providers" opens the key modal.
function fillProviderDD() {
  const okP = providers.filter(x => x.usable);
  const localDown = providers.filter(x => !x.usable && x.local);
  const keyP = providers.filter(x => !x.usable && !x.local && x.needs_key !== false);
  ddFill('provider', [
    { v: 'auto', label: 'auto (local first)' },
    ...okP.map(p => ({ v: p.name, label: p.name })),
    ...(localDown.length ? [{ v: '__startollama', label: 'start local Ollama' }] : []),
    ...(keyP.length ? [{ v: '__add', label: 'other providers (add key)' }] : []),
  ]);
  const cur = $('provider').value;
  if (cur !== 'auto' && !okP.some(x => x.name === cur)) {
    const d = okP.find(x => x.name === profile.default_provider) || okP[0];
    if (d) $('provider').value = d.v;
    ddPaint('provider');
  }
  refreshModels();
}
function keyableProviders() {
  return providers.filter(x => !x.local && x.needs_key !== false);
}
function openKeyModal() {
  const offP = keyableProviders();
  // A native <select> popup is drawn by the OS: it ignores the dark theme
  // (white text on a light popup) and cannot animate. Reuse the themed,
  // animated dropdown used by the other pickers.
  ddFill('key-prov', offP.map(p => ({ v: p.name, label: p.name })));
  $('key-why').textContent = 'Add an API key to enable a provider. No key → stay on local Ollama or keyless Pollinations.';
  $('keymodal').classList.remove('hidden');
}
$('provider').addEventListener('change', async () => {
  if ($('provider').value === '__startollama') {  // local brain installed but stopped
    addMsg('MITSU', 'Starting local Ollama (no sudo, user-level)…');
    const r = await (await fetch('/api/ollama/start', { method: 'POST' })).json();
    addMsg('MITSU', r.ok ? `Ollama up — ${r.models.join(', ') || 'no models yet'}` : r.msg);
    providers = await (await fetch('/api/providers?probe=1')).json();
    fillProviderDD();
    if (providers.some(x => x.name === 'ollama' && x.usable)) {
      $('provider').value = 'ollama'; ddPaint('provider');
      await refreshModels();
      profile.provider_mode = 'manual';
      profile.default_provider = 'ollama'; profile.default_model = $('model').value;
      await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
    }
    return;
  }
  if ($('provider').value === '__add') {  // picker's "add a key" entry
    openKeyModal();
    const keep = providers.find(x => x.usable);
    if (keep) { $('provider').value = keep.name; }
    ddPaint('provider');
    return;
  }
  if ($('provider').value === 'auto') {
    profile.provider_mode = 'auto';
    profile.default_provider = 'auto'; profile.default_model = 'auto';
    await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
    await refreshModels();
    addMsg('MITSU', 'Auto mode — local Ollama first, keyless cloud as fallback.');
    return;
  }
  profile.provider_mode = 'manual';
  const p = providers.find(x => x.name === $('provider').value);
  if (p && !p.usable) {  // selected a dead/locked one (stale data)
    if (!p.local) openKeyModal();
    const keep = providers.find(x => x.usable);
    if (keep) { $('provider').value = keep.name; }
    ddPaint('provider');
    return;
  }
  const chosen = $('provider').value;
  await refreshModels();
  if ($('provider').value !== chosen) return;
  if (p && p.needs_key && !p.has_key) {
    openKeyModal();
  } else {
    profile.default_provider = $('provider').value; profile.default_model = $('model').value;
    await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
  }
});
$('key-ok').onclick = async () => {
  const name = $('key-prov').value || (keyableProviders()[0] || {}).name;
  const p = name && providers.find(x => x.name === name);
  const k = $('key-in').value.trim();
  if (p && k) {
    await fetch('/api/providers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: p.name, kind: p.kind, api_key: k, default_model: p.default_model || '' })
    });
    providers = await (await fetch('/api/providers?probe=1')).json();
    fillProviderDD();
    $('provider').value = p.name; ddPaint('provider');
    await refreshModels();
    // The server returns a provider-safe model. Use what the picker now
    // shows instead of echoing the model from the previous provider.
    if (p.default_model && [...$('model').options].some(o => o.value === p.default_model)) {
      $('model').value = p.default_model; ddPaint('model');
    }
    profile.provider_mode = 'manual';
    profile.default_provider = p.name;
    profile.default_model = $('model').value || p.default_model || '';
    await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
    addMsg('MITSU', `Key saved — ${p.name} is in the picker if it answers (probed live).`);
  }
  $('key-in').value = ''; $('keymodal').classList.add('hidden');
};
$('key-no').onclick = () => {
  const keep = providers.find(x => x.usable);
  if (keep && !$('provider').value || $('provider').value === '__add') {
    $('provider').value = keep ? keep.name : profile.default_provider;
    ddPaint('provider'); refreshModels();
  }
  $('keymodal').classList.add('hidden');
};
$('model').onchange = async () => {
  $('pmodel').textContent = $('provider').value + ' / ' + $('model').value;
  // Persist an explicit model pick so a reload does not fall back to an
  // old provider's model.
  if ($('provider').value !== 'auto' && $('model').value) {
    profile.provider_mode = 'manual';
    profile.default_provider = $('provider').value;
    profile.default_model = $('model').value;
    await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
  }
};
function connect() {
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/chat');
  ws.onopen = () => {
    wsAlive = true;
    if (act.textContent.startsWith('Disconnected')) act.textContent = 'Idle';
    refreshQuestions();
    if (resumePending) {
      resumePending = false;
      try { ws.send(JSON.stringify({ type: 'chat.resume' })); } catch (e) {}
    }
  };
  ws.onclose = () => {
    wsAlive = false;
    if (state === 'working') resumePending = true;
    act.textContent = 'Disconnected — reconnecting…';
    setState('idle');
    setTimeout(() => { connect(); }, 3000);
  };
  ws.onerror = () => { try { ws.close(); } catch (e) {} };
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === 'activity') {
      act.textContent = m.text;
      if (m.task) refreshTasks();
      else setState('working', 'WORKING');
    }
    if (m.type === 'delta') {
      if (!streamEl) {
        streamEl = addMsg('MITSU', '', '…');
        streamBody = streamEl.querySelector('.who + div');
      }
      streamBody.textContent += m.text;
      log.scrollTop = log.scrollHeight;
      setState('working', 'REPLYING');
    }
    if (m.type === 'message') {
      const repeat = m._replay && m.text === lastMitsu;
      if (!repeat) {
        if (streamEl) {
          paintRichText(streamBody, m.text || streamBody.textContent);
          paintWho(streamEl, 'MITSU',
            (m.provider && m.model ? `${m.provider}/${m.model}` : ''));
          streamEl = null; streamBody = null;
        } else {
          addMsg('MITSU', m.text, `${m.provider}/${m.model}`);
        }
        loadMem();
        refreshCheckpoints();
        if (m.image) addImg('MITSU ▣', m.image);
        if (m.approval) askAgentApproval(m.approval);
        if (m.question) addQuestionCard(m.question);
        meta.textContent = `model ${m.model} · ${m.route || ''}`;
        lastMitsu = m.text || '';
      }
    }
    if (m.type === 'question') addQuestionCard(m);
    if (m.type === 'question.answered') {
      const label = m.kind === 'missing' || m.kind === 'error'
        ? 'Question expired or already closed.'
        : (m.text ? `Answered: ${m.text}` : 'Answered.');
      document.querySelectorAll('.qcard').forEach(card => {
        if (card.dataset.qid === m.id) lockQuestion(card, label);
      });
    }
    if (m.type === 'model.switched' && m.ok) {
      const liveOut = $('lm-out');
      if (liveOut) {
        liveOut.textContent = `Now ${m.provider}/${m.model} · ${(m.changed || []).length} active loop(s) switched.`;
      }
    }
    if (m.type === 'speak') {
      speak(m.text);
      // conversation mode: when the reply finishes, listen again
      if (convo) {
        const w = setInterval(() => {
          if (state === 'idle') { clearInterval(w); if (convo) serverListen(true); }
        }, 600);
      }
    }
    if (m.type === 'idle') { act.textContent = 'Idle'; if (state === 'working') setState('idle'); }
    if (m.type === 'activity.log') pushActivity(m.entry);
    if (m.type === 'activity.cleared') { actEntries = []; renderActivity(); }
    if (m.type === 'context.compacted') { updateContext(); loadMem(); }
    if (m.type === 'git.worktrees_changed') refreshWorktrees();
    if (m.type === 'checkpoints.changed') refreshCheckpoints();
    if (m.type === 'session.changed') {
      loadSessions(false);
      if (m.active && m.active !== activeSessionId && !sessionSwitching && !streamEl) {
        activateSession(m.active, false);
      }
    }
    if (m.type === 'terminals.changed') refreshTerminals();
    if (m.type === 'browser.changed') {
      if (!browserOpen) showBrowserDock(false);
      else refreshBrowserPanel();
    }
    if (m.type === 'notify') {
      $('alerts').textContent = `${m.title}: ${m.body}\n` + $('alerts').textContent;
      speak(`${m.title}. ${m.body}`);
    }
    if (m.type === 'research.done') act.textContent = 'Report ready';
    if (m.type === 'fleet.plan' && m.run) {
      if (!fleetRun || fleetRun.id !== m.run.id) fleetPicked = -1;
      renderFleet(m.run, true);
      watchFleet(m.run.id);
    }
    if (m.type === 'fleet.worker') fleetWorkerEvent(m);
    if (m.type === 'fleet.done') {
      if (fleetWatchTimer) { clearInterval(fleetWatchTimer); fleetWatchTimer = null; }
      if (m.run) renderFleet(m.run, true);
      refreshTasks();
      if (m.origin === 'chat' && m.text) {
        streamEl = null; streamBody = null;
        const sub = `${m.provider || ''}/${m.model || ''}`.replace(/^\/|\/$/g, '');
        addMsg('MITSU', m.text, sub);
        loadMem();
        refreshCheckpoints();
        meta.textContent = `model ${m.model || ''} · fleet ${m.run ? m.run.id : ''}`;
        act.textContent = m.ok ? 'Fleet report ready' : 'Fleet failed';
      } else if (m.run && m.run.status === 'failed') {
        act.textContent = 'Fleet failed';
      }
    }
    if (m.type === 'wake') {
      setState('listening', 'YES?');
      addMsg('MITSU', `Yes? Listening… (${m.word || 'wake'})`);
      speak('Yes?');
      setTimeout(() => { if (state !== 'speaking') serverListen(false); }, 2500);
    }
    if (m.type === 'sudo.prompt') {
      $('sudo').classList.remove('hidden'); $('sudo-why').textContent = m.prompt;
      $('sudo-ok').onclick = () => {
        ws.send(JSON.stringify({ type: 'sudo.password', token: m.token, password: $('sudo-pw').value }));
        $('sudo-pw').value = ''; $('sudo').classList.add('hidden');
      };
      $('sudo-no').onclick = () => {
        ws.send(JSON.stringify({ type: 'sudo.password', token: m.token, password: '' }));
        $('sudo').classList.add('hidden');
      };
    }
  };
}
$('form').onsubmit = e => {
  e.preventDefault();
  const t = $('in').value.trim(); if (!t && !attachments.length) return;
  if (!ws || ws.readyState !== 1) {
    addMsg('MITSU', 'Not connected — reconnecting, send again in a moment.');
    try { connect(); } catch (e) {}
    return;
  }
  if (t.startsWith('/')) { $('in').value = ''; autoresize(); slash(t); return; }
  sendChat(t);
};
function submitPrompt(t) {
  t = (t || '').trim(); if (!t) return;
  if (t.startsWith('/')) { slash(t); return; }
  if (!ws || ws.readyState !== 1) {
    addMsg('MITSU', 'Not connected — reconnecting, send again in a moment.');
    try { connect(); } catch (e) {}
    return;
  }
  sendChat(t);
}
/* ---------- attachments: any image, video, or file ---------- */
$('attach').onclick = () => $('files').click();
$('files').onchange = async e => {
  const files = [...(e.target.files || [])];
  e.target.value = '';
  for (const f of files) {
    setState('working', 'UPLOADING');
    try {
      const r = await fetch('/api/upload?name=' + encodeURIComponent(f.name),
        { method: 'POST', body: f }).then(x => x.json());
      if (r.ok) { attachments.push(r); renderAttachments(); }
      else addMsg('MITSU', `Upload failed: ${r.error || 'unknown error'}`);
    } catch (err) {
      addMsg('MITSU', 'Upload failed: ' + err.message);
    }
  }
  setState('idle', 'IDLE');
};
function renderAttachments() {
  const box = $('attachlist'); box.innerHTML = '';
  attachments.forEach((a, i) => {
    const chip = document.createElement('div');
    chip.style.cssText = 'display:flex;align-items:center;gap:8px;padding:5px 8px;margin:4px 6px 0 0;border:1px solid var(--line);border-radius:9px;font-size:12px;background:var(--panel,rgba(255,255,255,.04))';
    if (a.preview) {
      const im = document.createElement('img');
      im.src = a.preview; im.alt = '';
      im.style.cssText = 'width:30px;height:30px;object-fit:cover;border-radius:6px';
      chip.appendChild(im);
    }
    const label = document.createElement('span');
    label.textContent = `${a.name} · ${a.kind}`;
    chip.appendChild(label);
    const x = document.createElement('button');
    x.type = 'button'; x.textContent = '×'; x.title = 'Remove';
    x.style.cssText = 'background:none;border:0;cursor:pointer;font-size:16px;line-height:1';
    x.onclick = () => { attachments.splice(i, 1); renderAttachments(); };
    chip.appendChild(x);
    box.appendChild(chip);
  });
}
/* ---------- video call: webcam frames, no recording ---------- */
$('videobtn').onclick = () => $('videocall').classList.remove('hidden');
$('vc-close').onclick = stopVideo;
$('vc-stop').onclick = stopVideo;
$('vc-start').onclick = startVideo;
function scheduleLook(ms) {
  if (vcTimer) clearTimeout(vcTimer);
  vcTimer = setTimeout(snapVideo, ms);
}
async function startVideo() {
  if (vcStream) return;
  try {
    vcStream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 480 } }, audio: false });
    $('vc-video').srcObject = vcStream;
    $('vc-say').textContent = 'Camera on.';
    $('vc-status').textContent = 'First look in a moment…';
    setState('listening', 'WATCHING');
    scheduleLook(1200);
  } catch (e) {
    $('vc-say').textContent = 'Camera is off.';
    $('vc-status').textContent = 'No camera: ' + e.message;
  }
}
function stopVideo() {
  if (vcTimer) { clearTimeout(vcTimer); vcTimer = null; }
  if (vcStream) { vcStream.getTracks().forEach(t => t.stop()); vcStream = null; }
  $('vc-video').srcObject = null;
  $('vc-say').textContent = 'Camera is off.';
  $('vc-status').textContent = '';
  setState('idle', 'IDLE');
}
async function snapVideo() {
  if (!vcStream) return;
  if (vcBusy) { scheduleLook(1500); return; }
  const v = $('vc-video');
  if (!v.videoWidth) { scheduleLook(1500); return; }
  vcBusy = true;
  const started = Date.now();
  let wait = 7000;
  try {
    // A local vision model is much faster on a small frame, and a face is
    // still perfectly readable at 384px. Sending 1280x720 made one look
    // take minutes.
    const scale = Math.min(1, 384 / Math.max(v.videoWidth, v.videoHeight));
    const c = document.createElement('canvas');
    c.width = Math.round(v.videoWidth * scale);
    c.height = Math.round(v.videoHeight * scale);
    c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
    const image = c.toDataURL('image/jpeg', 0.8);
    $('vc-status').textContent = 'Looking…';
    const ctl = new AbortController();
    const killer = setTimeout(() => ctl.abort(), 110000);
    let r;
    try {
      r = await fetch('/api/vision/frame', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ image, provider: $('provider').value,
                               model: $('model').value }),
        signal: ctl.signal
      }).then(x => x.json());
    } finally { clearTimeout(killer); }
    const secs = Math.round((Date.now() - started) / 1000);
    if (r.ok) {
      $('vc-say').textContent = r.text;
      $('vc-status').textContent = `Took ${secs}s · ${r.via || 'vision'}`;
      if ($('speak').checked && Date.now() - vcSpoke > 15000) {
        vcSpoke = Date.now(); speak(r.text);
      }
    } else {
      $('vc-status').textContent = r.error || 'I could not see that frame.';
      wait = 15000;
    }
  } catch (e) {
    $('vc-status').textContent = e.name === 'AbortError'
      ? 'That look timed out. I will keep trying.'
      : 'Vision failed: ' + e.message;
    wait = 15000;
  } finally {
    vcBusy = false;
    if (vcStream) scheduleLook(wait);
  }
}
$('videocall').addEventListener('click', e => {
  if (e.target === $('videocall')) stopVideo();
});
// roomy composer: auto-grows, Enter sends, Shift+Enter newline
function autoresize() {
  const ta = $('in');
  ta.style.height = 'auto';
  ta.style.height = Math.min(ta.scrollHeight, window.innerHeight * 0.3) + 'px';
}
$('in').addEventListener('input', autoresize);
$('in').addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  const sendNow = profile.enter_to_send === false
    ? (e.ctrlKey || e.metaKey)
    : (!e.shiftKey);
  if (sendNow) { e.preventDefault(); $('form').requestSubmit(); }
});
function sendChat(t, opts) {
  opts = opts || {};
  lastInteract = Date.now();
  t = (t || '').trim();
  if (attachments.length) {
    const list = attachments.map(a => `[Attached ${a.kind}: ${a.path}]`);
    t = (t || 'Describe the attached files.') + '\n\n' + list.join('\n');
    attachments = []; renderAttachments();
  }
  $('in').value = '';
  const emo = lastEmotion;
  lastEmotion = null;
  autoresize();
  streamEl = null; streamBody = null;
  lastMitsu = '\u0000';
  stopVoice(); if (!opts.noEcho) addMsg('You', t); setState('working', 'THINKING');
  try {
    ws.send(JSON.stringify({
      type: 'chat', text: t, provider: $('provider').value,
      model: $('model').value, auto_route: $('auto').checked, speak: $('speak').checked,
      emotion: emo, session_id: activeSessionId || undefined
    }));
  } catch (e) {
    addMsg('MITSU', 'Send failed (disconnected) — reconnecting, try again.');
    try { connect(); } catch (e2) {}
    setState('idle');
  }
}
// slash commands — every agent answers to these
async function slash(t) {
  const [cmd, ...rest] = t.slice(1).split(' ');
  const arg = rest.join(' ').trim();
  addMsg('You', t);
  const say = m => addMsg('MITSU', m);
  switch (cmd) {
    case 'help': $('keys').classList.remove('hidden'); break;
    case 'clear': log.innerHTML = ''; streamEl = null; streamBody = null; break;
    case 'compact': {
      const keep = parseInt(arg, 10);
      await doCompact(Number.isFinite(keep) ? keep : 4, true);
      break;
    }
    case 'new': {
      const r = await newSession(arg);
      if (r) say(`New session: ${r.session.title}`);
      break;
    }
    case 'sessions': openSessions(); break;
    case 'resume': {
      if (!arg) { openSessions(); break; }
      await loadSessions(false);
      const q = arg.toLowerCase();
      const hit = sessionsCache.find(s => s.id === arg || s.id.startsWith(arg))
        || sessionsCache.find(s => (s.title || '').toLowerCase().includes(q));
      if (hit) await activateSession(hit.id, true);
      else say(`No session matching “${arg}”. /sessions lists them all.`);
      break;
    }
    case 'worktree': {
      const card = $('git-card');
      if (card) card.open = true;
      await refreshWorktrees();
      say('Worktrees live in the Git panel (right rail): create one, then Use it — this session binds to that folder.');
      break;
    }
    case 'undo': {
      const d = await undoLastChange();
      if (d && d.error) say('Undo failed: ' + d.error);
      else if (d) say(d.message + (d.skipped ? ` (${d.skipped} unrestorable change(s) skipped.)` : ''));
      else say('Undo cancelled.');
      break;
    }
    case 'project': {
      openSettings();
      switchCfgTab('general');
      await refreshProjectConfig();
      say('Project config lives in .mitsu/config.json in your workspace — status and fields are in Settings → General.');
      break;
    }
    case 'tasks': refreshTasks(); say('Tasks refreshed (right rail).'); break;
    case 'stop': stopAll(); say('Stopped everything.'); break;
    case 'remember': case 'forget':
      if (arg) sendChat(`${cmd} ${arg}`); else say(`Usage: /${cmd} <text>`);
      break;
    case 'research':
      if (arg) { $('rq').value = arg; $('rgo').click(); } else say('Usage: /research <question>');
      break;
    case 'work': case 'code':
      if (arg) sendChat('build ' + arg); else say('Usage: /work <task> — Mitsu builds it in your workspace.');
      break;
    case 'fleet':
      if (arg) startFleet(arg, 'chat');
      else say('Usage: /fleet <goal> — parallel specialist agents research and report; no files or commands.');
      break;
    case 'skills':
      sendChat('list skills');
      break;
    case 'skill': {
      if (!arg) { say('Usage: /skill <name> <task> — loads one of the OpenCode/Mitsu skills.'); break; }
      const [name, ...more] = arg.split(/\s+/);
      sendChat(`use the ${name} skill ${more.join(' ')}`.trim());
      break;
    }
    case 'build':
      if (arg) { $('bgoal').value = arg; $('bgo').click(); } else say('Usage: /build <goal>');
      break;
    case 'pull':
      if (arg) {
        const r = await (await fetch('/api/ollama/pull', { method: 'POST',
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: arg }) })).json();
        say(`Pulling ${arg} (task ${r.task_id}).`);
      } else say('Usage: /pull <model>');
      break;
    case 'memory':
      await loadMem();
      openSettings('memory');
      break;
    case 'shot': $('shot').click(); break;
    case 'what': sendChat('What is on my screen? ' + arg); break;
    case 'always': setAlways(!always); say(always ? 'Always listening on.' : 'Always listening off.'); break;
    case 'su': openSu(); break;
    case 'model': {
      const [p, ...mm] = arg.split(' ');
      if (p) { $('provider').value = p; $('provider').dispatchEvent(new Event('change')); }
      if (mm.length) $('model').value = mm.join(' ');
      break;
    }
    case 'voice':
      if (arg) { $('svoice').value = arg; $('svoice').dispatchEvent(new Event('change')); }
      else {
        const opts = [...$('svoice').options].map(o => o.value).filter(Boolean);
        say('Voices: ' + (opts.length ? opts.join(', ') : 'lessac, amy, ryan, ljspeech, arctic, kristin, dante, joe, sparkle, mochi') + '.');
      }
      break;
    default: say(`Unknown /${cmd}. Try /help.`);
  }
}
// keyboard shortcuts
document.addEventListener('keydown', e => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
  if (e.key === 'Escape') {
    stopVoice();
    document.querySelectorAll('.modal').forEach(m => m.classList.add('hidden'));
    return;
  }
  if (e.ctrlKey && e.shiftKey && (e.key === 'X' || e.key === 'x')) { e.preventDefault(); stopAll(); return; }
  if (e.ctrlKey && e.key === 'Enter') {
    if (e.target && e.target.id === 'in') return;
    e.preventDefault(); $('form').requestSubmit(); return;
  }
  // Alt+T toggles the terminal dock even while typing in an input, so it can
  // close the dock from the terminal's own input line.
  if (e.altKey && (e.key === 't' || e.key === 'T')) { e.preventDefault(); toggleTermDock(); return; }
  if (e.altKey && (e.key === 'b' || e.key === 'B')) { e.preventDefault(); toggleBrowserDock(); return; }
  if (typing) return;
  if (e.key === '/') { e.preventDefault(); $('in').focus(); }
  else if (e.key === '?') $('keys').classList.toggle('hidden');
  else if (e.altKey && (e.key === 'm' || e.key === 'M')) { e.preventDefault(); $('mic').click(); }
  else if (e.altKey && (e.key === 'a' || e.key === 'A')) { e.preventDefault(); setAlways(!always); }
  else if (e.altKey && (e.key === 'o' || e.key === 'O')) {    e.preventDefault();
    document.querySelectorAll('details.card').forEach(d => { if (d.textContent.includes('Ollama models')) d.open = true; });
    $('oq').focus();
  }
  else if (e.altKey && (e.key === 'r' || e.key === 'R')) { e.preventDefault(); $('rq').focus(); }
  else if (e.altKey && (e.key === 'f' || e.key === 'F')) { e.preventDefault(); $('ftree').click(); }
  else if (e.altKey && (e.key === 's' || e.key === 'S')) { e.preventDefault(); $('settings').click(); }
});
$('keys-close').onclick = () => $('keys').classList.add('hidden');
$('keysbtn').onclick = () => $('keys').classList.remove('hidden');
function closeDrawers() { document.body.classList.remove('show-sidebar', 'show-activity'); }
$('sidebar-toggle').onclick = () => { closeDrawers(); document.body.classList.add('show-sidebar'); };
$('activity-toggle').onclick = () => { closeDrawers(); document.body.classList.add('show-activity'); };
$('sidebar-close').onclick = closeDrawers;
$('activity-close').onclick = closeDrawers;
$('scrim').onclick = closeDrawers;
$('mdoctor').onclick = async () => {
  const d = await (await fetch('/api/stt/doctor')).json();
  $('dout').textContent =
    `recorder: ${d.recorder || 'NONE'}\nusing: ${d.chosen_source || '—'}${d.chosen_peak != null ? ` (peak ${d.chosen_peak})` : ''}\n` +
    `default: ${d.default_source || '—'}\nsources:\n${(d.sources || []).map(s => '  ' + s).join('\n') || '  (none found)'}\n` +
    (d.hints.length ? 'fix:\n' + d.hints.map(h => '  • ' + h).join('\n') : 'mic path looks OK — try Mic');
};
$('shush').onclick = stopVoice;
$('mic').onclick = async () => {
  // Server STT also estimates vocal tone (happy/sad/angry/calm), so prefer
  // it whenever whisper and a recorder are actually available.
  try {
    const st = await (await fetch('/api/stt/status')).json();
    if (st.available) { serverListen(false); return; }
  } catch (e) {}
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (SR) {
    if (rec) { rec.stop(); rec = null; setState('idle'); return; }
    rec = new SR(); rec.lang = profile.language || 'en'; ensureAC(); setState('listening');
    rec.onresult = e => { $('in').value = e.results[0][0].transcript; autoresize(); $('form').requestSubmit(); };
    rec.onend = () => { rec = null; if (state === 'listening') setState('idle'); };
    rec.onerror = () => { addMsg('MITSU', 'Mic error — typed input still works.'); setState('idle'); };
    rec.start(); act.textContent = 'Listening…';
  } else {
    serverListen(false);
  }
};
let convo = false;
$('convo').onclick = () => {
  convo = !convo;
  $('convo').classList.toggle('on', convo);
  $('convo').setAttribute('aria-pressed', convo ? 'true' : 'false');
  act.textContent = convo ? 'Conversation mode on.' : 'Idle';
  if (convo) serverListen(false);
};
// server mic + denoise + whisper. chain=true when continuing a conversation.
let listening = false; // one server capture at a time — never overlap
let always = false;    // Always-on: mic stays open, talk anytime
let lastHeard = { text: '', at: 0 };
let lastEmotion = null;  // tone from the last voice capture, cleared after send
let lastSpoken = { text: '', at: 0 };  // self-echo guard
let listenAbort = null;
// ---- super user (pass-phase here, digest only server-side) ----
let suMode = 'setup';  // setup | unlock
async function openSu() {
  const st = await (await fetch('/api/su/status')).json();
  if (st.enabled && !st.unlocked) suMode = 'unlock';
  else if (st.unlocked) {
    addMsg('MITSU', `Super user UNLOCKED for ${Math.ceil(st.lock_left_s / 60)} min — /su unlock again after. Every command lands in su.log.`);
    return;
  }
  $('su-title').textContent = st.enabled ? 'UNLOCK SUPER USER' : 'ARM SUPER USER';
  $('su-why').textContent = st.enabled
    ? 'Enter your pass-phase to unlock local admin-grade shell for a short window.'
    : 'Set a pass-phase (never stored — only a digest). Arming enables gated shell: /su exec <cmd>. Sudo stays manual, always.';
  $('su-note').textContent = st.enabled
    ? `window: 1–30 min · shell allowed: ${st.allow_shell ? 'yes' : 'no'} · type /su disable to disarm`
    : 'type /su disable anytime to disarm; every action is logged';
  $('sumodal').classList.remove('hidden');
  $('su-pass').focus();
}
$('su-ok').onclick = async () => {
  const p = $('su-pass').value.trim();
  const ep = suMode === 'setup' ? '/api/su/setup' : '/api/su/unlock';
  const r = await (await fetch(ep, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ passphrase: p }) })).json();
  addMsg('MITSU', r.ok ? (suMode === 'setup' ? 'Super user ARMED. Unlock per session with /su unlock.' : `Super user UNLOCKED for ${r.minutes} min.`) : (r.error || 'failed'));
  $('su-pass').value = ''; $('sumodal').classList.add('hidden');
};
$('su-no').onclick = () => { $('su-pass').value = ''; $('sumodal').classList.add('hidden'); };
async function serverListen(chain) {
  // native window / no speech recognition → server mic + offline whisper
  if (listening || state === 'speaking') return;
  listening = true;
  const ac = new AbortController();
  listenAbort = ac;
  try {
    ensureAC(); setState('listening', 'LISTENING'); act.textContent = always ? 'Listening — talk anytime.' : 'Listening…';
    const r = await (await fetch('/api/stt/record', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ seconds: 12, vad: true, always: true }), signal: ac.signal
    })).json();
    // a TTS may have started while we waited: never clobber 'speaking'
    if (state === 'listening') setState('idle');
    const heard = (r.text || '').trim();
    const paused = !heard && (r.stream_sec || 0) < 0.1;
    if (paused) {
      // server muted the mic because Mitsu is talking; wait for /api/stt/resume
      if (always) setTimeout(() => { if (always && state === 'idle') serverListen(true); }, 1500);
      return;
    }
    const low = heard.toLowerCase().replace(/[.!?,]+$/g, '');
    const junk = ['thank you', 'thanks for watching', 'thank you for watching',
                  'subtitles by', 'amara.org', 'you',
                  "i know what i'm going to do", 'i know what i am going to do',
                  "i know what i'm gonna do"];
    const noise = heard && r.speech_sec != null && r.speech_sec < 0.5 && junk.includes(low);
    const dup = heard && heard === lastHeard.text && Date.now() - lastHeard.at < 3000;
    const echo = heard && echoOf(heard);
    if (noise || dup || echo) {
      // whisper hallucinating on a breath — keep ears open, say nothing
      if (always) setTimeout(() => { if (always && state === 'idle') serverListen(true); }, 250);
    } else if (heard) {
      lastHeard = { text: heard, at: Date.now() };
      lastEmotion = r.emotion || null;
      lastInteract = Date.now();
      act.textContent = 'Heard you.';
      $('in').value = heard; autoresize(); $('form').requestSubmit();
    } else if (!chain) {
      addMsg('MITSU', 'Heard nothing — check the mic, or type below.');
    } else if (always) {
      // silence in always-mode: re-arm shortly, loop never dies
      setTimeout(() => { if (always && state === 'idle') serverListen(true); }, 300);
    }
  } catch (e) {
    if (e && e.name === 'AbortError') return;  // TTS started — not a mic failure
    setState('idle');
    if (always) {
      // mic hiccup in always-mode: back off, then re-arm (never spam)
      act.textContent = 'Mic dropped. Reconnecting…';
      setTimeout(() => { if (always && state === 'idle') serverListen(true); }, 1200);
    } else {
      addMsg('MITSU', 'Voice input unavailable here (' + (e.message || e) + '). Type below, or use browser mode.');
    }
  } finally {
    if (listenAbort === ac) listenAbort = null;
    listening = false;
  }
}
function setAlways(on) {
  always = on;
  $('always').classList.toggle('on', on);
  $('always').setAttribute('aria-pressed', on ? 'true' : 'false');
  act.textContent = on ? 'Listening — talk anytime.' : 'Idle';
  if (on && state === 'idle') serverListen(true);
}
$('always').onclick = () => setAlways(!always);
// safety net: if anything returns to idle while always-mode is on, re-arm
setInterval(() => {
  if (always && state === 'idle' && !listening) serverListen(true);
}, 2000);
function stopAll() { stopVoice(); fetch('/api/stop', { method: 'POST' }); setState('idle'); }
$('vtest').onclick = () => { ensureAC(); serverSpeak('Voice is working.', () => setState('idle')); setState('speaking', 'TEST'); };
$('mtest').onclick = async () => {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (SR) { addMsg('MITSU', 'Mic backend present. Press Mic and speak.'); return; }
  try {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true });
    addMsg('MITSU', 'Mic hardware OK (level test passed). Speech-to-text needs browser mode or whisper installed — typed input works.');
    s.getTracks().forEach(tr => tr.stop());
  } catch (e) { addMsg('MITSU', 'No mic accessible here: ' + e.message); }
};
$('ob-go').onclick = async () => {
  profile.display_name = $('ob-name').value || 'friend';
  profile.personality = $('ob-personality').value;
  profile.completed_onboarding = true;
  $('personality').value = profile.personality;
  ddPaint('personality'); paintPersona();
  await fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profile) });
  $('onboard').classList.add('hidden');
  const g = `Hey ${profile.display_name}. What are we building today?`;
  addMsg('MITSU', g); speak(g);
  if (profile.always_listen !== false) setAlways(true);
};
$('workfocus').onclick = async () => {
  const r = await (await fetch('/api/desktop/work-focus', { method: 'POST' })).json();
  addMsg('MITSU', 'Work view: ' + (r.via || r.error));
};
function addImg(who, url) {
  const d = document.createElement('div'); d.className = 'msg';
  const w = document.createElement('div'); w.className = 'who'; w.textContent = who;
  const img = document.createElement('img');
  img.src = url; img.title = 'Click to open at full resolution';
  img.style.cssText = 'max-width:100%;border:1px solid var(--line);border-radius:8px;cursor:zoom-in';
  img.onclick = () => window.open(url, '_blank', 'noopener');
  d.append(w, img); log.appendChild(d); log.scrollTop = log.scrollHeight;
}
$('shot').onclick = async () => {
  const tok = await requestApproval('take a screenshot');
  if (!tok) return;
  const r = await (await fetch('/api/desktop/shot', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: tok })
  })).json();
  if (r.ok) addImg('MITSU ▣', r.data_url);
  else addMsg('MITSU', 'Screenshot failed: ' + (r.error || 'denied'));
};
$('wins').onclick = async () => {
  const r = await (await fetch('/api/desktop/windows')).json();
  addMsg('MITSU ▦', (r.windows || []).map(w => `• ${w.app}: ${w.title}`.slice(0, 90)).join('\n') || ('windows: ' + (r.error || 'none')));
};
$('rgo').onclick = async () => {
  const q = $('rq').value.trim(); if (!q) return;
  $('rout').textContent = 'Researching…';
  const { task_id } = await (await fetch('/api/research', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ question: q })
  })).json();
  const poll = setInterval(async () => {
    const r = await (await fetch('/api/research/' + task_id)).json();
    if (r.status === 'completed' || r.status === 'failed') {
      clearInterval(poll); $('rout').textContent = '';
      addMsg('MITSU 🔍', r.report || r.logs.join('\n')); speak('Research complete.');
    } else $('rout').textContent = r.logs.slice(-1)[0] || 'Working…';
  }, 1500);
};
let buildWatch = null;
$('bgo').onclick = async () => {
  const goal = ($('bgoal').value || '').trim();
  if (!goal) { $('bout').textContent = 'Type what to build first.'; $('bgoal').focus(); return; }
  $('bgo').disabled = true;
  $('bout').textContent = 'Starting the coding agent…';
  try {
    const dest = ($('bdest').value || '').trim() || profile.workspace_dir || '';
    const res = await fetch('/api/build', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goal, dest })
    });
    const r = await res.json();
    if (!res.ok || !r.task_id) throw new Error(r.detail || r.error || 'could not start');
    $('bout').textContent = `task ${r.task_id} · starting…`;
    speak('Build started. Watch the activity feed.');
    refreshTasks();
    watchBuild(r.task_id);
  } catch (e) {
    $('bgo').disabled = false;
    $('bout').textContent = 'Build failed to start: ' + (e.message || e);
  }
};
function watchBuild(id) {
  if (buildWatch) clearInterval(buildWatch);
  const tick = async () => {
    try {
      const all = await (await fetch('/api/tasks')).json();
      const t = all.find(x => x.id === id);
      if (!t) return;
      const pct = Math.round((t.progress || 0) * 100);
      const logs = t.logs || [];
      const last = logs.slice(-1)[0] || '';
      if (['completed', 'failed', 'cancelled'].includes(t.status)) {
        clearInterval(buildWatch); buildWatch = null;
        $('bgo').disabled = false;
        const out = t.status === 'completed' ? (t.output || 'Build complete.') : (t.output || last || t.status);
        $('bout').textContent = `task ${id} · ${t.status}` + (out ? `\n${out}` : '');
        refreshTasks();
      } else {
        $('bout').textContent = `task ${id} · ${t.status} · ${pct}%` + (last ? `\n${last}` : '');
      }
    } catch (e) {}
  };
  tick();
  buildWatch = setInterval(tick, 1200);
}
async function refreshTasks() {
  try {
    const r = await (await fetch('/api/tasks')).json();
    const box = $('tasks'); box.innerHTML = '';
    if (!r.length) box.textContent = 'none';
    r.slice(-8).reverse().forEach(t => {
      const d = document.createElement('div');
      d.className = 'taskrow';
      const head = document.createElement('div');
      head.className = 'taskline';
      const label = document.createElement('span');
      label.textContent = `${t.id} ${(t.name || '').slice(0, 40)} [${t.status}] ${Math.round((t.progress || 0) * 100)}%`;
      label.title = (t.logs || []).slice(-12).join('\n');
      head.appendChild(label);
      [['cancel', '✕'], ['pause', '⏸'], ['resume', '▶']].forEach(([a, ic]) => {
        const b = document.createElement('button');
        b.className = 'tbtn'; b.textContent = ic; b.title = a;
        b.disabled = (a === 'pause' && ['completed', 'failed', 'cancelled'].includes(t.status));
        b.onclick = () => fetch(`/api/tasks/${t.id}/${a}`, { method: 'POST' }).then(refreshTasks);
        head.appendChild(b);
      });
      d.appendChild(head);
      const bar = document.createElement('div');
      bar.className = 'progress';
      const fill = document.createElement('i');
      fill.style.width = Math.max(0, Math.min(100, Math.round((t.progress || 0) * 100))) + '%';
      bar.appendChild(fill);
      d.appendChild(bar);
      const last = (t.logs || []).slice(-1)[0] || '';
      if (last) {
        const sub = document.createElement('div');
        sub.className = 'meta tasksub';
        sub.textContent = last.slice(0, 160);
        d.appendChild(sub);
      }
      box.appendChild(d);
    });
  } catch (e) {}
}
/* ---------- multi-agent fleet ---------- */
function fleetAgentLabel(id) {
  const a = (fleetAgents || []).find(x => x.id === id);
  return a ? (a.name || a.id).replace(/\s+Agent$/i, '') : id;
}
async function loadFleetAgents() {
  try {
    const list = await (await fetch('/api/agents')).json();
    if (Array.isArray(list) && list.length) fleetAgents = list;
  } catch (e) {}
  const box = $('fleet-agents');
  if (!box) return;
  box.innerHTML = '';
  if (!fleetAgents.length) { box.textContent = 'no agents available'; return; }
  fleetAgents.forEach(a => {
    const lab = document.createElement('label');
    lab.className = 'chk';
    lab.title = a.description || '';
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.className = 'fleet-pick'; cb.value = a.id;
    const span = document.createElement('span');
    span.textContent = fleetAgentLabel(a.id);
    lab.append(cb, span);
    box.appendChild(lab);
  });
}
function renderFleet(run, showFinal) {
  if (!run || !run.id) return;
  if (!fleetRun || fleetRun.id !== run.id) fleetPicked = -1;
  fleetRun = run;
  const active = FLEET_ACTIVE.includes(run.status);
  const pct = Math.round((run.progress || 0) * 100);
  $('fleet-status').textContent =
    `${run.id} · ${run.status} · ${pct}% · ${run.provider || '?'}/${run.model || '?'}` +
    (run.error ? `\n${run.error}` : '');
  $('fleet-start').disabled = active;
  $('fleet-stop').disabled = !active;
  const box = $('fleet-workers'); box.innerHTML = '';
  (run.workers || []).forEach((w, i) => {
    const row = document.createElement('button');
    row.type = 'button';
    const cls = w.status === 'completed' ? 'done' : w.status === 'running' ? 'running'
      : w.status === 'failed' ? 'failed' : '';
    row.className = 'fleetworker ' + cls;
    row.title = w.prompt || w.title || '';
    const dot = document.createElement('span'); dot.className = 'fleetdot';
    dot.textContent = w.status === 'running' ? '●' : w.status === 'completed' ? '✓'
      : w.status === 'failed' ? '✕' : w.status === 'cancelled' ? '–' : '○';
    const name = document.createElement('span'); name.className = 'fleetname';
    name.textContent = `${fleetAgentLabel(w.agent)} — ${w.title || ''}`;
    const st = document.createElement('span'); st.className = 'fleetst';
    st.textContent = w.status;
    row.append(dot, name, st);
    row.onclick = () => {
      fleetPicked = i;
      const out = $('fleet-out');
      out.textContent = w.output || w.error || `${fleetAgentLabel(w.agent)} — ${w.title}\nstatus: ${w.status}` +
        (w.prompt ? `\n\n${w.prompt}` : '');
      out.classList.remove('hidden');
    };
    box.appendChild(row);
  });
  const out = $('fleet-out');
  const finalText = run.output || (run.error ? `Fleet run failed: ${run.error}` : '');
  if (showFinal && finalText && (fleetPicked < 0 || !active)) {
    out.textContent = finalText; out.classList.remove('hidden');
  }
}
function fleetWorkerEvent(m) {
  if (!fleetRun || fleetRun.id !== m.run_id || !m.worker) return;
  const list = fleetRun.workers || (fleetRun.workers = []);
  const i = list.findIndex(w => w.id === m.worker.id);
  if (i >= 0) list[i] = m.worker; else list.push(m.worker);
  if (typeof m.progress === 'number') fleetRun.progress = m.progress;
  if (fleetRun.status === 'queued' || fleetRun.status === 'planning') fleetRun.status = 'running';
  renderFleet(fleetRun, false);
  if (fleetPicked === i && (m.worker.output || m.worker.error)) {
    $('fleet-out').textContent = m.worker.output || m.worker.error;
    $('fleet-out').classList.remove('hidden');
  }
  refreshTasks();
}
function watchFleet(id) {
  if (fleetWatchTimer) { clearInterval(fleetWatchTimer); fleetWatchTimer = null; }
  if (!id) return;
  fleetWatchTimer = setInterval(async () => {
    try {
      const r = await (await fetch('/api/fleet/' + encodeURIComponent(id))).json();
      if (!r || !r.id) return;
      // Never let a stale poll overwrite a newer run in the card.
      if (fleetRun && fleetRun.id !== r.id) {
        const cur = FLEET_ACTIVE.includes(fleetRun.status);
        if (cur || fleetRun.created > r.created) {
          clearInterval(fleetWatchTimer); fleetWatchTimer = null; return;
        }
      }
      renderFleet(r, true);
      if (!FLEET_ACTIVE.includes(r.status)) {
        clearInterval(fleetWatchTimer); fleetWatchTimer = null; refreshTasks();
      }
    } catch (e) {}
  }, 1500);
}
async function startFleet(goal, origin) {
  goal = (goal || '').trim();
  if (!goal) {
    $('fleet-status').textContent = 'Type a goal for the fleet first.';
    $('fleet-goal').focus();
    return;
  }
  const picked = [...document.querySelectorAll('#fleet-agents .fleet-pick:checked')].map(c => c.value);
  const payload = {
    goal, origin: origin || 'ui',
    max_workers: parseInt($('fleet-max').value, 10) || 4,
    synthesize: $('fleet-synth').checked,
  };
  if (picked.length) {
    payload.subtasks = picked.map(id => ({
      agent: id,
      title: `${fleetAgentLabel(id)} task`,
      prompt: `Work on this goal from your ${fleetAgentLabel(id)} specialty:\n${goal}`,
    }));
  }
  $('fleet-start').disabled = true;
  $('fleet-status').textContent = 'Starting fleet…';
  try {
    const r = await (await fetch('/api/fleet/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })).json();
    if (!r.ok && !r.id) {
      $('fleet-status').textContent = r.detail || r.error || 'Fleet start failed.';
      $('fleet-start').disabled = false;
      return;
    }
    $('fleet-goal').value = '';
    renderFleet(r, true);
    watchFleet(r.id);
  } catch (e) {
    $('fleet-status').textContent = 'Fleet start failed: ' + (e.message || e);
    $('fleet-start').disabled = false;
  }
}
async function refreshFleet() {
  await loadFleetAgents();
  try {
    const r = await (await fetch('/api/fleet')).json();
    const latest = (r.runs || [])[0];
    if (!latest || fleetRun) return;
    const full = await (await fetch('/api/fleet/' + encodeURIComponent(latest.id))).json();
    if (full && full.id) {
      renderFleet(full, true);
      if (FLEET_ACTIVE.includes(full.status)) watchFleet(full.id);
    }
  } catch (e) {}
}
$('fleet-start').onclick = () => startFleet($('fleet-goal').value, 'ui');
$('fleet-stop').onclick = async () => {
  if (!fleetRun || !FLEET_ACTIVE.includes(fleetRun.status)) return;
  $('fleet-status').textContent = `Cancelling ${fleetRun.id}…`;
  $('fleet-stop').disabled = true;
  try {
    await fetch('/api/fleet/' + encodeURIComponent(fleetRun.id) + '/cancel', { method: 'POST' });
    watchFleet(fleetRun.id);
  } catch (e) {}
};
$('fleet-goal').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); startFleet($('fleet-goal').value, 'ui'); }
});
// server-initiated approval for a real agent action (command, write, shot)
function askAgentApproval(a) {
  $('ap-why').textContent =
    `Mitsu wants permission: ${a.summary || a.action || 'run an action'}. Approve once, or deny.`;
  $('approval').classList.remove('hidden');
  $('ap-ok').onclick = () => {
    $('approval').classList.add('hidden');
    if (!ws || ws.readyState !== 1) {
      addMsg('MITSU', 'Disconnected — the approval was not sent.');
      return;
    }
    ws.send(JSON.stringify({ type: 'tool.approve', id: a.id, approve: true }));
  };
  $('ap-no').onclick = () => {
    $('approval').classList.add('hidden');
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({ type: 'tool.approve', id: a.id, approve: false }));
    }
  };
}
// generic approval: returns a one-shot token, or null on deny
function requestApproval(action) {
  return new Promise(res => {
    $('ap-why').textContent = `Mitsu wants permission: ${action}. Approve once, or deny.`;
    $('approval').classList.remove('hidden');
    $('ap-ok').onclick = async () => {
      $('approval').classList.add('hidden');
      const r = await (await fetch('/api/approve', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action })
      })).json();
      res(r.token);
    };
    $('ap-no').onclick = () => { $('approval').classList.add('hidden'); res(null); };
  });
}
// files: list → preview → edit → approved save
let froot = '', fpath = '';
$('ftree').onclick = async () => {
  froot = $('froot').value.trim() || profile.workspace_dir || '/tmp';
  const r = await (await fetch('/api/workspace/tree?root=' + encodeURIComponent(froot))).json();
  const box = $('flist'); box.innerHTML = '';
  (r.files || []).slice(0, 300).forEach(f => {
    if (f.endsWith('/')) return;
    const d = document.createElement('div'); d.textContent = f;
    d.onclick = async () => {
      fpath = f; $('fname').textContent = f; $('fview').classList.remove('hidden');
      try {
        const c = await (await fetch('/api/workspace/file?root=' + encodeURIComponent(froot) + '&path=' + encodeURIComponent(f))).json();
        $('ftext').value = c.content || '';
      } catch (e) { $('ftext').value = '(unreadable: ' + e.message + ')'; }
    };
    box.appendChild(d);
  });
};
$('fsave').onclick = async () => {
  const tok = await requestApproval(`write file ${fpath}`);
  if (!tok) return;
  await fetch('/api/workspace/write', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ root: froot, path: fpath, content: $('ftext').value, token: tok })
  });
  act.textContent = 'Saved ' + fpath;
};
$('fdel').onclick = async () => {
  const tok = await requestApproval(`DELETE file ${fpath} (sensitive)`);
  if (!tok) return;
  await fetch('/api/workspace/delete', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ root: froot, path: fpath, content: '', token: tok })
  });
  $('fview').classList.add('hidden'); $('ftree').click();
};
// undo checkpoints: every approved save/delete is snapshotted server-side
async function refreshCheckpoints() {
  const box = $('cp-list');
  if (!box) return;
  try {
    const r = await fetch('/api/checkpoints?limit=15');
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || r.status);
    const list = d.checkpoints || [];
    box.innerHTML = '';
    if (!list.length) { box.textContent = 'No checkpoints yet.'; return; }
    list.forEach(c => {
      const row = document.createElement('div');
      const when = c.ts ? new Date(c.ts * 1000).toLocaleTimeString() : '';
      const verb = c.action === 'delete' ? 'deleted' : (c.existed ? 'changed' : 'created');
      let note = '';
      if (c.undone) note = ' · undone';
      else if (!c.restorable) note = " · can't restore (" + (c.reason === 'too-large' ? 'too large' : (c.reason || 'unrestorable')) + ')';
      row.textContent = `${when} ${verb} ${c.path}${note}`;
      if (c.undone) row.style.opacity = '0.55';
      box.appendChild(row);
    });
  } catch (e) {
    box.textContent = 'Checkpoints: ' + (e.message || e);
  }
}
async function undoLastChange() {
  const tok = await requestApproval('undo the last file change');
  if (!tok) return null;
  const r = await fetch('/api/checkpoints/undo', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: tok })
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    act.textContent = 'Undo failed: ' + (d.detail || r.status);
    return { error: d.detail || ('HTTP ' + r.status) };
  }
  let msg = d.message || 'Undone.';
  if (d.skipped) msg += ` (${d.skipped} unrestorable change(s) skipped.)`;
  act.textContent = msg;
  refreshCheckpoints();
  if (fpath && froot && !$('fview').classList.contains('hidden')) {
    try {
      const res = await fetch('/api/workspace/file?root='
        + encodeURIComponent(froot) + '&path=' + encodeURIComponent(fpath));
      if (res.ok) {
        const c = await res.json();
        $('ftext').value = c.content || '';
      } else {
        $('fview').classList.add('hidden');  // undo removed the open file
      }
    } catch (e) { /* tree refresh below still shows the truth */ }
    $('ftree').click();
  }
  return d;
}
$('cp-undo').onclick = async () => { await undoLastChange(); };
// wake word toggle + event
$('wake').onchange = async () => {
  try {
    const res = await fetch('/api/wake', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: $('wake').checked })
    });
    const r = await res.json();
    if (!res.ok) {
      $('wake').checked = false;
      act.textContent = 'Wake word off.';
      addMsg('MITSU', 'Wake word: ' + (r.detail || 'unavailable'));
      return;
    }
    act.textContent = r.listening ? 'Wake word on. Say "Mitsu".' : 'Wake word off.';
    if (!r.listening && $('wake').checked) { $('wake').checked = false; addMsg('MITSU', 'Wake word unavailable: mic missing.'); }
  } catch (e) {
    $('wake').checked = false;
    addMsg('MITSU', 'Wake word failed: ' + (e.message || e));
  }
};
async function loadAuto() {
  const r = await (await fetch('/api/automations')).json();
  $('alist').textContent = r.map(x => `${x.name} [${x.kind}/${x.action}]`).join('\n') || 'none yet';
}
$('aadd').onclick = async () => {
  const kind = $('akind').value, tgt = $('atarget').value.trim();
  let body = { name: $('aname').value || 'reminder', kind: 'interval',
    action: 'notify', payload: { body: $('abody').value || 'Hi!' }, every_sec: 3600 };
  if (kind.startsWith('event-')) {
    const et = kind.slice(6);
    body = { name: $('aname').value || et, kind: 'event', action: 'notify',
      payload: { body: $('abody').value || 'Event fired', event: { type: et,
        task: et === 'task_done' ? tgt : '', path: et === 'file_change' ? tgt : '',
        minutes: 30 } }, every_sec: 3600 };
  }
  await fetch('/api/automations', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body) });
  loadAuto();
};
let allSkills = [];
function paintSkills() {
  const q = ($('skq').value || '').trim().toLowerCase();
  const list = allSkills.filter(s => !q ||
    (s.name + ' ' + (s.summary || s.description || '')).toLowerCase().includes(q));
  $('skcount').textContent = `· ${allSkills.length} loaded (${allSkills.filter(s => s.source === 'opencode').length} from OpenCode)`;
  $('sklist').innerHTML = '';
  list.forEach(s => {
    const l = document.createElement('label'); l.className = 'chk';
    const c = document.createElement('input'); c.type = 'checkbox'; c.checked = s.enabled;
    c.onchange = e => fetch('/api/skills/' + encodeURIComponent(s.name), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: e.target.checked })
    });
    const sp = document.createElement('span');
    const tag = s.source === 'opencode' ? ' · OpenCode' : (s.source === 'user' ? ' · yours' : (s.source === 'plugin' ? ' · plugin' : ' · built-in'));
    sp.textContent = ` ${s.name} — ${s.summary || s.description || ''}${tag}`;
    l.append(c, sp);
    $('sklist').appendChild(l);
  });
  if (!list.length) $('sklist').textContent = 'No skill matches that search.';
}
async function loadSkills() {
  const r = await (await fetch('/api/skills')).json();
  allSkills = Array.isArray(r) ? r : [];
  paintSkills();
}

/* ---------- MCP servers + plugins (approval-gated) ---------- */
function mcpOut(text, isErr) {
  const out = $('mcp-out');
  if (!out) return;
  out.classList.remove('hidden');
  out.textContent = text || '';
  out.style.borderColor = isErr ? '#b45454' : '';
}
function plgOut(text, isErr) {
  const out = $('plg-out');
  if (!out) return;
  out.classList.remove('hidden');
  out.textContent = text || '';
  out.style.borderColor = isErr ? '#b45454' : '';
}
async function mcpErr(r) {
  const d = await r.json().catch(() => ({}));
  return ciErrText(d, r.status);
}
function mcpSmallBtn(label, title, fn) {
  const b = document.createElement('button');
  b.type = 'button'; b.textContent = label; b.title = title || label;
  b.style.padding = '5px 8px'; b.style.fontSize = '11px';
  b.onclick = fn;
  return b;
}
async function loadMcp() {
  const box = $('mcp-list'); if (!box) return;
  let d;
  try {
    const r = await fetch('/api/mcp/servers');
    d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
  } catch (e) {
    box.textContent = 'Could not load MCP servers: ' + (e.message || e);
    return;
  }
  const servers = d.servers || [];
  if ($('mcpcnt')) $('mcpcnt').textContent = `· ${servers.length}`;
  box.innerHTML = '';
  if (!servers.length) {
    box.textContent = 'No MCP servers yet. Add a stdio or HTTP server below.';
    return;
  }
  servers.forEach(s => {
    const row = document.createElement('div');
    row.className = 'meta';
    const lab = document.createElement('label');
    lab.className = 'chk';
    lab.title = s.source === 'user' ? 'Enable or disable this server' : `Provided by ${s.source}`;
    const sp = document.createElement('span');
    const target = s.transport === 'http' ? (s.url || '') :
      ((s.command || '') + (s.args && s.args.length ? ' ' + s.args.join(' ') : ''));
    let line = ` ${s.name} · ${s.transport} · ${s.source}${s.connected ? ' · connected' : ''}`;
    if (target) line += `\n   ${target}`;
    if (s.env_count) line += `\n   env: ${s.env_keys.join(', ') || s.env_count + ' secret(s)'}`;
    if (s.header_count) line += `\n   headers: ${s.header_keys.join(', ') || s.header_count + ' secret(s)'}`;
    sp.textContent = line;
    if (s.source === 'user') {
      const cb = document.createElement('input');
      cb.type = 'checkbox'; cb.checked = !!s.enabled;
      cb.onchange = async () => {
        const r = await fetch('/api/mcp/servers/' + encodeURIComponent(s.name) + '/toggle', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: cb.checked })
        });
        if (!r.ok) mcpOut('Toggle failed: ' + await mcpErr(r), true);
        loadMcp();
      };
      lab.append(cb, sp);
    } else {
      lab.append(sp);
    }
    row.appendChild(lab);
    const btns = document.createElement('div');
    btns.className = 'row3';
    btns.appendChild(mcpSmallBtn('Tools', 'Connect and list this server\'s tools', () => mcpTest(s.name)));
    if (s.source === 'user') {
      btns.appendChild(mcpSmallBtn('Remove', 'Remove this server', async () => {
        const token = await requestApproval(`remove MCP server "${s.name}"`);
        if (!token) return;
        const r = await fetch('/api/mcp/servers/' + encodeURIComponent(s.name), {
          method: 'DELETE', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token })
        });
        if (!r.ok) mcpOut('Remove failed: ' + await mcpErr(r), true);
        else mcpOut(`Removed MCP server ${s.name}.`);
        loadMcp();
      }));
    }
    row.appendChild(btns);
    box.appendChild(row);
  });
}
async function mcpTest(name) {
  mcpOut('Connecting to ' + name + '…');
  try {
    const r = await fetch('/api/mcp/servers/' + encodeURIComponent(name) + '/tools', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    const tools = d.tools || [];
    loadMcp();
    if (!tools.length) { mcpOut(`${name}: connected; no tools exposed.`); return; }
    const lines = tools.map(t => {
      const schema = t.inputSchema || {};
      const props = schema.properties || {};
      const req = Array.isArray(schema.required) ? schema.required : [];
      const sig = Object.keys(props).map(p => p + (req.includes(p) ? '*' : '')).join(', ');
      const hints = [];
      if (t.readOnlyHint) hints.push('read-only');
      if (t.destructiveHint) hints.push('destructive');
      const desc = (t.description || '').split('\n')[0].slice(0, 160);
      return `• ${t.name}(${sig})${hints.length ? ' [' + hints.join(' | ') + ']' : ''}` + (desc ? ` — ${desc}` : '');
    });
    mcpOut(`${name}: ${tools.length} tool(s)\n` + lines.join('\n'));
  } catch (e) {
    mcpOut(name + ' failed: ' + (e.message || e), true);
  }
}
$('mcp-add').onclick = async e => {
  const btn = e.currentTarget;
  const name = $('mcp-name').value.trim();
  if (!name) { mcpOut('Enter a server name first.', true); return; }
  const transport = $('mcp-transport').value;
  const target = $('mcp-command').value.trim();
  if (!target) {
    mcpOut(transport === 'http' ? 'Enter the MCP server URL.' : 'Enter the server command.', true);
    return;
  }
  const body = { name, transport, timeout: 30 };
  const extra = $('mcp-env').value.trim();
  if (transport === 'stdio') {
    body.command = target;
    const rawArgs = $('mcp-args').value.trim();
    if (rawArgs) {
      try {
        const parsed = JSON.parse(rawArgs);
        body.args = Array.isArray(parsed) ? parsed.map(String) : rawArgs.split(/\s+/);
      } catch (_) { body.args = rawArgs.split(/\s+/).filter(Boolean); }
    }
    if (extra) {
      try { body.env = JSON.parse(extra); }
      catch (err) { mcpOut('Env must be a JSON object, e.g. {"KEY":"value"}.', true); return; }
      if (!body.env || typeof body.env !== 'object' || Array.isArray(body.env)) {
        mcpOut('Env must be a JSON object, e.g. {"KEY":"value"}.', true); return;
      }
    }
  } else {
    body.url = target;
    if (extra) {
      try { body.headers = JSON.parse(extra); }
      catch (err) { mcpOut('Headers must be a JSON object, e.g. {"Authorization":"Bearer …"}.', true); return; }
      if (!body.headers || typeof body.headers !== 'object' || Array.isArray(body.headers)) {
        mcpOut('Headers must be a JSON object.', true); return;
      }
    }
  }
  const token = await requestApproval(`add MCP server "${name}" (${transport})`);
  if (!token) { mcpOut('Cancelled.'); return; }
  body.token = token;
  btn.disabled = true;
  mcpOut('Saving MCP server…');
  try {
    const r = await fetch('/api/mcp/servers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    mcpOut(`Saved MCP server ${d.name} (${d.transport}). Press Tools to connect and list its tools.`);
    $('mcp-name').value = ''; $('mcp-command').value = '';
    $('mcp-args').value = ''; $('mcp-env').value = '';
    $('mcp-call-server').value = d.name;
    loadMcp();
  } catch (err) {
    mcpOut('Add failed: ' + (err.message || err), true);
  } finally {
    btn.disabled = false;
  }
};
$('mcp-call').onclick = async e => {
  const btn = e.currentTarget;
  const server = $('mcp-call-server').value.trim();
  const tool = $('mcp-call-tool').value.trim();
  if (!server || !tool) {
    mcpOut('Enter a server and tool name (press Tools to see them).', true); return;
  }
  let args = {};
  const rawArgs = $('mcp-call-args').value.trim();
  if (rawArgs) {
    try { args = JSON.parse(rawArgs); }
    catch (err) { mcpOut('Tool arguments must be valid JSON, e.g. {"path":"."}.', true); return; }
    if (!args || typeof args !== 'object' || Array.isArray(args)) {
      mcpOut('Tool arguments must be a JSON object.', true); return;
    }
  }
  const preview = JSON.stringify(args);
  const label = `call MCP tool ${server}/${tool} with ${preview.length > 160 ? preview.slice(0, 157) + '…' : preview}`;
  const token = await requestApproval(label);
  if (!token) { mcpOut('Cancelled.'); return; }
  btn.disabled = true;
  mcpOut('Calling ' + server + '/' + tool + '…');
  try {
    const r = await fetch('/api/mcp/call', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ server, tool, arguments: args, token })
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    mcpOut(`[${d.server}/${d.tool}]${d.destructive ? ' (destructive)' : ''}\n` + (d.text || ''),
      d.ok === false);
  } catch (err) {
    mcpOut('Call failed: ' + (err.message || err), true);
  } finally {
    btn.disabled = false;
  }
};
async function loadPlugins() {
  const box = $('plg-list'); if (!box) return;
  let plugins = [];
  try {
    const r = await fetch('/api/plugins');
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    plugins = d.plugins || [];
  } catch (e) {
    box.textContent = 'Could not load plugins: ' + (e.message || e);
    return;
  }
  if ($('plgcnt')) $('plgcnt').textContent = `· ${plugins.length}`;
  box.innerHTML = '';
  if (!plugins.length) {
    box.textContent = 'No plugins installed. Install a plugin folder, .zip or .tar.gz to add skills and MCP servers.';
    return;
  }
  plugins.forEach(p => {
    const row = document.createElement('div');
    row.className = 'meta';
    const lab = document.createElement('label');
    lab.className = 'chk'; lab.title = 'Enable or disable this plugin';
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.checked = !!p.enabled;
    cb.onchange = async () => {
      const r = await fetch('/api/plugins/' + encodeURIComponent(p.name) + '/toggle', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: cb.checked })
      });
      if (!r.ok) plgOut('Toggle failed: ' + await mcpErr(r), true);
      else { loadSkills(); loadMcp(); }
      loadPlugins();
    };
    const sp = document.createElement('span');
    const bits = [];
    if (p.skills && p.skills.length) bits.push('skills: ' + p.skills.join(', '));
    if (p.mcp_servers && p.mcp_servers.length) bits.push('MCP: ' + p.mcp_servers.join(', '));
    sp.textContent = ` ${p.name} v${p.version} · ${p.source}` +
      (p.description ? ` — ${p.description}` : '') +
      (bits.length ? `\n   ${bits.join(' · ')}` : '');
    lab.append(cb, sp);
    row.appendChild(lab);
    if (p.source === 'managed') {
      const btns = document.createElement('div');
      btns.className = 'row3';
      btns.appendChild(mcpSmallBtn('Uninstall', 'Uninstall this plugin', async () => {
        const token = await requestApproval(`uninstall plugin "${p.name}"`);
        if (!token) return;
        const r = await fetch('/api/plugins/' + encodeURIComponent(p.name), {
          method: 'DELETE', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token })
        });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) plgOut('Uninstall failed: ' + ciErrText(d, r.status), true);
        else { plgOut(`Uninstalled plugin ${p.name}.`); loadSkills(); loadMcp(); }
        loadPlugins();
      }));
      row.appendChild(btns);
    }
    box.appendChild(row);
  });
}
$('plg-install').onclick = async e => {
  const btn = e.currentTarget;
  const source = $('plg-src').value.trim();
  if (!source) { plgOut('Enter a plugin folder or archive path first.', true); return; }
  const token = await requestApproval(`install plugin from "${source}"`);
  if (!token) { plgOut('Cancelled.'); return; }
  btn.disabled = true;
  plgOut('Installing plugin…');
  try {
    const r = await fetch('/api/plugins/install', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, token })
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    plgOut(`Installed plugin ${d.name} v${d.version} (${d.skills.length} skill(s), ` +
      `${d.mcp_servers.length} MCP server(s)).`);
    $('plg-src').value = '';
    loadPlugins(); loadSkills(); loadMcp();
  } catch (err) {
    plgOut('Install failed: ' + (err.message || err), true);
  } finally {
    btn.disabled = false;
  }
};
$('skq').addEventListener('input', paintSkills);
$('mgo').onclick = async () => {
  const r = await (await fetch('/api/memory/search?q=' + encodeURIComponent($('mq').value))).json();
  $('mout').textContent = r.map(h => `• ${h.text.slice(0, 120)}`).join('\n') || 'no matches';
};
setInterval(async () => {
  try {
    const p = await (await fetch('/api/companion')).json();
    if (p.enabled || p.task) {
      $('pet').classList.remove('hidden');
      $('pface').textContent = p.face + ' '; $('pmsg').textContent = p.message || p.task || 'idle';
    } else $('pet').classList.add('hidden');
  } catch (e) {}
}, 5000);
$('pet').onclick = async () => {
  await fetch('/api/companion', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ poke: true }) });
};
// custom "mitsu" voiceprint enrollment
async function loadWake() {
  try {
    const t = await (await fetch('/api/wake/templates')).json();
    $('wtstat').textContent = t.ready ? `enrolled ✓ (${t.count} samples)` : `samples: ${t.count}/3`;
  } catch (e) {}
}
$('wenroll').onclick = async () => {
  addMsg('MITSU', 'Say "mitsu" now… (recording 4s)');
  const r = await fetch('/api/wake/enroll', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ seconds: 4 })
  });
  if (r.ok) {
    const t = await r.json();
    addMsg('MITSU', t.ready ? 'Voiceprint ready — "mitsu" wakes me now.' : `Sample ${t.count}/3 saved.`);
  } else {
    addMsg('MITSU', 'Enroll failed: ' + (await r.text()).slice(0, 120));
  }
  loadWake();
};
$('wclear').onclick = async () => {
  await fetch('/api/wake/templates', { method: 'DELETE' });
  loadWake();
};
// ---- one-click setup ----
async function loadSetup() {
  const items = await (await fetch('/api/setup')).json();
  const box = $('slist'); box.innerHTML = '';
  items.forEach(it => {
    const d = document.createElement('div');
    d.textContent = `${it.ok ? '✓' : '○'} ${it.label} [${it.size}]${it.hint ? ' (' + it.hint + ')' : ''}`;
    box.appendChild(d);
  });
  return items;
}
$('setupbtn').onclick = async () => {
  ensureAC();
  finishBoot();
  $('setup').classList.remove('hidden');
  try {
    const os = await (await fetch('/api/setup/os')).json();
    $('sollama').textContent = os.elevate_label || 'OLLAMA ENGINE';
  } catch (e) {}
  await loadSetup();
  $('sout').textContent = '';
};
$('sclose').onclick = () => $('setup').classList.add('hidden');
$('sinstall').onclick = async () => {
  const items = await loadSetup();
  const missing = items.filter(i => !i.ok && i.id !== 'ollama-bin'
    && !i.id.startsWith('ollama-model') && !i.id.startsWith('ollama-vision')).map(i => i.id);
  const noModel = items.some(i => !i.ok && (i.id.startsWith('ollama-model')
    || i.id.startsWith('ollama-vision')));
  if (!missing.length) {
    $('sout').textContent = noModel
      ? 'No model is installed yet. Pull any model you want with ollama pull <model>, then pick it in Settings.'
      : 'Everything already installed ✓';
    return;
  }
  $('sout').textContent = 'Installing… watch Live activity. (Big downloads take a while.)';
  const { task_id } = await (await fetch('/api/setup/install', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids: missing })
  })).json();
  const poll = setInterval(async () => {
    const ts = await (await fetch('/api/tasks')).json();
    const t = ts.find(x => x.id === task_id);
    if (t && (t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled')) {
      clearInterval(poll);
      $('sout').textContent = 'Setup ' + t.status + '. ' + (t.logs.slice(-1)[0] || '');
      loadSetup();
    } else if (t) {
      $('sout').textContent = t.logs.slice(-1)[0] || 'Working…';
    }
  }, 2000);
};
$('sollama').onclick = async () => {
  $('sout').textContent = 'Installing Ollama engine — approve the sudo prompt…';
  try {
    const r = await (await fetch('/api/setup/ollama', { method: 'POST' })).json();
    $('sout').textContent = r.msg || 'Ollama installed ✓';
  } catch (e) {
    $('sout').textContent = 'Ollama install failed/denied. Terminal alternative: curl -fsSL https://ollama.com/install.sh | sh';
  }
  loadSetup();
};
// ---- ollama model shop ----
async function refreshOllama(q = '') {
  const r = await (await fetch('/api/ollama/library?q=' + encodeURIComponent(q))).json();
  const lib = $('olib'); lib.innerHTML = '';
  (r.library || []).slice(0, 20).forEach(m => {
    const d = document.createElement('div');
    d.textContent = `• ${m.name} [${m.size}] — ${m.blurb} `;
    const b = document.createElement('button'); b.className = 'tbtn'; b.textContent = 'PULL';
    b.onclick = async () => {
      const t = await (await fetch('/api/ollama/pull', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: m.name }) })).json();
      addMsg('MITSU', `Pulling ${m.name} (task ${t.task_id}) — progress in Tasks.`);
    };
    d.appendChild(b); lib.appendChild(d);
  });
  const loc = $('olocal'); loc.innerHTML = '<u>Installed:</u><br/>';
  (r.local || []).forEach(m => {
    const d = document.createElement('div');
    d.textContent = `• ${m.name} [${m.size}] `;
    const x = document.createElement('button'); x.className = 'tbtn'; x.textContent = '✕';
    x.onclick = async () => {
      await fetch('/api/ollama/local?name=' + encodeURIComponent(m.name), { method: 'DELETE' });
      refreshOllama($('oq').value);
    };
    d.appendChild(x); loc.appendChild(d);
  });
  if (!(r.local || []).length) loc.innerHTML += 'none — pull one above';
}
$('ogo').onclick = () => refreshOllama($('oq').value);


/* ---------- personal browser dock (shared live viewport) ---------- */
function browserNote(msg, warn) {
  const n = $('browsernote');
  if (!n) return;
  n.textContent = msg || '';
  n.classList.toggle('warn', !!warn);
}
function paintBrowserDock() {
  const dock = $('browserdock'); if (!dock) return;
  dock.classList.toggle('hidden', !browserOpen);
  document.body.classList.toggle('browser-full', browserOpen);
  const btn = $('browser-toggle');
  if (btn) {
    btn.classList.toggle('on', browserOpen);
    btn.setAttribute('aria-pressed', browserOpen ? 'true' : 'false');
  }
  if (browserOpen) startBrowserPoll(); else stopBrowserPoll();
}
function applyBrowserPanel(d) {
  if (!d || typeof d !== 'object') return;
  browserView = d;
  const img = $('browserviewport'), empty = $('browserempty'), stat = $('browserstat');
  const open = !!d.open;
  stat.textContent = open ? 'open' : 'closed';
  stat.className = 'termstat ' + (open ? 'running' : 'exited');
  img.classList.toggle('hidden', !open || !d.image);
  empty.classList.toggle('hidden', open);
  if (open && d.image && img.getAttribute('src') !== d.image) img.src = d.image;
  $('browser-title').textContent = open
    ? `${d.title || d.url || 'Page'} — ${d.url || ''} · ${d.browser || ''}${d.headless ? ' (hidden window)' : ''}`
    : 'Not open yet — press Go or ask Mitsu to open a website.';
  const urlInput = $('browser-url');
  if (open && d.url && document.activeElement !== urlInput) urlInput.value = d.url;
  const dis = !open;
  ['browser-back', 'browser-forward', 'browser-reload', 'browser-focus', 'browser-close']
    .forEach(id => { const b = $(id); if (b) b.disabled = dis; });
}
async function browserCall(path, body) {
  const r = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body || {})
  });
  let d = {};
  try { d = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(d.detail || d.error || ('browser request failed (' + r.status + ')'));
  if (d && d.ok === false) throw new Error(d.error || 'browser action failed');
  return d;
}
async function refreshBrowserPanel() {
  if (browserBusy) return;
  try {
    const d = await browserCall('/api/browser/panel');
    applyBrowserPanel(d);
    if (d && d.error) browserNote(d.error, true);
  } catch (e) {
    browserNote('browser view failed: ' + (e.message || e), true);
  }
}
async function browserAction(path, body, note) {
  if (browserBusy) return null;
  browserBusy = true;
  try {
    const d = await browserCall(path, body);
    applyBrowserPanel(d);
    if (note) browserNote(note);
    else if (d && d.error) browserNote(d.error, true);
    return d;
  } catch (e) {
    browserNote(e.message || String(e), true);
    return null;
  } finally {
    browserBusy = false;
  }
}
function startBrowserPoll() {
  if (browserPollTimer) return;
  browserPollTimer = setInterval(() => {
    if (!browserOpen || browserBusy) return;
    refreshBrowserPanel();
  }, 1800);
}
function stopBrowserPoll() {
  if (browserPollTimer) { clearInterval(browserPollTimer); browserPollTimer = null; }
}
async function showBrowserDock(focusUrl) {
  closeDrawers();
  browserOpen = true;
  paintBrowserDock();
  try {
    const d = await browserCall('/api/browser/panel');
    applyBrowserPanel(d);
    if (d && !d.open && !browserBusy) {
      await browserAction('/api/browser/open', {});
    }
  } catch (e) {
    browserNote('could not open Mitsu\'s browser: ' + (e.message || e), true);
  }
  if (focusUrl !== false) $('browser-url').focus();
}
function hideBrowserDock() {
  browserOpen = false;
  paintBrowserDock();
  const b = $('browser-toggle'); if (b) b.blur();
}
function toggleBrowserDock() { if (browserOpen) hideBrowserDock(); else showBrowserDock(true); }
function browserViewportPoint(ev) {
  const img = $('browserviewport'), wrap = $('browserviewportwrap');
  const vw = browserView && browserView.viewport ? browserView.viewport.width : 0;
  const vh = browserView && browserView.viewport ? browserView.viewport.height : 0;
  if (!vw || !vh || !img.naturalWidth) return null;
  const r = img.getBoundingClientRect();
  if (!r.width || !r.height) return null;
  // object-fit: contain letterboxes the image inside the element; the
  // displayed image rect is centered with the natural aspect ratio.
  const scale = Math.min(r.width / img.naturalWidth, r.height / img.naturalHeight);
  const dw = img.naturalWidth * scale, dh = img.naturalHeight * scale;
  const left = r.left + (r.width - dw) / 2, top = r.top + (r.height - dh) / 2;
  const x = (ev.clientX - left) / dw * vw;
  const y = (ev.clientY - top) / dh * vh;
  if (x < 0 || y < 0 || x > vw || y > vh) return null;
  return { x: Math.round(x), y: Math.round(y) };
}
function wireBrowserDock() {
  const btn = $('browser-toggle');
  if (!btn) return;
  btn.onclick = toggleBrowserDock;
  $('browser-hide').onclick = hideBrowserDock;
  $('browser-back').onclick = () => browserAction('/api/browser/back', {});
  $('browser-forward').onclick = () => browserAction('/api/browser/forward', {});
  $('browser-reload').onclick = () => browserAction('/api/browser/reload', {});
  $('browser-focus').onclick = async () => {
    const d = await browserAction('/api/browser/focus', {});
    if (d && d.headless) browserNote('Mitsu\'s browser lives inside this dock (no separate window). Set MITSU_BROWSER_HEADED=1 to use a visible window instead.');
    else if (d) browserNote('Real browser window brought to the front.');
  };
  const pilotStopBtn = $('pilot-stop');
  if (pilotStopBtn) pilotStopBtn.onclick = async () => {
    try {
      await browserCall('/api/pilot/stop', {});
      browserNote('Pilot stop requested — it halts at the next step.');
    } catch (e) { browserNote('pilot stop failed: ' + (e.message || e), true); }
  };
  $('browser-close').onclick = async () => {
    const d = await browserAction('/api/browser/close', {}, 'Browser closed.');
    if (d) applyBrowserPanel({ ok: true, open: false });
  };
  $('browser-form').onsubmit = async e => {
    e.preventDefault();
    const url = $('browser-url').value.trim();
    await browserAction('/api/browser/open', { url });
    $('browserviewportwrap').focus();
  };
  $('browsertypeform').onsubmit = async e => {
    e.preventDefault();
    const inp = $('browser-type');
    const text = inp.value;
    if (!text) return;
    inp.value = '';
    await browserAction('/api/browser/type', { text, enter: true });
    inp.focus();
  };
  $('browser-key-btn').onclick = async () => {
    const key = $('browser-key').value.trim();
    if (!key) return;
    await browserAction('/api/browser/key', { key: key.split(',')[0].trim() });
  };
  const img = $('browserviewport');
  img.addEventListener('click', ev => {
    const p = browserViewportPoint(ev);
    if (!p) return;
    $('browserviewportwrap').focus();
    if (browserClickTimer) { clearTimeout(browserClickTimer); browserClickTimer = null; return; }
    browserClickTimer = setTimeout(() => {
      browserClickTimer = null;
      browserAction('/api/browser/click', { x: p.x, y: p.y, button: ev.button === 2 ? 'right' : 'left', clicks: 1 });
    }, 230);
  });
  img.addEventListener('dblclick', ev => {
    if (browserClickTimer) { clearTimeout(browserClickTimer); browserClickTimer = null; }
    const p = browserViewportPoint(ev);
    if (p) browserAction('/api/browser/click', { x: p.x, y: p.y, clicks: 2 });
  });
  img.addEventListener('contextmenu', ev => ev.preventDefault());
  const wrap = $('browserviewportwrap');
  wrap.addEventListener('wheel', ev => {
    ev.preventDefault();
    const unit = ev.deltaMode === 1 ? 33 : (ev.deltaMode === 2 ? 400 : 1);
    browserScrollAcc += ev.deltaY * unit;
    if (browserScrollTimer) return;
    browserScrollTimer = setTimeout(() => {
      browserScrollTimer = null;
      const dy = browserScrollAcc; browserScrollAcc = 0;
      if (dy) browserAction('/api/browser/scroll', { delta_x: 0, delta_y: Math.round(dy) });
    }, 180);
  }, { passive: false });
  wrap.addEventListener('keydown', ev => {
    if (!browserOpen || browserBusy) return;
    if (e_isFormTarget(ev)) return;
    const named = {
      Enter: 'Enter', Tab: 'Tab', Escape: 'Escape', Backspace: 'Backspace',
      Delete: 'Delete', ArrowUp: 'ArrowUp', ArrowDown: 'ArrowDown',
      ArrowLeft: 'ArrowLeft', ArrowRight: 'ArrowRight',
      PageUp: 'PageUp', PageDown: 'PageDown', Home: 'Home', End: 'End'
    };
    if (ev.ctrlKey || ev.metaKey) {
      if (ev.key && ev.key.length === 1) {
        ev.preventDefault();
        browserAction('/api/browser/key', { key: `Ctrl+${ev.key.toLowerCase()}` });
      }
      return;
    }
    if (ev.altKey) return; // Alt+B / Alt+T are handled globally
    if (named[ev.key]) {
      ev.preventDefault();
      browserAction('/api/browser/key', { key: named[ev.key] });
    } else if (ev.key && ev.key.length === 1) {
      ev.preventDefault();
      browserAction('/api/browser/type', { text: ev.key });
    }
  });
  function e_isFormTarget(ev) {
    const t = ev.target;
    return t && /INPUT|TEXTAREA|SELECT/.test(t.tagName || '');
  }
  // If Mitsu opened its browser from chat while the dock is closed, pop
  // the dock open so the user sees the same page Mitsu is working in.
  setInterval(async () => {
    if (browserOpen || browserBusy) return;
    try {
      const d = await browserCall('/api/browser/status');
      if (d && d.open) { showBrowserDock(false); }
    } catch (e) {}
  }, 4000);
  // Telemetry card (traces + skill usage + evals), refreshed periodically.
  const loadTelemetry = async () => {
    const el = $('telemetry-out'); if (!el) return;
    try {
      const d = await (await fetch('/api/telemetry')).json();
      const dw = (d.traces || {}).deskwork || {};
      const ev = d.evals || {};
      const recs = (d.recommendations || []).slice(0, 2).join(' ');
      el.textContent = `runs ${dw.runs || 0} · evals ${ev.passed ?? '—'}/${ev.total ?? '—'} passed`
        + (recs ? `\n${recs}` : '');
    } catch (e) { /* server may be starting */ }
  };
  loadTelemetry();
  setInterval(loadTelemetry, 30000);
}

/* ---------- personal terminal sessions (PTY-backed, approval-gated for the agent) ---------- */
let termRevision = 0, termRefreshSeq = 0;

function termNearBottom() {
  const o = $('termout');
  return o.scrollHeight - o.scrollTop - o.clientHeight < 48;
}
function setTermOutput(text, forceBottom) {
  const o = $('termout');
  const follow = forceBottom || termNearBottom();
  termOutput = text == null ? '' : String(text);
  o.textContent = termOutput;
  if (follow) requestAnimationFrame(() => { o.scrollTop = o.scrollHeight; });
}
function setTermEmpty() {
  termOutput = '';
  $('termout').textContent = 'No terminal sessions. Press + New to open one.';
}
function termNote(msg, warn) {
  const n = $('termnote');
  n.textContent = msg || '';
  n.classList.toggle('warn', !!warn);
}
function termUpsert(s) {
  if (!s || !s.id) return;
  const meta = {};
  for (const k of ['id', 'name', 'cwd', 'shell', 'status', 'exit_code', 'created', 'last_active', 'rows', 'cols', 'pid']) {
    if (s[k] !== undefined) meta[k] = s[k];
  }
  const i = termSessions.findIndex(x => x.id === s.id);
  if (i >= 0) termSessions[i] = Object.assign({}, termSessions[i], meta);
  else termSessions.push(meta);
}
function paintTermDock() {
  $('termdock').classList.toggle('hidden', !termOpen);
  const btn = $('terminal-toggle');
  btn.classList.toggle('on', termOpen);
  btn.setAttribute('aria-pressed', termOpen ? 'true' : 'false');
  paintTermView();
  if (!termOpen) disconnectTermWS();
}
function paintTermRail() {
  const n = termSessions.length;
  const running = termSessions.filter(s => s.status === 'running').length;
  $('termrail-info').textContent = n
    ? `${n} session${n === 1 ? '' : 's'} · ${running} running`
    : 'No sessions yet';
  $('termrail-open').textContent = termOpen ? 'Terminal dock is open' : (n ? 'Open Terminal dock' : 'Open a terminal');
}
function paintTermStatus() {
  const st = $('termstatus');
  const s = termSessions.find(x => x.id === termActive);
  if (!s) {
    st.textContent = 'no session';
    st.className = 'termstat';
    termNote(termSessions.length ? 'Select a session or press + New.' : 'Open a session to run commands.');
    return;
  }
  const running = s.status === 'running';
  st.textContent = running ? 'running' : ('exited' + (s.exit_code != null ? ' ' + s.exit_code : ''));
  st.className = 'termstat ' + (running ? 'running' : 'exited');
  const where = [s.shell || 'shell', s.cwd || '', s.id].filter(Boolean).join(' · ');
  termNote(running ? where : `${where} · shell exited${s.exit_code != null ? ' (' + s.exit_code + ')' : ''}`);
}
function renderTermTabs() {
  const box = $('termtabs');
  box.innerHTML = '';
  termSessions.forEach(s => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'termtab ' + (s.status === 'running' ? 'running' : 'exited') + (s.id === termActive ? ' on' : '');
    b.textContent = s.name || s.id;
    b.title = `${s.name || 'Terminal'} · ${s.id} · ${s.cwd || ''} · ${s.status || 'unknown'}`;
    b.setAttribute('role', 'tab');
    b.setAttribute('aria-selected', s.id === termActive ? 'true' : 'false');
    b.onclick = () => { selectTerminal(s.id); $('termin').focus(); };
    box.appendChild(b);
  });
  const active = box.querySelector('.termtab.on');
  if (active && active.scrollIntoView) {
    try { active.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (e) {}
  }
  paintTermRail();
}
function disconnectTermWS() {
  if (termWSRetry) { clearTimeout(termWSRetry); termWSRetry = null; }
  const old = termWS;
  termWS = null;
  termWSId = '';
  if (old) {
    old.onopen = old.onmessage = old.onclose = old.onerror = null;
    try { old.close(); } catch (e) {}
  }
}
function connectTermWS(sid) {
  if (!sid || !termOpen || !window.WebSocket) return;
  if (termWS && termWSId === sid && (termWS.readyState === 0 || termWS.readyState === 1)) return;
  disconnectTermWS();
  const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
  let sock;
  try {
    sock = new WebSocket(proto + location.host + '/ws/terminals/' + encodeURIComponent(sid));
  } catch (e) {
    termNote('terminal stream failed: ' + (e.message || e), true);
    return;
  }
  termWS = sock;
  termWSId = sid;
  sock.onmessage = ev => {
    if (termWS !== sock) return;
    let m;
    try { m = JSON.parse(ev.data); } catch (e) { return; }
    if (!m || typeof m !== 'object') return;
    if (m.type === 'snapshot') {
      if (termActive !== sid) return;
      termWsPainted = Date.now();
      termUpsert(m);
      setTermOutput(m.output || '', true);
      renderTermTabs(); paintTermStatus();
    } else if (m.type === 'output') {
      if (termActive !== sid) return;
      termWsPainted = Date.now();
      setTermOutput(m.output || '');
    } else if (m.type === 'exit') {
      termRevision++;
      termUpsert(m);
      if (termActive === sid) {
        termWsPainted = Date.now();
        setTermOutput(m.output != null ? m.output : termOutput, true);
      }
      renderTermTabs(); paintTermStatus();
    } else if (m.type === 'cleared') {
      if (termActive === sid) { termWsPainted = Date.now(); setTermOutput('', true); }
    } else if (m.type === 'closed') {
      termRevision++;
      termSessions = termSessions.filter(s => s.id !== sid);
      if (termActive === sid) {
        disconnectTermWS();
        termActive = '';
        if (termSessions.length) selectTerminal(termSessions[termSessions.length - 1].id);
        else { renderTermTabs(); paintTermStatus(); setTermEmpty(); }
      } else {
        renderTermTabs(); paintTermStatus();
      }
      refreshTerminals();
    } else if (m.type === 'error') {
      termNote(m.error || 'terminal error', true);
      if (/not found/i.test(m.error || '')) refreshTerminals();
    }
  };
  sock.onclose = () => {
    if (termWS !== sock) return;
    termWS = null; termWSId = '';
    if (!termOpen || termActive !== sid) return;
    termWSRetry = setTimeout(() => {
      termWSRetry = null;
      if (termOpen && termActive === sid) connectTermWS(sid);
    }, 1500);
  };
  sock.onerror = () => {};
}
function selectTerminal(sid) {
  if (!sid) {
    termActive = '';
    disconnectTermWS();
    renderTermTabs(); paintTermStatus();
    if (!termSessions.length) setTermEmpty();
    return;
  }
  const changed = termActive !== sid;
  termActive = sid;
  if (changed) {
    termWsPainted = 0;
    setTermOutput('', true);
  }
  renderTermTabs(); paintTermStatus();
  if (!termOpen) { termOpen = true; paintTermDock(); }
  connectTermWS(sid);
  const started = Date.now();
  fetch('/api/terminals/' + encodeURIComponent(sid))
    .then(r => { if (!r.ok) throw new Error('snapshot failed (' + r.status + ')'); return r.json(); })
    .then(snap => {
      if (termActive !== sid || termWsPainted >= started) return;
      termUpsert(snap);
      setTermOutput(snap.output || '', changed);
      renderTermTabs(); paintTermStatus();
    })
    .catch(err => {
      if (termActive === sid && termWsPainted < started) termNote('could not load terminal: ' + (err.message || err), true);
    });
}
async function createTerminal() {
  if (termCreating) return;
  termCreating = true;
  termNote('opening a terminal session…');
  const started = Date.now();
  try {
    const r = await fetch('/api/terminals', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace: profile.workspace_dir || '' })
    });
    let s = {};
    try { s = await r.json(); } catch (e) {}
    if (!r.ok || !s.id) throw new Error(s.detail || ('could not open terminal (' + r.status + ')'));
    termRevision++;
    termUpsert(s);
    termSeen.add(s.id);
    const switched = termActive !== s.id;
    termActive = s.id;
    termOpen = true;
    if (switched) { termWsPainted = 0; setTermOutput('', true); }
    paintTermDock();
    renderTermTabs(); paintTermStatus();
    connectTermWS(s.id);
    if (switched && termWsPainted < started) setTermOutput(s.output || '', true);
    if (termActive === s.id) $('termin').focus();
  } catch (e) {
    termNote('could not open terminal: ' + (e.message || e), true);
  } finally {
    termCreating = false;
  }
}
async function closeActiveTerminal() {
  const sid = termActive;
  if (!sid) { termNote('No active terminal session to close.', true); return; }
  try {
    const r = await fetch('/api/terminals/' + encodeURIComponent(sid), { method: 'DELETE' });
    if (!r.ok && r.status !== 404) throw new Error('close failed (' + r.status + ')');
  } catch (e) {
    termNote('could not close terminal: ' + (e.message || e), true);
    return;
  }
  termRevision++;
  disconnectTermWS();
  termSessions = termSessions.filter(s => s.id !== sid);
  termActive = '';
  termWsPainted = 0;
  if (termSessions.length) {
    selectTerminal(termSessions[termSessions.length - 1].id);
  } else {
    renderTermTabs(); paintTermStatus(); setTermEmpty();
  }
  refreshTerminals();
}
async function sendTermInput(data) {
  const sid = termActive;
  if (!sid) { termNote('Open a terminal session first.', true); return false; }
  try {
    const r = await fetch('/api/terminals/' + encodeURIComponent(sid) + '/input', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ data })
    });
    if (!r.ok) {
      let detail = 'input failed (' + r.status + ')';
      try { const j = await r.json(); if (j && j.detail) detail = j.detail; } catch (e) {}
      termNote(detail, true);
      return false;
    }
    return true;
  } catch (e) {
    termNote('terminal input failed: ' + (e.message || e), true);
    return false;
  }
}
async function sendTermKey(key) {
  const sid = termActive;
  if (!sid) { termNote('Open a terminal session first.', true); return false; }
  try {
    const r = await fetch('/api/terminals/' + encodeURIComponent(sid) + '/keys', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key })
    });
    if (!r.ok) {
      let detail = 'key failed (' + r.status + ')';
      try { const j = await r.json(); if (j && j.detail) detail = j.detail; } catch (e) {}
      termNote(detail, true);
      return false;
    }
    return true;
  } catch (e) {
    termNote('terminal key failed: ' + (e.message || e), true);
    return false;
  }
}
async function clearActiveTerminal() {
  const sid = termActive;
  if (!sid) return;
  try {
    const r = await fetch('/api/terminals/' + encodeURIComponent(sid) + '/clear', { method: 'POST' });
    if (!r.ok) throw new Error('clear failed (' + r.status + ')');
    if (termActive === sid) setTermOutput('', true);
  } catch (e) {
    termNote(e.message || String(e), true);
  }
}
function showTermDock() {
  closeDrawers();
  termOpen = true;
  paintTermDock();
  if (termView === 'mitsu') {
    renderActivity(); loadActivity();
    $('actout').focus();
    return;
  }
  if (!termSessions.length) {
    if (termBaselineDone) { createTerminal(); return; }
    refreshTerminals().then(() => {
      if (!termOpen) return;
      if (!termSessions.length) createTerminal();
      else if (!termActive) selectTerminal(termSessions[termSessions.length - 1].id);
    });
    return;
  }
  if (!termActive || !termSessions.some(s => s.id === termActive)) {
    selectTerminal(termSessions[termSessions.length - 1].id);
  } else {
    renderTermTabs(); paintTermStatus(); connectTermWS(termActive);
  }
  $('termin').focus();
}
function hideTermDock() {
  termOpen = false;
  paintTermDock();
  paintTermRail();
  $('terminal-toggle').blur();
}
function toggleTermDock() { if (termOpen) hideTermDock(); else showTermDock(); }
async function refreshTerminals() {
  const seq = ++termRefreshSeq;
  const rev = termRevision;
  let data;
  try {
    const r = await fetch('/api/terminals');
    if (!r.ok) throw new Error('terminal list failed (' + r.status + ')');
    data = await r.json();
  } catch (e) {
    if (!termBaselineDone) paintTermRail();
    return;
  }
  if (seq !== termRefreshSeq || rev !== termRevision) return;
  const list = Array.isArray(data.sessions) ? data.sessions.filter(s => s && s.id) : [];
  const fresh = list.filter(s => !termSeen.has(s.id));
  const baseline = termBaselineDone;
  termSessions = list.map(s => {
    const meta = {};
    for (const k of ['id', 'name', 'cwd', 'shell', 'status', 'exit_code', 'created', 'last_active', 'rows', 'cols', 'pid']) {
      if (s[k] !== undefined) meta[k] = s[k];
    }
    return meta;
  });
  list.forEach(s => termSeen.add(s.id));
  termBaselineDone = true;
  const have = new Set(termSessions.map(s => s.id));
  if (termActive && !have.has(termActive)) {
    termActive = '';
    termWsPainted = 0;
    disconnectTermWS();
  }
  if (!termSessions.length) {
    termActive = '';
    renderTermTabs(); paintTermStatus(); setTermEmpty();
    return;
  }
  let autoId = '';
  if (baseline && fresh.length) {
    const newest = fresh[fresh.length - 1];
    autoId = newest.id;
    termActive = autoId;
    termOpen = true;
    termWsPainted = 0;
    paintTermDock();
    closeDrawers();
    setTermOutput('', true);
    connectTermWS(autoId);
    const started = Date.now();
    fetch('/api/terminals/' + encodeURIComponent(autoId))
      .then(r => r.ok ? r.json() : null)
      .then(snap => {
        if (!snap || termActive !== autoId || termWsPainted >= started) return;
        termUpsert(snap);
        setTermOutput(snap.output || '', true);
        renderTermTabs(); paintTermStatus();
      }).catch(() => {});
  }
  renderTermTabs(); paintTermStatus();
  if (termOpen) {
    if (!termActive) selectTerminal(termSessions[termSessions.length - 1].id);
    else if (termActive !== autoId) connectTermWS(termActive);
  }
}

$('terminal-toggle').onclick = toggleTermDock;
wireBrowserDock();
$('term-hide').onclick = hideTermDock;
$('termrail-open').onclick = () => { closeDrawers(); showTermDock(); };
$('term-new').onclick = () => createTerminal();
$('term-kill').onclick = closeActiveTerminal;
$('termclear').onclick = clearActiveTerminal;
$('termctrlc').onclick = () => { if (termActive) sendTermKey('ctrl+c'); $('termin').focus(); };
$('termout').onclick = () => {
  const sel = window.getSelection ? window.getSelection().toString() : '';
  if (!sel && termActive) $('termin').focus();
};
$('termform').onsubmit = async e => {
  e.preventDefault();
  const sid = termActive;
  if (!sid) { termNote('Press + New to open a terminal session first.', true); return; }
  const s = termSessions.find(x => x.id === sid);
  if (s && s.status !== 'running') {
    termNote('This shell has exited — press + New for another session.', true);
    return;
  }
  const inp = $('termin');
  const line = inp.value;
  inp.value = '';
  if (line.trim()) {
    termHistory.push(line);
    if (termHistory.length > 100) termHistory.shift();
  }
  termHistIdx = termHistory.length;
  const eol = /Windows/i.test(navigator.userAgent || '') ? '\r\n' : '\r';
  await sendTermInput(line + eol);
  if (termActive === sid) inp.focus();
};
$('termin').addEventListener('keydown', e => {
  const inp = $('termin');
  if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (!termHistory.length) return;
    termHistIdx = termHistIdx > 0 ? termHistIdx - 1 : termHistory.length - 1;
    inp.value = termHistory[termHistIdx] || '';
    try { const n = inp.value.length; inp.setSelectionRange(n, n); } catch (err) {}
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (termHistIdx < termHistory.length - 1) {
      termHistIdx++;
      inp.value = termHistory[termHistIdx] || '';
    } else {
      termHistIdx = termHistory.length;
      inp.value = '';
    }
    try { const n = inp.value.length; inp.setSelectionRange(n, n); } catch (err) {}
  } else if (e.ctrlKey && !e.altKey && (e.key === 'c' || e.key === 'C') &&
             inp.selectionStart === inp.selectionEnd) {
    e.preventDefault();
    if (termActive) sendTermKey('ctrl+c');
  }
});
$('termin').addEventListener('input', () => { termHistIdx = termHistory.length; });


/* ---------- code intelligence (language servers) ---------- */
let ciServers = [];
function ciErrText(data, status) {
  const d = data && data.detail;
  if (typeof d === 'string') return d;
  if (d) return JSON.stringify(d);
  return 'HTTP ' + status;
}
async function loadCiServers() {
  const box = $('ci-srv'); if (!box) return;
  try {
    const r = await fetch('/api/codeintel/servers');
    const d = await r.json();
    ciServers = d.servers || [];
    box.innerHTML = '';
    const avail = ciServers.filter(s => s.available);
    const head = document.createElement('div');
    head.textContent = avail.length
      ? 'Language servers: ' + avail.map(s => {
          const cmd = (s.command || '').split(/\s+/)[0].split('/').pop();
          return s.label + ' (' + cmd + (s.source === 'managed' ? ', Mitsu-installed' : '') + ')';
        }).join(' · ')
      : 'No language servers installed yet.';
    box.appendChild(head);
    ciServers.filter(s => !s.available).forEach(s => {
      const row = document.createElement('div');
      row.className = 'ci-srvrow';
      const lbl = document.createElement('span');
      lbl.textContent = s.label + ' — not installed'
        + (s.auto_installable ? ` · can auto-install via ${s.install_via || 'assistant'}`
                              : ' · ' + (s.install || ''));
      row.appendChild(lbl);
      if (s.auto_installable) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'ci-install';
        btn.textContent = 'Install';
        btn.onclick = async () => {
          const tok = await requestApproval(
            `install the ${s.label} language server (downloads third-party code into Mitsu's data folder)`);
          if (!tok) return;
          btn.disabled = true;
          btn.textContent = 'Installing…';
          try {
            const rr = await fetch('/api/codeintel/install', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ key: s.key, token: tok })
            });
            const dd = await rr.json().catch(() => ({}));
            if (!rr.ok) throw new Error(dd.detail || rr.status);
            await loadCiServers();
          } catch (e) {
            btn.disabled = false;
            btn.textContent = 'Install';
            const out = $('ci-out');
            if (out) {
              out.classList.remove('hidden');
              out.textContent = 'Install failed: ' + (e.message || e);
            }
          }
        };
        row.appendChild(btn);
      }
      box.appendChild(row);
    });
  } catch (e) {
    box.textContent = 'Could not check language servers: ' + (e.message || e);
  }
}
function ciBaseBody() {
  const file = $('ci-file').value.trim();
  if (!file) throw new Error('Enter a source file path first.');
  return { path: file, root: $('ci-root').value.trim() };
}
function ciPosBody() {
  const line = parseInt($('ci-line').value, 10);
  const ch = parseInt($('ci-char').value, 10);
  if (!Number.isFinite(line) || line < 1 || !Number.isFinite(ch) || ch < 1) {
    throw new Error('Enter 1-based line and column numbers.');
  }
  return { line, character: ch };
}
function ciLocText(loc) {
  const r = (loc && loc.range) || {};
  const st = r.start || {};
  const where = (loc && (loc.relative || loc.path || loc.uri)) || '?';
  return where + (st.line ? ':' + st.line + ':' + st.character : '');
}
function formatCi(kind, d) {
  if (kind === 'diagnostics') {
    const items = d.diagnostics || [];
    const where = d.relative || d.path || '';
    let head = where + ' · ' + d.server + ' · ' + (d.errors || 0) + ' error(s), ' +
      (d.warnings || 0) + ' warning(s), ' + (d.count || 0) + ' total';
    if (!d.received) head += '\n(no diagnostics published before the wait ended)';
    const rows = items.map(x => {
      const st = ((x.range || {}).start) || {};
      const tag = x.source ? ' [' + x.source + (x.code ? ' ' + x.code : '') + ']' : '';
      return where + ':' + (st.line || '?') + ':' + (st.character || '?') + ': ' +
        x.severity_name + ': ' + x.message + tag;
    });
    return head + (rows.length ? '\n' + rows.join('\n') : '\nNo diagnostics reported.');
  }
  if (kind === 'symbols') {
    const syms = d.symbols || [];
    if (!syms.length) return d.server + ': no symbols' + (d.error ? ' — ' + d.error : '.');
    const scope = d.query ? ' matching "' + d.query + '"' : '';
    const rows = syms.slice(0, 150).map(s => {
      const st = ((s.range || {}).start) || {};
      const where = (s.relative || d.relative || d.path || '');
      const pos = st.line ? where + ':' + st.line : where;
      return '  ' + pos + ': ' + s.kind_name + ' ' + s.name +
        (s.container ? ' in ' + s.container : '') +
        (s.detail ? ' — ' + String(s.detail).slice(0, 100) : '');
    });
    return d.server + ' · ' + syms.length + ' symbol(s)' + scope + '\n' + rows.join('\n');
  }
  if (kind === 'definition' || kind === 'references') {
    const locs = d.locations || [];
    return d.server + ' · ' + locs.length + ' location(s)\n' +
      (locs.length ? locs.map(l => '  ' + ciLocText(l)).join('\n') : '  (none)');
  }
  if (kind === 'hover') return d.server + ' · ' + (d.relative || d.path) + '\n' + (d.text || '(no hover information)');
  if (kind === 'completion') {
    const items = d.items || [];
    return d.server + ' · ' + items.length + ' completion(s)\n' +
      (items.length ? items.map(i => '  ' + i.label + (i.kind ? ' [' + i.kind + ']' : '') +
        (i.detail ? ' — ' + i.detail : '')).join('\n') : '  (none)');
  }
  if (kind === 'rename') {
    const app = d.applied || [];
    const head = 'Renamed to ' + d.new_name + ' using ' + d.server + ': ' +
      (d.edits || 0) + ' edit(s) in ' + (d.files || 0) + ' file(s)';
    return head + (app.length ? '\n' + app.map(x => '  ' + x.relative + ' (' + x.edits + ')').join('\n') : '');
  }
  return JSON.stringify(d);
}
async function ciCall(kind, extra, button) {
  const out = $('ci-out');
  out.classList.remove('hidden');
  let body;
  try { body = Object.assign(ciBaseBody(), extra || {}); }
  catch (e) { out.textContent = e.message; return null; }
  if (button) button.disabled = true;
  out.textContent = 'Querying language server…';
  try {
    const r = await fetch('/api/codeintel/' + kind, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    out.textContent = formatCi(kind, d);
    return d;
  } catch (e) {
    out.textContent = kind + ' failed: ' + (e.message || e);
    return null;
  } finally {
    if (button) button.disabled = false;
  }
}
$('ci-diag').onclick = e => ciCall('diagnostics', {}, e.currentTarget);
$('ci-symbols').onclick = e => ciCall('symbols', {}, e.currentTarget);
$('ci-def').onclick = e => {
  let pos; try { pos = ciPosBody(); } catch (err) { $('ci-out').classList.remove('hidden'); $('ci-out').textContent = err.message; return; }
  ciCall('definition', pos, e.currentTarget);
};
$('ci-refs').onclick = e => {
  let pos; try { pos = ciPosBody(); } catch (err) { $('ci-out').classList.remove('hidden'); $('ci-out').textContent = err.message; return; }
  ciCall('references', pos, e.currentTarget);
};
$('ci-hover').onclick = e => {
  let pos; try { pos = ciPosBody(); } catch (err) { $('ci-out').classList.remove('hidden'); $('ci-out').textContent = err.message; return; }
  ciCall('hover', pos, e.currentTarget);
};
$('ci-complete').onclick = e => {
  let pos; try { pos = ciPosBody(); } catch (err) { $('ci-out').classList.remove('hidden'); $('ci-out').textContent = err.message; return; }
  ciCall('completion', pos, e.currentTarget);
};
$('ci-find').onclick = e => ciCall('symbols', {
  query: $('ci-query').value.trim(), scope: 'workspace'
}, e.currentTarget);
$('ci-rename').onclick = async e => {
  const btn = e.currentTarget, out = $('ci-out');
  out.classList.remove('hidden');
  let base, pos;
  try { base = ciBaseBody(); pos = ciPosBody(); }
  catch (err) { out.textContent = err.message; return; }
  const newName = $('ci-name').value.trim();
  if (!newName) { out.textContent = 'Enter a new symbol name.'; return; }
  const label = 'rename symbol in ' + base.path + ' to "' + newName + '"';
  const token = await requestApproval(label);
  if (!token) { out.textContent = 'Rename cancelled.'; return; }
  await ciCall('rename', Object.assign({}, base, pos, { new_name: newName, token }), btn);
};

/* ---------- deep git workflows (approval-gated mutations) ---------- */
let gitLast = null;
function gitCwd() {
  return $('git-cwd').value.trim() || profile.workspace_dir || '~';
}
function formatGitStatus(d) {
  const lines = [];
  const br = d.branch || '(detached HEAD)';
  let head = 'branch ' + br;
  if (d.upstream) head += ' → ' + d.upstream + ' (+' + (d.ahead || 0) + '/-' + (d.behind || 0) + ')';
  lines.push(head);
  if (d.head) lines.push('last: ' + d.head.short + ' ' + d.head.subject + ' — ' + d.head.author);
  if (d.clean) lines.push('working tree clean');
  [['staged', 'staged'], ['unstaged', 'unstaged'], ['conflicted', 'conflicted']].forEach(pair => {
    const arr = d[pair[0]] || [];
    if (!arr.length) return;
    lines.push(pair[1] + ' (' + arr.length + '):');
    arr.slice(0, 25).forEach(x => lines.push('  ' + x.status + ' ' + x.path + (x.orig_path ? ' (from ' + x.orig_path + ')' : '')));
    if (arr.length > 25) lines.push('  … ' + (arr.length - 25) + ' more');
  });
  const unt = d.untracked || [];
  if (unt.length) {
    lines.push('untracked (' + unt.length + '):');
    unt.slice(0, 25).forEach(p => lines.push('  ? ' + p));
    if (unt.length > 25) lines.push('  … ' + (unt.length - 25) + ' more');
  }
  if ((d.stashes || []).length) lines.push('stashes: ' + d.stashes.length);
  return lines.join('\n');
}
function showGitOut(text) {
  const out = $('git-out');
  const dv = $('git-diffview');
  if (dv) dv.classList.add('hidden');
  out.classList.remove('hidden');
  out.textContent = text || '';
}
/* ---- structured diff review ---- */
let gitDiffFilter = '';
function parseDiffText(text, files) {
  const segs = [];
  let cur = null;
  (text || '').split('\n').forEach(ln => {
    if (ln.startsWith('diff --git ')) {
      cur = { header: ln, lines: [] };
      segs.push(cur);
    } else if (cur) {
      cur.lines.push(ln);
    }
  });
  const byPath = {};
  (files || []).forEach(f => { byPath[f.path] = f; });
  segs.forEach((s, idx) => {
    const m = s.header.match(/^diff --git a\/(.*) b\/(.*)$/);
    const guess = m ? m[2] : '';
    const meta = byPath[guess] || (files || [])[idx] || null;
    s.path = meta ? meta.path : guess;
    s.meta = meta;
  });
  return segs;
}
function renderGitDiff(d) {
  gitDiffFilter = '';
  const view = $('git-diffview');
  $('git-out').classList.add('hidden');
  view.classList.remove('hidden');
  const segs = parseDiffText(d.text || '', d.files || []);
  renderGitDiffChips(d, segs);
  renderGitDiffBody(d, segs);
}
function renderGitDiffChips(d, segs) {
  const box = $('git-difffiles');
  box.innerHTML = '';
  const mk = (build, active, onclick) => {
    const b = document.createElement('button');
    b.type = 'button';
    if (active) b.className = 'on';
    build(b);
    b.onclick = onclick;
    box.appendChild(b);
  };
  mk(b => { b.textContent = `All files (${segs.length})`; }, !gitDiffFilter,
    () => { gitDiffFilter = ''; renderGitDiffChips(d, segs); renderGitDiffBody(d, segs); });
  segs.forEach(s => {
    mk(b => {
      b.appendChild(document.createTextNode(s.path + ' '));
      const m = s.meta;
      if (m && !m.binary) {
        const a = document.createElement('span');
        a.className = 'da'; a.textContent = '+' + (m.adds || 0);
        const del = document.createElement('span');
        del.className = 'dd2'; del.textContent = ' −' + (m.dels || 0);
        b.append(a, ' ', del);
      } else if (m && m.binary) {
        b.appendChild(document.createTextNode('binary'));
      }
    }, gitDiffFilter === s.path,
      () => { gitDiffFilter = s.path; renderGitDiffChips(d, segs); renderGitDiffBody(d, segs); });
  });
}
function renderGitDiffBody(d, segs) {
  const body = $('git-diffbody');
  body.innerHTML = '';
  const row = (o, n, txt, cls) => {
    const r = document.createElement('div');
    r.className = 'dl-row' + (cls ? ' ' + cls : '');
    const no = document.createElement('span');
    no.className = 'dl-no';
    no.textContent = (o ? o + ' ' : '    ') + (n || '');
    const t = document.createElement('span');
    t.className = 'dl-txt';
    t.textContent = txt;
    r.append(no, t);
    body.appendChild(r);
  };
  if (d.truncated) row('', '', '… diff truncated — narrow it with Staged or a path filter …', 'dl-hunk');
  if (d.empty || !segs.length) { row('', '', '(no diff)', 'dl-hunk'); return; }
  const show = gitDiffFilter ? segs.filter(s => s.path === gitDiffFilter) : segs;
  show.forEach(s => {
    const head = document.createElement('div');
    head.className = 'dl-head';
    const m = s.meta;
    head.textContent = s.path
      + (m && m.old_path ? `  (renamed from ${m.old_path})` : '')
      + (m ? (m.binary ? '  · binary' : `  +${m.adds || 0} −${m.dels || 0}`) : '');
    body.appendChild(head);
    let oldNo = 0, newNo = 0, inHunk = false;
    s.lines.forEach(ln => {
      if (ln.startsWith('@@')) {
        const mm = ln.match(/@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
        if (mm) { oldNo = +mm[1]; newNo = +mm[2]; inHunk = true; }
        row('', '', ln, 'dl-hunk');
        return;
      }
      if (!inHunk) {
        if (ln.startsWith('Binary files')) row('', '', ln, 'dl-hunk');
        return;
      }
      const sign = ln[0];
      if (sign === '+') row('', newNo++, ln, 'dl-add');
      else if (sign === '-') row(oldNo++, '', ln, 'dl-del');
      else if (sign === '\\') row('', '', ln, 'dl-hunk');
      else row(oldNo++, newNo++, ln, '');
    });
  });
}
async function refreshGit(quiet) {
  const box = $('git-status');
  try {
    const r = await fetch('/api/git/status?cwd=' + encodeURIComponent(gitCwd()));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    gitLast = d;
    box.textContent = formatGitStatus(d);
    refreshWorktrees();
    if (!quiet) $('git-note').textContent = '';
  } catch (e) {
    if (quiet) { box.textContent = 'No git repository loaded. Set a folder and press Status.'; return; }
    box.textContent = 'Git: ' + (e.message || e);
  }
}
async function gitRead(path, params, button, format) {
  if (button) button.disabled = true;
  const q = new URLSearchParams(Object.assign({ cwd: gitCwd() }, params || {}));
  try {
    const r = await fetch('/api/git/' + path + '?' + q.toString());
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    const txt = format(d);
    if (txt !== null && txt !== undefined) showGitOut(txt);
  } catch (e) {
    showGitOut(path + ' failed: ' + (e.message || e));
  } finally {
    if (button) button.disabled = false;
  }
}
async function gitMutation(label, path, payload, button) {
  const cwd = gitCwd();
  const token = await requestApproval(label + ' in ' + cwd);
  if (!token) { $('git-note').textContent = 'Cancelled.'; return null; }
  if (button) button.disabled = true;
  try {
    const r = await fetch('/api/git/' + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ cwd }, payload || {}, { token }))
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    $('git-note').textContent = d.message || 'Done.';
    if (d.status) {
      gitLast = d.status;
      $('git-status').textContent = formatGitStatus(d.status);
    }
    if (d.output) showGitOut(d.output.slice(-4000));
    else if (d.url) showGitOut(d.url);
    return d;
  } catch (e) {
    $('git-note').textContent = label + ' failed: ' + (e.message || e);
    return null;
  } finally {
    if (button) button.disabled = false;
  }
}
/* ---------- worktrees: isolated checkouts beside the repo ---------- */
async function refreshWorktrees() {
  const box = $('git-worktrees');
  if (!box) return;
  try {
    const r = await fetch('/api/git/worktrees?cwd=' + encodeURIComponent(gitCwd()));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(ciErrText(d, r.status));
    renderWorktrees(d.worktrees || []);
  } catch (e) {
    box.textContent = 'Worktrees: ' + (e.message || e);
  }
}
let worktreesCache = [];
function renderWorktrees(list) {
  const box = $('git-worktrees');
  if (!box) return;
  worktreesCache = list || [];
  box.innerHTML = '';
  if (!list.length) { box.textContent = 'No worktrees.'; return; }
  list.forEach(w => {
    const row = document.createElement('div');
    row.className = 'wtrow' + (w.current ? ' on' : '');
    const path = document.createElement('span');
    path.className = 'wpath';
    path.textContent = w.path;
    path.title = w.path;
    const meta = document.createElement('span');
    meta.className = 'wmeta';
    meta.textContent = [w.branch || '(detached)',
      w.main ? 'main checkout' : (w.managed ? 'managed' : 'linked'),
      w.prunable ? 'prunable' : ''].filter(Boolean).join(' · ');
    row.append(path, meta);
    if (!w.main) {
      const use = document.createElement('button');
      use.type = 'button';
      use.textContent = w.current ? 'In use' : 'Use';
      use.disabled = !!w.current;
      use.onclick = () => useWorktree(w.path);
      const rem = document.createElement('button');
      rem.type = 'button';
      rem.textContent = 'Remove';
      rem.onclick = e => removeWorktree(w.path, e.currentTarget);
      row.append(use, rem);
    }
    box.appendChild(row);
  });
}
function applySessionWorkspace(sess) {
  if (!sess || !sess.workspace_dir) return;
  const ws = sess.workspace_dir;
  if ($('git-cwd')) $('git-cwd').value = ws;
  if ($('froot')) $('froot').value = ws;
  if ($('ci-root')) $('ci-root').value = ws;
  refreshProjectConfig();
}
function useWorktree(path) {
  if (!path) return;
  applySessionWorkspace({ workspace_dir: path });
  if (activeSessionId) {
    fetch(`/api/sessions/${encodeURIComponent(activeSessionId)}/workspace`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace_dir: path })
    }).then(() => loadSessions(false)).catch(() => {});
  }
  refreshGit(true);
  refreshWorktrees();
  const ft = $('ftree');
  if (ft) ft.click();
  $('git-note').textContent = 'Workspace → ' + path;
}
async function removeWorktree(path, btn) {
  const force = $('git-wt-force') && $('git-wt-force').checked;
  const wasCurrent = gitCwd() === path;
  const label = (force ? 'force-remove' : 'remove') + ' worktree ' + path;
  const d = await gitMutation(label, 'worktrees/remove', { path, force }, btn);
  if (d) {
    if (wasCurrent) {
      // The panel pointed at the folder just deleted: fall back to main.
      const main = worktreesCache.find(w => w.main);
      if (main) $('git-cwd').value = main.path;
      refreshGit(true);
    }
    refreshWorktrees();
  }
}
$('git-wt-create').onclick = async e => {
  const name = $('git-wt-name').value.trim();
  if (!name) { $('git-note').textContent = 'Type a worktree name first.'; return; }
  const d = await gitMutation('create worktree ' + name, 'worktrees',
    { name, branch: name, session_id: activeSessionId || '' }, e.currentTarget);
  if (d && d.worktree) {
    $('git-wt-name').value = '';
    refreshWorktrees();
    useWorktree(d.worktree.path);
  }
};
$('git-wt-prune').onclick = e =>
  gitMutation('prune stale worktrees', 'worktrees/prune', {}, e.currentTarget)
    .then(d => { if (d) refreshWorktrees(); });

$('git-refresh').onclick = async e => {
  const btn = e.currentTarget;
  btn.disabled = true;
  await refreshGit(false);
  btn.disabled = false;
};
$('git-diff-btn').onclick = e => gitRead('diff', { staged: $('git-staged').checked ? 'true' : 'false' },
  e.currentTarget, d => { renderGitDiff(d); return null; });
$('git-log-btn').onclick = e => gitRead('log', { limit: '15' }, e.currentTarget,
  d => (d.commits || []).length
    ? d.commits.map(c => c.short + ' ' + c.date.slice(0, 10) + ' ' + c.author + ': ' + c.subject + (c.refs ? ' (' + c.refs + ')' : '')).join('\n')
    : 'No commits yet.');
$('git-stage').onclick = e => gitMutation('stage all changes', 'stage', { all: true }, e.currentTarget);
$('git-commit').onclick = e => {
  const msg = $('git-msg').value.trim();
  if (!msg) { $('git-note').textContent = 'Type a commit message first.'; return; }
  gitMutation('commit: ' + msg.split('\n')[0].slice(0, 80), 'commit', { message: msg }, e.currentTarget)
    .then(d => { if (d) $('git-msg').value = ''; });
};
$('git-branch-btn').onclick = e => {
  const name = $('git-branch-name').value.trim();
  if (!name) { $('git-note').textContent = 'Type a branch name first.'; return; }
  gitMutation('create branch ' + name, 'branch', { name, checkout: true }, e.currentTarget)
    .then(d => { if (d) $('git-branch-name').value = ''; });
};
$('git-push').onclick = e => gitMutation('push to remote', 'push', {
  remote: 'origin',
  branch: $('git-branch-name').value.trim(),
  set_upstream: $('git-upstream').checked
}, e.currentTarget);
$('git-stash').onclick = e => gitMutation('stash local changes', 'stash', { action: 'push' }, e.currentTarget);
$('git-pop').onclick = e => gitMutation('pop latest stash', 'stash', { action: 'pop', index: 0 }, e.currentTarget);
$('git-prs').onclick = e => gitRead('prs', { state: 'open', limit: '10' }, e.currentTarget,
  d => (d.prs || []).length
    ? d.prs.map(p => '#' + p.number + ' [' + p.state + '] ' + p.title + ' (' + p.head + ' → ' + p.base + ') ' + p.url).join('\n')
    : 'No open pull requests.');
$('git-pr').onclick = e => {
  const title = $('git-pr-title').value.trim();
  if (!title) { $('git-note').textContent = 'Type a PR title first.'; return; }
  gitMutation('open pull request: ' + title.slice(0, 80), 'pr', {
    title, body: $('git-pr-body').value
  }, e.currentTarget).then(d => {
    if (d) { $('git-pr-title').value = ''; $('git-pr-body').value = ''; }
  });
};

/* ================= v1.0.58: looks, settings tabs, memory, context, activity ================= */
const ACCENTS = {
  blue:    { label: 'Blue',    dark: ['#4c9aff', '#7db9ff', '76,154,255'],  paper: ['#2563eb', '#1d4ed8', '37,99,235'] },
  sky:     { label: 'Sky',     dark: ['#38bdf8', '#7dd3fc', '56,189,248'],  paper: ['#0284c7', '#0369a1', '2,132,199'] },
  indigo:  { label: 'Indigo',  dark: ['#818cf8', '#a5b4fc', '129,140,248'], paper: ['#4f46e5', '#4338ca', '79,70,229'] },
  violet:  { label: 'Violet',  dark: ['#a78bfa', '#c4b5fd', '167,139,250'], paper: ['#7c3aed', '#6d28d9', '124,58,237'] },
  emerald: { label: 'Emerald', dark: ['#34d399', '#6ee7b7', '52,211,153'],  paper: ['#059669', '#047857', '5,150,105'] },
  rose:    { label: 'Rose',    dark: ['#fb7185', '#fda4af', '251,113,133'], paper: ['#e11d48', '#be123c', '225,29,72'] },
};
const LANGUAGES = [
  { v: 'en', label: 'English (US)' }, { v: 'en-GB', label: 'English (UK)' },
  { v: 'es', label: 'Español' }, { v: 'fr', label: 'Français' },
  { v: 'de', label: 'Deutsch' }, { v: 'hi', label: 'हिन्दी' },
  { v: 'ja', label: '日本語' }, { v: 'zh', label: '中文' },
  { v: 'pt', label: 'Português' }, { v: 'ar', label: 'العربية' },
  { v: 'ru', label: 'Русский' }, { v: 'ko', label: '한국어' },
];

function showToast(msg, kind) {
  const el = $('toast'); if (!el) return;
  el.textContent = msg;
  el.className = 'toast' + (kind ? ' ' + kind : '');
  el.classList.remove('hidden');
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), kind === 'err' ? 4200 : 2600);
}

/* ---- profile look & feel ---- */
function applyAccent(name) {
  const key = ACCENTS[name] ? name : 'blue';
  const pal = ACCENTS[key][document.body.classList.contains('paper') ? 'paper' : 'dark'];
  const st = document.body.style;
  st.setProperty('--accent', pal[0]);
  st.setProperty('--accent2', pal[1]);
  st.setProperty('--accent-rgb', pal[2]);
  paintAccentPreview();
}
function paintAccentPreview() {
  const label = $('c-accent-label');
  if (label) label.textContent = (ACCENTS[profile.accent] || ACCENTS.blue).label;
}
function applyLookClasses() {
  document.body.classList.toggle('paper', profile.theme === 'paper');
  document.body.classList.toggle('density-compact', profile.ui_density === 'compact');
  document.body.classList.toggle('density-comfortable', profile.ui_density === 'comfortable');
  document.body.classList.toggle('reduce-motion', !!profile.reduce_motion);
  document.body.classList.toggle('show-ts', !!profile.show_timestamps);
  applyAccent(profile.accent || 'blue');
  if ($('speak')) $('speak').checked = profile.voice_replies !== false;
  if ($('speakup')) $('speakup').checked = profile.speak_up !== false;
  if ($('servervoice')) $('servervoice').checked = !!profile.use_server_voice;
  if ($('hint')) $('hint').textContent = profile.enter_to_send === false
    ? 'Ctrl+Enter to send · Enter for a new line'
    : 'Enter to send · Shift+Enter for a new line';
}
/* ---- per-project config (.mitsu/config.json) ---- */
function applyProjectLooks(eff) {
  if (!eff) { applyLookClasses(); return; }
  document.body.classList.toggle('paper', eff.theme === 'paper');
  document.body.classList.toggle('density-compact', eff.ui_density === 'compact');
  document.body.classList.toggle('density-comfortable', eff.ui_density === 'comfortable');
  document.body.classList.toggle('reduce-motion', !!eff.reduce_motion);
  applyAccent(eff.accent || 'blue');
}
async function refreshProjectConfig() {
  const info = $('proj-info');
  let sess = null;
  try {
    sess = (sessionsCache || []).find(s => s.id === activeSessionId) || null;
  } catch (e) { sess = null; }
  const dir = (sess && sess.workspace_dir)
    || ($('git-cwd') && $('git-cwd').value.trim())
    || ($('froot') && $('froot').value.trim())
    || profile.workspace_dir || '';
  try {
    const r = await fetch('/api/project-config?dir=' + encodeURIComponent(dir));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || r.status);
    window._projValues = d.values || {};
    if (info) {
      if (d.found) {
        const bits = (d.applied || []).map(k => `${k}: ${d.effective[k]}`);
        info.textContent = `Project config active (${d.path}): `
          + (bits.length ? bits.join(' · ') : 'no overrides')
          + (d.ignored && d.ignored.length ? ` · ignored: ${d.ignored.join(', ')}` : '')
          + (d.errors && d.errors.length ? ` · ⚠ ${d.errors[0]}` : '');
      } else {
        info.textContent = 'No project config found for this workspace (add .mitsu/config.json).';
      }
    }
    applyProjectLooks(d.found ? d.effective : null);
    const pm = $('proj-model'), pp = $('proj-provider');
    if (pm && document.activeElement !== pm) {
      pm.value = d.found && d.values && 'default_model' in d.values ? d.values.default_model : '';
    }
    if (pp && document.activeElement !== pp) {
      pp.value = d.found && d.values && 'default_provider' in d.values ? d.values.default_provider : '';
    }
  } catch (e) {
    if (info) info.textContent = 'Project config: ' + (e.message || e);
  }
}
$('proj-save').onclick = async () => {
  // Merge over the loaded values so hand-edited keys (personality,
  // accent…) survive; clearing a field removes it (back to global).
  const values = { ...(window._projValues || {}) };
  const m = $('proj-model').value.trim();
  if (m) values.default_model = m; else delete values.default_model;
  const p = $('proj-provider').value.trim();
  if (p) values.default_provider = p; else delete values.default_provider;
  const tok = await requestApproval('save project config (.mitsu/config.json)');
  if (!tok) return;
  const r = await fetch('/api/project-config', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ values, token: tok })
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { showToast('Project config: ' + (d.detail || r.status), 'err'); return; }
  showToast('Project config saved.');
  refreshProjectConfig();
};
function initSettingsControls() {
  ddFill('c-theme', [{ v: 'dark', label: 'Dark' }, { v: 'paper', label: 'Light' }]);
  ddFill('c-density', [
    { v: 'compact', label: 'Compact' },
    { v: 'default', label: 'Default' },
    { v: 'comfortable', label: 'Comfortable' },
  ]);
  ddFill('c-accent', Object.keys(ACCENTS).map(k => ({ v: k, label: ACCENTS[k].label })));
  ddFill('c-isolation', [
    { v: 'standard', label: 'Standard — approvals gate actions' },
    { v: 'strict', label: 'Strict — confined shell, no sudo, scrubbed env' },
    { v: 'readonly', label: 'Readonly — chat + reads only, no writes' },
  ]);
  paintAccentPreview();
}
function syncSettingsInputs() {
  if (!$('c-name')) return;
  $('c-name').value = profile.display_name || '';
  $('c-ws').value = profile.workspace_dir || '';
  $('c-always').checked = profile.always_listen !== false;
  $('c-notif').checked = profile.notifications !== false;
  $('c-enter').checked = profile.enter_to_send !== false;
  $('c-theme').value = profile.theme === 'paper' ? 'paper' : 'dark'; ddPaint('c-theme');
  $('c-density').value = ['compact', 'default', 'comfortable'].includes(profile.ui_density)
    ? profile.ui_density : 'default'; ddPaint('c-density');
  $('c-accent').value = ACCENTS[profile.accent] ? profile.accent : 'blue'; ddPaint('c-accent');
  $('c-isolation').value = ['standard', 'strict', 'readonly'].includes(profile.isolation)
    ? profile.isolation : 'standard'; ddPaint('c-isolation');
  $('c-reduce').checked = !!profile.reduce_motion;
  $('c-showts').checked = !!profile.show_timestamps;
  $('c-speak').checked = profile.voice_replies !== false;
  $('c-speakup').checked = profile.speak_up !== false;
  $('c-servervoice').checked = !!profile.use_server_voice;
  $('c-rate').value = profile.speech_rate || 175;
  $('c-rate-val').textContent = $('c-rate').value;
  const curLang = profile.language || 'en';
  const langs = LANGUAGES.slice();
  if (!langs.some(l => l.v === curLang)) langs.unshift({ v: curLang, label: curLang });
  ddFill('c-lang', langs);
  $('c-lang').value = curLang; ddPaint('c-lang');
  if ($('c-voice').options.length) {
    $('c-voice').value = profile.server_voice || 'lessac'; ddPaint('c-voice');
  }
}
function applyProfileUI() {
  applyLookClasses();
  syncSettingsInputs();
}
function switchCfgTab(name) {
  const valid = ['general', 'looks', 'voice', 'memory', 'advanced'];
  const tab = valid.includes(name) ? name : 'general';
  settingsTab = tab;
  document.querySelectorAll('.cfgtab').forEach(b => {
    const on = b.dataset.tab === tab;
    b.classList.toggle('on', on); b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.cfgpanel').forEach(p => p.classList.toggle('hidden', p.dataset.panel !== tab));
}
function openSettings(tab) {
  applyProfileUI();
  switchCfgTab(tab || settingsTab || 'general');
  if ($('c-memforget')) { $('c-memforget').dataset.armed = '0'; $('c-memforget').textContent = 'Forget everything'; }
  $('cfg').classList.remove('hidden');
  loadMem(); updateContext();
}

/* ---- settings bindings ---- */
$('settings').onclick = () => openSettings();
$('c-close').onclick = () => $('cfg').classList.add('hidden');
$('c-close-x').onclick = () => $('cfg').classList.add('hidden');
$('setup-open').onclick = () => { $('cfg').classList.add('hidden'); $('setupbtn').click(); };
document.querySelectorAll('.cfgtab').forEach(b => {
  b.onclick = () => switchCfgTab(b.dataset.tab);
});
$('c-theme').addEventListener('change', async () => {
  profile.theme = $('c-theme').value === 'paper' ? 'paper' : 'dark';
  applyLookClasses(); await saveProfile(); updateContext();
});
$('c-density').addEventListener('change', async () => {
  profile.ui_density = $('c-density').value;
  applyLookClasses(); await saveProfile();
});
$('c-isolation').addEventListener('change', async () => {
  profile.isolation = $('c-isolation').value;
  await saveProfile();
  showToast('Isolation profile: ' + profile.isolation,
            profile.isolation === 'standard' ? 'ok' : 'err');
});
$('c-accent').addEventListener('change', async () => {
  profile.accent = $('c-accent').value;
  applyLookClasses(); await saveProfile();
});
$('c-reduce').onchange = async () => {
  profile.reduce_motion = $('c-reduce').checked;
  applyLookClasses(); await saveProfile();
};
$('c-showts').onchange = async () => {
  profile.show_timestamps = $('c-showts').checked;
  applyLookClasses(); await saveProfile();
};
$('c-enter').onchange = async () => {
  profile.enter_to_send = $('c-enter').checked;
  applyLookClasses(); await saveProfile();
};
$('c-notif').onchange = async () => {
  profile.notifications = $('c-notif').checked;
  await saveProfile();
};
$('c-lang').addEventListener('change', async () => {
  profile.language = $('c-lang').value || 'en';
  await saveProfile();
});
$('c-speak').onchange = async () => {
  profile.voice_replies = $('c-speak').checked;
  $('speak').checked = profile.voice_replies;
  await saveProfile();
};
$('c-speakup').onchange = async () => {
  profile.speak_up = $('c-speakup').checked;
  $('speakup').checked = profile.speak_up;
  await saveProfile();
};
$('c-servervoice').onchange = async () => {
  profile.use_server_voice = $('c-servervoice').checked;
  $('servervoice').checked = profile.use_server_voice;
  await saveProfile();
};
$('c-rate').oninput = () => { $('c-rate-val').textContent = $('c-rate').value; };
$('c-rate').onchange = async () => {
  profile.speech_rate = parseInt($('c-rate').value, 10) || 175;
  $('c-rate-val').textContent = $('c-rate').value;
  await saveProfile();
};
$('c-voice').addEventListener('change', async () => {
  profile.server_voice = $('c-voice').value || 'lessac';
  if ($('svoice')) { $('svoice').value = profile.server_voice; ddPaint('svoice'); }
  await saveProfile();
});
$('c-vtest').onclick = async () => {
  ensureAC();
  const v = $('c-voice').value || profile.server_voice || 'lessac';
  profile.server_voice = v;
  if ($('svoice')) { $('svoice').value = v; ddPaint('svoice'); }
  await saveProfile();
  setState('speaking', 'TEST');
  serverSpeak('Voice is working. This is how I sound now.', () => setState('idle'));
};
$('speak').onchange = async () => {
  profile.voice_replies = $('speak').checked;
  if ($('c-speak')) $('c-speak').checked = profile.voice_replies;
  await saveProfile();
};
$('servervoice').onchange = async () => {
  profile.use_server_voice = $('servervoice').checked;
  if ($('c-servervoice')) $('c-servervoice').checked = profile.use_server_voice;
  await saveProfile();
};
$('c-save').onclick = async () => {
  profile.display_name = $('c-name').value.trim();
  profile.workspace_dir = $('c-ws').value.trim();
  profile.theme = $('c-theme').value === 'paper' ? 'paper' : 'dark';
  profile.ui_density = $('c-density').value;
  profile.accent = $('c-accent').value;
  profile.reduce_motion = $('c-reduce').checked;
  profile.show_timestamps = $('c-showts').checked;
  profile.enter_to_send = $('c-enter').checked;
  profile.notifications = $('c-notif').checked;
  profile.always_listen = $('c-always').checked;
  profile.voice_replies = $('c-speak').checked;
  profile.speak_up = $('c-speakup').checked;
  profile.use_server_voice = $('c-servervoice').checked;
  profile.language = $('c-lang').value || 'en';
  profile.speech_rate = parseInt($('c-rate').value, 10) || 175;
  profile.server_voice = $('c-voice').value || profile.server_voice || 'lessac';
  if (profile.always_listen === false && always) setAlways(false);
  $('froot').value = profile.workspace_dir || '';
  $('git-cwd').value = profile.workspace_dir || '';
  $('ci-root').value = profile.workspace_dir || '';
  $('svoice').value = profile.server_voice; ddPaint('svoice');
  applyProfileUI();
  await saveProfile();
  $('cfg').classList.add('hidden');
  showToast('Settings saved.', 'ok');
  updateContext();
};

/* ---- memory: composer chips, settings manager, sidebar list ---- */
function factText(f) {
  return typeof f === 'string' ? f : ((f && f.fact) || '');
}
async function removeFact(i) {
  try {
    await fetch(`/api/memory/item?kind=long_term&index=${i}`, { method: 'DELETE' });
    await loadMem();
    showToast('Forgot that fact.', 'ok');
  } catch (e) { showToast('Could not remove fact: ' + (e.message || e), 'err'); }
}
function armForget(btn, fn) {
  if (!btn) return;
  if (btn.dataset.armed !== '1') {
    btn.dataset.armed = '1';
    if (!btn.dataset.label) btn.dataset.label = btn.textContent;
    btn.textContent = 'Click again to confirm';
    setTimeout(() => {
      if (btn.dataset.armed === '1') {
        btn.dataset.armed = '0';
        btn.textContent = btn.dataset.label || 'Forget everything';
      }
    }, 3500);
    return;
  }
  btn.dataset.armed = '0';
  btn.textContent = btn.dataset.label || 'Forget everything';
  fn();
}
function paintMemBar() {
  const box = $('memchips'); if (!box) return;
  box.innerHTML = '';
  const facts = memData.long_term || [];
  if (!facts.length) {
    const s = document.createElement('span'); s.className = 'mchip empty';
    s.textContent = 'nothing remembered yet';
    box.appendChild(s);
    return;
  }
  facts.slice(0, 4).forEach((f, i) => {
    const text = factText(f);
    const chip = document.createElement('span'); chip.className = 'mchip'; chip.title = text;
    const t = document.createElement('span'); t.textContent = text;
    const x = document.createElement('button');
    x.type = 'button'; x.className = 'mchipx'; x.textContent = '×';
    x.title = 'Forget this fact'; x.setAttribute('aria-label', 'Forget this fact');
    x.onclick = e => { e.stopPropagation(); removeFact(i); };
    chip.append(t, x); box.appendChild(chip);
  });
  if (facts.length > 4) {
    const more = document.createElement('button');
    more.type = 'button'; more.className = 'mchip more';
    more.textContent = `+${facts.length - 4} more`;
    more.title = 'Open memory settings';
    more.onclick = () => openSettings('memory');
    box.appendChild(more);
  }
}
function paintSidebarMem() {
  const box = $('mstored'); if (!box) return;
  box.innerHTML = '';
  const facts = memData.long_term || [];
  if (!facts.length) { box.textContent = 'Nothing remembered yet.'; return; }
  facts.forEach((f, i) => {
    const text = factText(f);
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;align-items:center;gap:4px;justify-content:space-between';
    const t = document.createElement('span');
    t.textContent = '• ' + text.slice(0, 140); t.title = text; t.style.flex = '1';
    t.style.overflowWrap = 'anywhere';
    const x = document.createElement('button');
    x.type = 'button'; x.className = 'tbtn'; x.textContent = '✕'; x.title = 'Forget this fact';
    x.onclick = () => removeFact(i);
    row.append(t, x); box.appendChild(row);
  });
  const c = document.createElement('button');
  c.type = 'button'; c.textContent = 'FORGET ALL'; c.className = 'wide'; c.dataset.label = 'FORGET ALL';
  c.onclick = () => armForget(c, async () => {
    await fetch('/api/memory/clear', { method: 'POST' });
    await loadMem(); showToast('All memory cleared.', 'ok');
  });
  box.appendChild(c);
}
function paintSettingsMem() {
  const box = $('c-memlist'); if (!box) return;
  const facts = memData.long_term || [];
  const shortN = (memData.short || []).length;
  if ($('c-memstat')) {
    $('c-memstat').textContent = `${facts.length} remembered fact${facts.length === 1 ? '' : 's'} · ${shortN} recent turn${shortN === 1 ? '' : 's'} kept locally`;
  }
  box.innerHTML = '';
  if (!facts.length) {
    const e = document.createElement('div'); e.className = 'memempty';
    e.textContent = 'Nothing remembered yet. Click Remember on any chat message, or tell Mitsu to remember something.';
    box.appendChild(e);
    return;
  }
  facts.forEach((f, i) => {
    const text = factText(f);
    const row = document.createElement('div'); row.className = 'memrow';
    const inp = document.createElement('input');
    inp.type = 'text'; inp.value = text; inp.setAttribute('aria-label', 'Remembered fact');
    const save = document.createElement('button');
    save.type = 'button'; save.className = 'mbtn'; save.textContent = '✓'; save.title = 'Save changes';
    save.onclick = async () => {
      const v = inp.value.trim();
      if (!v) { showToast('Fact cannot be empty.', 'err'); return; }
      try {
        const r = await fetch('/api/memory/item', {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ kind: 'long_term', index: i, fact: v })
        });
        const d = await r.json().catch(() => ({}));
        if (!r.ok || d.ok === false) throw new Error(d.error || ('save failed (' + r.status + ')'));
        await loadMem(); showToast('Memory updated.', 'ok');
      } catch (e) { showToast('Could not update memory: ' + (e.message || e), 'err'); }
    };
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); save.click(); }
    });
    const del = document.createElement('button');
    del.type = 'button'; del.className = 'mbtn del'; del.textContent = '✕'; del.title = 'Forget this fact';
    del.onclick = () => removeFact(i);
    row.append(inp, save, del); box.appendChild(row);
  });
}
async function loadMem() {
  try {
    const r = await fetch('/api/memory');
    if (!r.ok) return;
    memData = await r.json();
  } catch (e) { return; }
  paintMemBar(); paintSidebarMem(); paintSettingsMem();
  updateContext();
}
$('membar-open').onclick = () => openSettings('memory');
$('c-memrefresh').onclick = async () => { await loadMem(); showToast('Memory refreshed.'); };
$('c-memforget').onclick = () => armForget($('c-memforget'), async () => {
  await fetch('/api/memory/clear', { method: 'POST' });
  await loadMem(); showToast('All memory cleared.', 'ok');
});

/* ---- context window meter ---- */
function fmtK(n) {
  n = Number(n) || 0;
  if (n >= 1000000) return (n / 1000000).toFixed(n % 1000000 === 0 ? 0 : 1) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1).replace(/\.0$/, '') + 'k';
  return String(n);
}
function paintCtxInfo() {
  if (!ctxData) return;
  if ($('c-datadir')) $('c-datadir').textContent = ctxData.data_dir ? 'Data folder: ' + ctxData.data_dir : '';
  if ($('c-ctxinfo')) {
    $('c-ctxinfo').textContent =
      `Context window (estimated): ${fmtK(ctxData.used)} / ${fmtK(ctxData.limit)} tokens (${ctxData.percent}%)\n` +
      `model ${ctxData.provider}/${ctxData.model} · window source: ${ctxData.window}\n` +
      `system ${ctxData.system} · memory ${ctxData.memory} · history ${ctxData.history} tokens\n` +
      `${ctxData.messages} message${ctxData.messages === 1 ? '' : 's'} · ${ctxData.facts} remembered fact${ctxData.facts === 1 ? '' : 's'}`;
  }
}
async function updateContext() {
  try {
    const p = $('provider') ? $('provider').value : '';
    const m = $('model') ? $('model').value : '';
    const r = await fetch('/api/context?provider=' + encodeURIComponent(p || '') +
      '&model=' + encodeURIComponent(m || ''));
    if (!r.ok) return;
    const d = await r.json();
    ctxData = d;
    const pct = Math.max(0, Math.min(100, Number(d.percent) || 0));
    if ($('ctxlabel')) $('ctxlabel').textContent = `ctx ${fmtK(d.used)} / ${fmtK(d.limit)}`;
    if ($('ctxfill')) $('ctxfill').style.width = pct.toFixed(1) + '%';
    const box = $('ctxmeter');
    if (box) {
      box.classList.toggle('warn', pct >= 70 && pct < 90);
      box.classList.toggle('hot', pct >= 90);
      box.title = `Context window (estimated)\n${d.used} of ${d.limit} tokens (${d.percent}%)\n${d.used_note || ''}\n` +
        `model: ${d.provider}/${d.model} · window: ${d.window}\n` +
        `system ${d.system} · memory ${d.memory} · history ${d.history}\n` +
        `${d.messages} message${d.messages === 1 ? '' : 's'} · ${d.facts} remembered fact${d.facts === 1 ? '' : 's'}`;
    }
    paintCtxInfo();
  } catch (e) {}
}
$('ctxmeter').onclick = () => openSettings('advanced');

/* ---- /compact: fold older turns into a one-turn summary ---- */
async function doCompact(keep, announce) {
  try {
    const r = await (await fetch('/api/context/compact', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        provider: $('provider') ? $('provider').value : '',
        model: $('model') ? $('model').value : '',
        keep: keep || 4
      })
    })).json();
    if (!r.ok) {
      const err = 'Compact failed: ' + (r.error || 'unknown error');
      if (announce) addMsg('MITSU', err);
      showToast(err, 'err');
      return null;
    }
    await updateContext();
    await loadMem();
    const msg = r.compacted
      ? `Compacted ${r.compacted} older turn(s) into a one-turn summary ` +
        `(ctx ${fmtK(r.before.used)} → ${fmtK(r.after.used)} est.). ` +
        `Last ${r.kept} turn(s) kept verbatim; remembered facts untouched.`
      : `Nothing to compact yet — only ${r.kept} turn(s) in this conversation.`;
    if (announce) addMsg('MITSU', msg);
    else showToast(msg, 'ok');
    return r;
  } catch (e) {
    const err = 'Compact failed: ' + (e.message || e);
    if (announce) addMsg('MITSU', err);
    showToast(err, 'err');
    return null;
  }
}
$('c-compact').onclick = () => doCompact(4, false);

/* ---- conversation sessions: create / switch / resume ---- */
let activeSessionId = '';
let sessionsCache = [];
let sessionSwitching = false;
let sessionsBooted = false;

function sessionDate(ts) {
  try { return new Date(ts * 1000).toLocaleString(); } catch (e) { return ''; }
}

async function loadSessions(renderInitial) {
  try {
    const r = await (await fetch('/api/sessions')).json();
    sessionsCache = r.sessions || [];
    activeSessionId = r.active || '';
    const cur = sessionsCache.find(s => s.id === activeSessionId);
    if ($('sessionlabel')) {
      $('sessionlabel').textContent = cur ? `◷ ${cur.title}` : 'Sessions';
    }
    renderSessions();
    applySessionWorkspace(cur);
    if (renderInitial && !sessionsBooted && activeSessionId) {
      sessionsBooted = true;
      const d = await (await fetch(
        `/api/sessions/${encodeURIComponent(activeSessionId)}`)).json();
      if (d.ok && d.turns && d.turns.length && !streamEl) {
        showSessionTurns(d.session, d.turns, true);
      }
    }
  } catch (e) { /* the list is best-effort on boot */ }
}

function renderSessions() {
  const box = $('sessionlist');
  if (!box) return;
  box.innerHTML = '';
  if (!sessionsCache.length) {
    const p = document.createElement('p');
    p.className = 'meta';
    p.textContent = 'No sessions yet.';
    box.appendChild(p);
    return;
  }
  sessionsCache.forEach(s => {
    const row = document.createElement('div');
    row.className = 'sessionrow' + (s.id === activeSessionId ? ' on' : '');
    const title = document.createElement('span');
    title.className = 'stitle';
    title.textContent = s.title || 'New conversation';
    title.title = s.title || '';
    const meta = document.createElement('span');
    meta.className = 'smeta';
    const wt = s.workspace_dir ? ' · ⎇ ' + s.workspace_dir.split('/').filter(Boolean).pop() : '';
    meta.textContent = `${s.turns} turn(s) · ${sessionDate(s.updated)}${wt}`;
    row.append(title, meta);
    const resume = document.createElement('button');
    resume.type = 'button';
    resume.textContent = s.id === activeSessionId ? 'Current' : 'Resume';
    resume.disabled = s.id === activeSessionId;
    resume.onclick = () => activateSession(s.id, true);
    const rename = document.createElement('button');
    rename.type = 'button';
    rename.textContent = 'Rename';
    rename.onclick = () => {
      const t = prompt('Session name', s.title || '');
      if (t !== null) renameSession(s.id, t);
    };
    const del = document.createElement('button');
    del.type = 'button';
    del.textContent = 'Delete';
    del.onclick = () => deleteSession(s.id);
    row.append(resume, rename, del);
    box.appendChild(row);
  });
}

function showSessionTurns(sess, turns, clearFirst) {
  if (clearFirst) log.innerHTML = '';
  streamEl = null; streamBody = null;
  (turns || []).forEach(tn => {
    addMsg(tn.role === 'user' ? 'You' : 'MITSU', tn.content || '',
           tn.compacted ? 'compacted' : '');
  });
  if (sess) {
    activeSessionId = sess.id || activeSessionId;
    if ($('sessionlabel')) {
      $('sessionlabel').textContent = `◷ ${sess.title || 'New conversation'}`;
    }
    applySessionWorkspace(sess);
    if (sess.workspace_dir) {
      refreshGit(true);
      const ft = $('ftree');
      if (ft) ft.click();
    }
  }
  updateContext();
  loadMem();
}

async function activateSession(id, announce) {
  if (!id || sessionSwitching) return null;
  sessionSwitching = true;
  try {
    const r = await (await fetch(
      `/api/sessions/${encodeURIComponent(id)}/resume`, { method: 'POST' })).json();
    if (!r.ok) {
      if (announce) showToast('Could not resume that session.', 'err');
      return null;
    }
    $('sessionpanel').classList.add('hidden');
    showSessionTurns(r.session, r.turns || [], true);
    await loadSessions(false);
    renderSessions();
    if (announce) showToast(`Resumed “${r.session.title}”.`, 'ok');
    return r;
  } catch (e) {
    if (announce) showToast('Resume failed: ' + (e.message || e), 'err');
    return null;
  } finally {
    sessionSwitching = false;
  }
}

async function newSession(title) {
  sessionSwitching = true;
  try {
    const r = await (await fetch('/api/sessions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: title || '' })
    })).json();
    if (!r.ok) { showToast('Could not start a new session.', 'err'); return null; }
    $('sessionpanel').classList.add('hidden');
    showSessionTurns(r.session, [], true);
    await loadSessions(false);
    renderSessions();
    return r;
  } catch (e) {
    showToast('New session failed: ' + (e.message || e), 'err');
    return null;
  } finally {
    sessionSwitching = false;
  }
}

async function renameSession(id, title) {
  try {
    const r = await (await fetch(
      `/api/sessions/${encodeURIComponent(id)}/rename`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title })
      })).json();
    if (!r.ok) { showToast('Rename failed.', 'err'); return; }
    await loadSessions(false);
    renderSessions();
  } catch (e) {
    showToast('Rename failed: ' + (e.message || e), 'err');
  }
}

async function deleteSession(id) {
  const s = sessionsCache.find(x => x.id === id);
  const label = s ? (s.title || 'New conversation') : id;
  if (!confirm(`Delete session “${label}”? Its transcript is removed.`)) return;
  sessionSwitching = true;
  try {
    const r = await (await fetch(
      `/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' })).json();
    if (!r.ok) { showToast('Delete failed.', 'err'); return; }
    $('sessionpanel').classList.add('hidden');
    showSessionTurns(r.session, r.turns || [], true);
    await loadSessions(false);
    renderSessions();
    showToast('Session deleted.', 'ok');
  } catch (e) {
    showToast('Delete failed: ' + (e.message || e), 'err');
  } finally {
    sessionSwitching = false;
  }
}

function openSessions() {
  loadSessions(false).then(() => $('sessionpanel').classList.remove('hidden'));
}
$('sessions-btn').onclick = openSessions;
$('session-close').onclick = () => $('sessionpanel').classList.add('hidden');
$('session-new').onclick = () => newSession('');

/* ---- quick prompts ---- */
function buildSuggest() {
  const box = $('suggest'); if (!box) return;
  box.innerHTML = '';
  const items = [
    'What can you do?',
    'Remember that I prefer concise answers',
    'What do you remember about me?',
    '/skills',
    '/new',
    '/sessions',
    '/compact',
    'Plan a small project',
  ];
  items.forEach(text => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'schip'; b.textContent = text;
    b.onclick = () => submitPrompt(text);
    box.appendChild(b);
  });
}

/* ---- Mitsu activity feed (Terminal 1) ---- */
function actClock(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  return d.toLocaleTimeString([], { hour12: false });
}
function activityRow(e) {
  const row = document.createElement('div');
  row.className = 'actline' + (e.ok === false ? ' ok-false' : '');
  row.dataset.id = e.id || '';
  const tm = document.createElement('span'); tm.className = 'acttime';
  tm.textContent = actClock(e.ts);
  const kind = document.createElement('span');
  kind.className = 'actkind ' + String(e.kind || 'info').replace(/[^a-z0-9_-]/gi, '');
  kind.textContent = e.kind || 'info';
  const main = document.createElement('div'); main.className = 'actmain';
  const text = document.createElement('span'); text.className = 'acttext';
  text.textContent = e.text || '';
  main.appendChild(text);
  if (e.detail) {
    const det = document.createElement('span');
    det.className = 'actdetail' + (/denied|blocked|error|failed/i.test(e.detail) ? ' bad' : '');
    det.textContent = '· ' + e.detail;
    main.appendChild(det);
  }
  row.append(tm, kind, main);
  if (e.output) {
    const out = document.createElement('div'); out.className = 'actoutput';
    out.textContent = e.output;
    row.appendChild(out);
    row.classList.add('has-output');
    row.title = 'Click to show or hide output';
    row.onclick = ev => {
      if (window.getSelection && window.getSelection().toString()) return;
      row.classList.toggle('open');
    };
  }
  return row;
}
function renderActivity() {
  const box = $('actout'); if (!box) return;
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  box.innerHTML = '';
  if (!actEntries.length) {
    const e = document.createElement('div'); e.className = 'actempty';
    e.textContent = "Nothing yet — Mitsu's commands, approvals and task progress appear here.";
    box.appendChild(e);
    if ($('actcount')) $('actcount').textContent = '0 events · live';
    return;
  }
  const frag = document.createDocumentFragment();
  actEntries.forEach(e => frag.appendChild(activityRow(e)));
  box.appendChild(frag);
  if ($('actcount')) $('actcount').textContent = `${actEntries.length} event${actEntries.length === 1 ? '' : 's'} · live`;
  if (near) box.scrollTop = box.scrollHeight;
}
async function loadActivity() {
  try {
    const r = await fetch('/api/activity?limit=300');
    if (!r.ok) return;
    const d = await r.json();
    actEntries = Array.isArray(d.entries) ? d.entries : [];
    renderActivity();
  } catch (e) {}
}
function pushActivity(e) {
  if (!e || !e.id) return;
  if (actEntries.some(x => x.id === e.id)) return;
  actEntries.push(e);
  if (actEntries.length > 400) actEntries = actEntries.slice(-400);
  if (!termOpen || termView !== 'mitsu') return;
  const box = $('actout'); if (!box) return;
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  const empty = box.querySelector('.actempty');
  if (empty) empty.remove();
  box.appendChild(activityRow(e));
  if ($('actcount')) $('actcount').textContent = `${actEntries.length} event${actEntries.length === 1 ? '' : 's'} · live`;
  if (near) box.scrollTop = box.scrollHeight;
}

/* ---- terminal dock view switch + launchers ---- */
function paintTermView() {
  const dock = $('termdock'); if (!dock) return;
  const isM = termView === 'mitsu';
  dock.dataset.view = isM ? 'mitsu' : 'personal';
  const mt = $('tab-mitsu'), pt = $('tab-personal');
  if (mt) { mt.classList.toggle('on', isM); mt.setAttribute('aria-selected', isM ? 'true' : 'false'); }
  if (pt) { pt.classList.toggle('on', !isM); pt.setAttribute('aria-selected', !isM ? 'true' : 'false'); }
  if ($('mitsuview')) $('mitsuview').classList.toggle('hidden', !isM);
  if ($('personalview')) $('personalview').classList.toggle('hidden', isM);
}
function setTermView(v) {
  termView = v === 'mitsu' ? 'mitsu' : 'personal';
  if (!termOpen) { termOpen = true; paintTermDock(); }
  paintTermView();
  if (termView === 'mitsu') {
    renderActivity();
    loadActivity();
    if ($('actout')) $('actout').focus();
  } else {
    const s = termSessions.find(x => x.id === termActive);
    if (s) connectTermWS(s.id);
    if ($('termin') && termSessions.length) $('termin').focus();
  }
}
$('tab-mitsu').onclick = () => setTermView('mitsu');
$('tab-personal').onclick = () => setTermView('personal');
$('act-refresh').onclick = () => loadActivity();
$('act-clear').onclick = async () => {
  try {
    await fetch('/api/activity/clear', { method: 'POST' });
    actEntries = []; renderActivity();
    showToast('Activity log cleared.');
  } catch (e) { showToast('Could not clear activity: ' + (e.message || e), 'err'); }
};
$('term-system').onclick = async () => {
  const s = termSessions.find(x => x.id === termActive);
  const cwd = (s && s.cwd) || profile.workspace_dir || '';
  try {
    const r = await (await fetch('/api/terminal/system', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cwd })
    })).json();
    if (r.ok) showToast(`Opened ${r.terminal} in ${r.cwd}`, 'ok');
    else showToast(r.error || 'Could not open a system terminal.', 'err');
  } catch (e) { showToast('Could not open a system terminal: ' + (e.message || e), 'err'); }
};
$('term-ask').onclick = () => {
  const raw = (termOutput || '').trim();
  if (!raw) { termNote('No terminal output to share yet.', true); return; }
  const tail = raw.length > 1600 ? '…' + raw.slice(-1600) : raw;
  const msg = 'Here is my terminal output — help me understand or fix it:\n\n```\n' + tail + '\n```';
  const cur = $('in').value.trim();
  $('in').value = cur ? cur + '\n\n' + msg : msg;
  autoresize(); $('in').focus();
  showToast('Terminal output added to the composer.', 'ok');
};
paintTermView();

boot();
