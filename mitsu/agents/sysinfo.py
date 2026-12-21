"""Real, read-only machine facts for OS / hardware / radio questions.

Plain chat used to guess specs and invent terminal output (``lscpu``, ``free``,
``os-release``). These probes read the actual machine with fixed argv calls
(no shell, no user input) and format only what came back. Missing tools or
failed probes become honest errors, never plausible-looking guesses.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

_GIB = 1024 ** 3


def _run(argv: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(argv, capture_output=True, text=True,
                            timeout=timeout, errors="replace")
        return cp.returncode, (cp.stdout or "").strip(), (cp.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", f"{argv[0]} is not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} timed out after {timeout:g}s"
    except Exception as exc:
        return 1, "", str(exc)


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------

def os_info() -> dict:
    system = platform.system() or "Unknown"
    info: dict = {"ok": True, "system": system,
                  "kernel": platform.release() or "",
                  "arch": platform.machine() or ""}
    release = _read_text("/etc/os-release")
    if release:
        data: dict[str, str] = {}
        for line in release.splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, _, value = line.partition("=")
            data[key.strip()] = value.strip().strip('"').strip("'")
        name = data.get("PRETTY_NAME") or data.get("NAME")
        if name:
            info["name"] = name
        if data.get("ID"):
            info["id"] = data["ID"]
        if data.get("ID_LIKE"):
            info["like"] = data["ID_LIKE"]
        if data.get("VERSION_ID"):
            info["version"] = data["VERSION_ID"]
        return info
    if system == "Darwin":
        rc, out, _ = _run(["sw_vers", "-productName"], 3)
        rc2, ver, _ = _run(["sw_vers", "-productVersion"], 3)
        if rc == 0 and out:
            info["name"] = " ".join(p for p in (out, ver if rc2 == 0 else "") if p)
            return info
    if system == "Windows":
        info["name"] = f"Windows {platform.release()}".strip()
        info["version"] = platform.version() or ""
        return info
    info["name"] = system
    return info


def cpu_info() -> dict:
    model = ""
    cores = os.cpu_count() or 0
    cpuinfo = _read_text("/proc/cpuinfo")
    if cpuinfo:
        for line in cpuinfo.splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "model name" and value.strip():
                model = value.strip()
                break
        if not model:
            for line in cpuinfo.splitlines():
                key, _, value = line.partition(":")
                if (key.strip().lower() in ("hardware", "processor")
                        and value.strip()):
                    model = value.strip()
                    break
        processors = sum(1 for line in cpuinfo.splitlines()
                         if line.lower().startswith("processor"))
        if processors:
            cores = processors
    if not model:
        lscpu = shutil.which("lscpu")
        if lscpu:
            rc, out, _ = _run([lscpu], 5)
            if rc == 0:
                match = re.search(r"^Model name:\s*(.+)$", out, re.M)
                if match:
                    model = match.group(1).strip()
    if not model and platform.system() == "Darwin":
        rc, out, _ = _run(["sysctl", "-n", "machdep.cpu.brand_string"], 3)
        if rc == 0:
            model = out.strip()
    if not model:
        model = platform.processor() or ""
    if not model:
        return {"ok": False, "error": "could not read the CPU model",
                "cores": cores}
    return {"ok": True, "model": model, "cores": cores}


def memory_info() -> dict:
    meminfo = _read_text("/proc/meminfo")
    if meminfo:
        values: dict[str, int] = {}
        for line in meminfo.splitlines():
            key, _, rest = line.partition(":")
            match = re.match(r"\s*(\d+)", rest)
            if match:
                values[key.strip()] = int(match.group(1)) * 1024
        if "MemTotal" in values:
            out = {"ok": True, "total": values["MemTotal"]}
            if "MemAvailable" in values:
                out["available"] = values["MemAvailable"]
            elif "MemFree" in values:
                out["available"] = values["MemFree"]
            return out
    system = platform.system()
    if system == "Darwin":
        rc, out, _ = _run(["sysctl", "-n", "hw.memsize"], 3)
        if rc == 0 and out.strip().isdigit():
            return {"ok": True, "total": int(out.strip())}
    if system == "Windows":
        script = "(Get-CimInstance Win32_OperatingSystem).TotalVisibleMemorySize"
        rc, out, _ = _run(["powershell", "-NoProfile", "-NonInteractive",
                           "-Command", script], 8)
        if rc == 0 and out.strip().isdigit():
            return {"ok": True, "total": int(out.strip()) * 1024}
    return {"ok": False, "error": "could not read memory size"}


def gpu_info() -> dict:
    lspci = shutil.which("lspci")
    if lspci:
        rc, out, err = _run([lspci], 5)
        if rc != 0:
            return {"ok": False, "error": err or "lspci failed"}
        gpus: list[str] = []
        for line in out.splitlines():
            match = re.match(
                r"^\S+\s+(?:VGA compatible controller|3D controller|"
                r"Display controller)(?::\s*)?(.*)$", line, re.I)
            if match:
                gpus.append(match.group(1).strip() or line.strip())
        return {"ok": True, "gpus": gpus}
    system = platform.system()
    if system == "Darwin":
        rc, out, err = _run(["system_profiler", "SPDisplaysDataType"], 8)
        if rc == 0:
            gpus = [m.group(1).strip() for m in
                    re.finditer(r"Chipset Model:\s*(.+)", out)]
            return {"ok": True, "gpus": gpus}
        return {"ok": False, "error": err or "system_profiler failed"}
    if system == "Windows":
        script = ("Get-CimInstance Win32_VideoController | "
                  "Select-Object -ExpandProperty Name")
        rc, out, err = _run(["powershell", "-NoProfile", "-NonInteractive",
                             "-Command", script], 8)
        if rc == 0:
            return {"ok": True,
                    "gpus": [line.strip() for line in out.splitlines()
                             if line.strip()]}
        return {"ok": False, "error": err or "could not query video controllers"}
    return {"ok": False, "error": "lspci is not installed"}


def disk_info() -> dict:
    if os.name == "nt":
        targets = [("system drive",
                    os.environ.get("SystemDrive", "C:") + os.sep)]
    else:
        targets = [("/", "/"), ("home", str(Path.home()))]
    rows: list[dict] = []
    seen: set[int] = set()
    for label, path in targets:
        try:
            device = os.stat(path).st_dev
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if device in seen:
            continue
        seen.add(device)
        rows.append({"label": label, "path": path, "total": usage.total,
                     "used": usage.used, "free": usage.free})
    if not rows:
        return {"ok": False, "error": "could not read disk usage"}
    return {"ok": True, "disks": rows}


_BT_DEVICE = re.compile(r"^\s*Device\s+([0-9A-Fa-f:]{17})\s*(.*)\s*$")


def _bt_list(out: str) -> list[dict]:
    devices: list[dict] = []
    for line in (out or "").splitlines():
        match = _BT_DEVICE.match(line)
        if match:
            address = match.group(1)
            name = (match.group(2) or address).strip() or address
            devices.append({"address": address, "name": name})
    return devices


def bluetooth_info() -> dict:
    tool = shutil.which("bluetoothctl")
    if not tool:
        return {"ok": False, "error": "bluetoothctl is not installed"}
    rc, out, err = _run([tool, "show"], 6)
    if rc != 0 or not out:
        return {"ok": False,
                "error": err or "bluetoothctl show returned no data"}
    powered_match = re.search(r"Powered:\s*(yes|no)", out, re.I)
    powered = (powered_match.group(1).lower() == "yes") if powered_match else None
    controller = ""
    name_match = re.search(r"^\s*(?:Alias|Name):\s*(.+)$", out, re.M)
    if name_match:
        controller = name_match.group(1).strip()
    connected: list[dict] = []
    known: list[dict] = []
    warnings: list[str] = []
    if powered is not False:
        rc_c, out_c, err_c = _run([tool, "devices", "Connected"], 6)
        if rc_c == 0:
            connected = _bt_list(out_c)
        else:
            warnings.append(err_c or "could not list connected devices")
        rc_k, out_k, err_k = _run([tool, "devices"], 6)
        if rc_k == 0:
            known = _bt_list(out_k)
        else:
            warnings.append(err_k or "could not list known devices")
    return {"ok": True, "powered": powered, "controller": controller,
            "connected": connected, "known": known,
            "error": "; ".join(w for w in warnings if w)}


def _split_nmcli(line: str) -> list[str]:
    parts = re.split(r"(?<!\\):", line)
    return [part.replace("\\:", ":").replace("\\\\", "\\")
            for part in parts]


def wifi_info() -> dict:
    tool = shutil.which("nmcli")
    if not tool:
        return {"ok": False, "error": "nmcli is not installed"}
    radio = None
    rc_radio, out_radio, _ = _run([tool, "radio", "wifi"], 4)
    if rc_radio == 0 and out_radio.strip():
        radio = out_radio.strip().lower() == "enabled"
    rc, out, err = _run([tool, "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION",
                         "device", "status"], 5)
    if rc != 0:
        return {"ok": False,
                "error": err or "nmcli could not read network devices"}
    devices: list[dict] = []
    for line in out.splitlines():
        parts = _split_nmcli(line)
        if len(parts) < 4 or parts[1] != "wifi":
            continue
        devices.append({"device": parts[0], "state": parts[2],
                        "connection": parts[3]})
    return {"ok": True, "radio": radio, "devices": devices}


def processes_info(limit: int = 5) -> dict:
    tool = shutil.which("ps")
    if not tool:
        return {"ok": False, "error": "ps is not installed"}
    rc, out, err = _run([tool, "-eo", "pid=,pcpu=,pmem=,rss=,comm="], 5)
    if rc != 0 or not out.strip():
        # BSD/macOS ps spells the "all processes" flag -A
        rc, out, err = _run([tool, "-Ao", "pid=,pcpu=,pmem=,rss=,comm="], 5)
    if rc != 0 or not out.strip():
        return {"ok": False, "error": err or "ps returned no processes"}
    rows: list[dict] = []
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            cpu = float(parts[1])
            mem = float(parts[2])
            rss = int(parts[3])
        except ValueError:
            continue
        command = parts[4].strip() or "?"
        if command in ("ps", "ps.exe"):
            continue  # the probe itself always peaks while it formats rows
        rows.append({"pid": pid, "cpu": cpu, "mem": mem,
                     "rss": rss * 1024, "command": command})
    if not rows:
        return {"ok": False, "error": "ps output could not be parsed"}
    rows.sort(key=lambda r: (r["cpu"], r["mem"]), reverse=True)
    return {"ok": True, "total": len(rows), "processes": rows[:limit]}


# ---------------------------------------------------------------------------
# question detection
# ---------------------------------------------------------------------------

_PROBLEM = re.compile(
    r"\b(?:not\s+working|isn'?t\s+working|aren'?t\s+working|doesn'?t\s+work|"
    r"won'?t\s+(?:work|connect|pair|turn)|can'?t\s+(?:connect|pair|use)|"
    r"broken|failed|failing|fix(?:ing|ed)?|repair|troubleshoot|diagnos\w*|"
    r"what(?:'s|\s+is)\s+wrong|why\s+(?:is|are|does|do|isn'?t|won'?t|did)|"
    r"problem|issue|error|slow|laggy|lagging|freez\w*|disconnect\w*|"
    r"connect\s+my|pair\s+my|turn\s+(?:on|off)\s+my|switch\s+(?:on|off)\s+my)\b",
    re.I)

_ADVICE = re.compile(
    r"\b(?:should\s+i\s+(?:buy|get|install|use|pick|choose)|recommend\w*|"
    r"best\s+(?:cpu|processor|gpu|ram|memory|os|distro|laptop|pc|computer)|"
    r"what\s+(?:cpu|processor|gpu|ram|memory|os|distro|hardware|system|linux)\b"
    r"[^.?!\n]{0,35}\b(?:should|to\s+(?:buy|get|install|use|pick|choose)|"
    r"do\s+i\s+need|is\s+best|is\s+good)|"
    r"what\s+(?:command|tool|app|software|program)\b|"
    r"how\s+to\b|how\s+(?:do|can|should|would)\s+i\b[^.?!\n]{0,25}"
    r"\b(?:list|show|check|see|find|kill|view|monitor|get|run|write|"
    r"create|use|install|configure|enable|disable|connect|pair)\b)\b",
    re.I)

_SPEC_PATTERNS = [
    re.compile(r"\b(?:system|hardware|machine|computer|pc|laptop|device|setup)"
               r"\s+(?:specs?|specifications?|details?|info(?:rmation)?|"
               r"config(?:uration)?|summary)\b", re.I),
    re.compile(r"\b(?:specs?|specifications?)\s+(?:of|for)\s+"
               r"(?:my|this|the|your)\s+"
               r"(?:system|hardware|machine|computer|pc|laptop|device|setup)\b",
               re.I),
    re.compile(r"\b(?:my|this|the)\s+(?:system|hardware|machine|computer|pc|"
               r"laptop)\s+(?:specs?|specifications?|hardware|details?)\b", re.I),
    re.compile(r"\b(?:what(?:'s|\s+is|\s+are)|tell\s+me|show\s+me|give\s+me|"
               r"list|check|report)\b[^.?!\n]{0,45}\b(?:specs?|specifications?|"
               r"hardware)\b", re.I),
    re.compile(r"\b(?:what(?:'s|\s+is|\s+are)|tell\s+me)\s+(?:my\s+)?"
               r"(?:os|operating\s+system|distro|distribution|kernel)"
               r"(?:\s+(?:details?|info(?:rmation)?|version))?\b", re.I),
    re.compile(r"\b(?:what|which)\s+(?:linux\s+|unix\s+)?"
               r"(?:os|operating\s+system|distro|distribution|kernel)\b"
               r"[^.?!\n]{0,45}\b(?:i\s+(?:use|have|run|am|'m)|am\s+i|"
               r"do\s+i\s+(?:use|have|run)|is\s+(?:this|my)|my|details?|"
               r"info(?:rmation)?|version|running|on\b)", re.I),
    re.compile(r"\b(?:what|which)\s+(?:linux\s+|unix\s+)?"
               r"(?:os|operating\s+system|distro|distribution|kernel)\s*\??$",
               re.I),
    re.compile(r"\b(?:what|which)\s+linux\b[^.?!\n]{0,35}\b(?:am\s+i|"
               r"i\s+(?:am|use|have|run)|is\s+(?:this|my)|do\s+i\s+use|"
               r"version)\b", re.I),
    re.compile(r"\b(?:what(?:'s|\s+is)|which\s+is)\s+my\s+(?:os|"
               r"operating\s+system|distro|kernel|system)\b", re.I),
    re.compile(r"\bmy\s+(?:os|operating\s+system|distro|kernel)\b", re.I),
    re.compile(r"\b(?:operating\s+system|os|distro|kernel)\s+"
               r"(?:details?|info(?:rmation)?|version)\b", re.I),
    re.compile(r"\b(?:what|which)\s+(?:system|computer|pc|laptop|machine)\b"
               r"[^.?!\n]{0,35}\b(?:am\s+i|i\s+(?:am|use|have|run|'m)|"
               r"is\s+this|do\s+i\s+(?:use|have|run))\b", re.I),
    re.compile(r"\b(?:tell\s+me|show\s+me|describe|explain)\b[^.?!\n]{0,30}"
               r"\babout\s+(?:my|this)\s+(?:system|computer|pc|laptop|"
               r"machine|setup|hardware)\b", re.I),
    re.compile(r"\b(?:tell\s+me|show\s+me|describe|explain)\b[^.?!\n]{0,30}"
               r"\babout\s+the\s+(?:system|computer|pc|laptop|machine|setup|"
               r"hardware)\b(?=\s*(?:[?.!]|$|\b(?:specs?|specifications?|"
               r"details?|hardware|info(?:rmation)?|config(?:uration)?)\b))",
               re.I),
    re.compile(r"\bwhole\s+(?:system|machine|computer|pc|laptop|setup)\b", re.I),
    re.compile(r"\b(?:what|which|how\s+much|how\s+many|tell\s+me|show\s+me|"
               r"check|report)\b[^.?!\n]{0,45}\b(?:cpu|processor|ram|memory|"
               r"gpu|graphics(?:\s+card)?|video\s+card|cores?)\b[^.?!\n]{0,45}"
               r"\b(?:do\s+i\s+have|i\s+have|have\s+i\s+got|my|this|system|"
               r"pc|computer|laptop|machine|am\s+i\s+using|on\s+this)\b", re.I),
    re.compile(r"\b(?:how\s+much|how\s+many)\s+(?:ram|memory|cpu|processor|"
               r"cores?|gpu)\b[^.?!\n]{0,40}\b(?:do\s+i\s+have|i\s+have|"
               r"have\s+i\s+got|does\s+(?:my|this)|is\s+(?:in|on)\s+"
               r"(?:this|my)|this\s+(?:machine|pc|computer|laptop|system))\b",
               re.I),
    re.compile(r"\bmy\s+(?:cpu|processor|ram|memory|gpu|graphics\s+card|"
               r"video\s+card|kernel|hardware)\b", re.I),
    re.compile(r"^(?:cpu|ram|gpu|memory|disk|storage)\s+"
               r"(?:specs?|info(?:rmation)?|usage|status|model)\s*\??$", re.I),
    re.compile(r"\b(?:check|show(?:\s+me)?|tell\s+me)\s+(?:my\s+|the\s+|this\s+)?"
               r"(?:cpu|ram|gpu|memory|disk|storage)\s+"
               r"(?:specs?|info(?:rmation)?|usage|status|model)\b"
               r"(?!\s+(?:in|on|for)\s+(?:python|bash|zsh|linux|ubuntu|"
               r"arch|windows|macos|a\b))", re.I),
    re.compile(r"\b(?:how\s+much|how\s+many)\s+(?:disk|storage|space)\b"
               r"[^.?!\n]{0,40}\b(?:do\s+i\s+have|i\s+have|have\s+i\s+got|"
               r"is\s+left|left|free|my|this\s+(?:machine|pc|computer|laptop|"
               r"system))\b", re.I),
    re.compile(r"\b(?:my|this\s+(?:machine|pc|computer|laptop|system)'?s?)\s+"
               r"free\s+(?:disk|storage|space)\b", re.I),
    re.compile(r"\b(?:my|this)\s+free\s+(?:disk|storage|space)\b", re.I),
    re.compile(r"\b(?:check|show|what(?:'s|\s+is))\b[^.?!\n]{0,20}"
               r"\b(?:disk|storage)\s+(?:space|usage|free)\b"
               r"(?!\s+(?:in|on|for)\s+(?:python|bash|zsh|linux|ubuntu|"
               r"arch|windows|macos|a\b))", re.I),
    re.compile(r"^(?:how\s+much\s+|what(?:'s|\s+is)\s+)?(?:my\s+)?"
               r"(?:ram|memory|cpu|processor|gpu|specs?|system\s+specs?)"
               r"\s*\??$", re.I),
]

_PROC_PATTERNS = [
    re.compile(r"\b(?:top|busiest|heaviest|most\s+demanding)\s+"
               r"(?:processes|programs|apps?)\b", re.I),
    re.compile(r"\b(?:what|which)\s+(?:processes?|programs?|apps?)\b"
               r"[^.?!\n]{0,50}\b(?:cpu|processor|memory|ram|resources?|"
               r"running|using|highest)\b", re.I),
    re.compile(r"\b(?:what(?:'s|\s+is|\s+are)|which\s+(?:are|is)?)\s+"
               r"(?:currently\s+)?(?:using|eating|hogging|consuming|taking)"
               r"\b[^.?!\n]{0,35}\b(?:cpu|processor|memory|ram|resources)\b",
               re.I),
    re.compile(r"\b(?:running\s+processes|process\s+list|top\s+processes|"
               r"process\s+usage|process\s+status)\b", re.I),
    re.compile(r"\b(?:how\s+many|what)\s+(?:processes|programs)\s+"
               r"(?:are\s+)?(?:running|open|active)\b", re.I),
    re.compile(r"\b(?:what|which)\s+(?:is\s+)?(?:using|taking|eating)\s+"
               r"(?:up\s+)?(?:my\s+|all\s+the\s+)?(?:cpu|memory|ram|"
               r"resources?)\b", re.I),
]

_BT_PATTERNS = [
    re.compile(r"\b(?:bluetooth|blue\s*tooth)\b[^.?!\n]{0,40}\b(?:devices?|"
               r"connected|paired|pairing|adapter|controller|status|state|"
               r"working)\b", re.I),
    re.compile(r"\b(?:what|which|list|show|check|any|tell\s+me|see)\b"
               r"[^.?!\n]{0,45}\b(?:bluetooth|blue\s*tooth)\b", re.I),
    re.compile(r"\b(?:bluetooth|blue\s*tooth)\s+(?:on|off|enabled|disabled|"
               r"connected)\b", re.I),
    re.compile(r"^(?:bluetooth|blue\s*tooth)\s*\??$", re.I),
]

_WIFI_PATTERNS = [
    re.compile(r"\b(?:what|which)\s+(?:wi-?fi|wireless|network|ssid)\b"
               r"[^.?!\n]{0,45}\b(?:connected|connection|am\s+i|using|"
               r"is\s+my|on\b|status|state)\b", re.I),
    re.compile(r"\bam\s+i\s+connected\s+to\s+(?:the\s+)?(?:wi-?fi|wireless|"
               r"internet|network)\b", re.I),
    re.compile(r"\b(?:what|which)\s+(?:wi-?fi|wireless|network)\s+"
               r"(?:am\s+i|is\s+(?:this|my)|i\s+(?:am|use|have|'m))\b", re.I),
    re.compile(r"\b(?:is|check)\s+(?:my\s+|the\s+)?(?:wi-?fi|wireless|network)"
               r"\s+(?:connected|connection|status|working|on|off|enabled|"
               r"disabled)\b", re.I),
    re.compile(r"\b(?:show|list|check)\b[^.?!\n]{0,25}\b(?:wi-?fi|wireless)"
               r"\s+(?:networks?|connections?|devices?|status)\b", re.I),
    re.compile(r"\b(?:wi-?fi|wireless)\s+(?:connection|network|status|"
               r"details?|info(?:rmation)?)\b", re.I),
    re.compile(r"\bwhat\s+(?:is\s+)?my\s+(?:wi-?fi|wireless|network)"
               r"(?:\s+name)?\b", re.I),
    re.compile(r"\bwhat\s+(?:wi-?fi|network)\s+am\s+i\b", re.I),
]


def topics(text: str) -> list[str]:
    """Return the local probe topics a question is asking about.

    Problem/diagnosis requests are deliberately excluded so they continue to
    go through the approval-gated desk-work loop instead.
    """
    raw = " ".join((text or "").strip().split())
    if not raw or _PROBLEM.search(raw) or _ADVICE.search(raw):
        return []
    found: list[str] = []
    if any(pattern.search(raw) for pattern in _SPEC_PATTERNS):
        found.append("specs")
    if any(pattern.search(raw) for pattern in _BT_PATTERNS):
        found.append("bluetooth")
    if any(pattern.search(raw) for pattern in _WIFI_PATTERNS):
        found.append("wifi")
    if any(pattern.search(raw) for pattern in _PROC_PATTERNS):
        found.append("processes")
    return found


# ---------------------------------------------------------------------------
# reports
# ---------------------------------------------------------------------------

def _fmt_device(device: dict) -> str:
    name = str(device.get("name") or "").strip()
    address = str(device.get("address") or "").strip()
    if name and address and name != address:
        return f"{name} ({address})"
    return name or address or "unknown device"


def specs_report() -> str:
    osi = os_info()
    cpu = cpu_info()
    mem = memory_info()
    gpu = gpu_info()
    disk = disk_info()
    lines = ["Here's what this machine reports (read directly from the "
             "system, not guessed):"]
    if osi.get("ok"):
        extra: list[str] = []
        if osi.get("like"):
            extra.append(f"like {osi['like']}")
        if osi.get("version"):
            extra.append(f"version {osi['version']}")
        if osi.get("kernel"):
            extra.append(f"kernel {osi['kernel']}")
        if osi.get("arch"):
            extra.append(osi["arch"])
        name = osi.get("name") or osi.get("system") or "Unknown"
        lines.append(f"- OS: {name}"
                     + (f" ({', '.join(extra)})" if extra else ""))
    else:
        lines.append(f"- OS: couldn't read it ({osi.get('error')})")
    if cpu.get("ok"):
        cores = cpu.get("cores")
        lines.append(f"- CPU: {cpu['model']}"
                     + (f" ({cores} logical cores)" if cores else ""))
    else:
        lines.append(f"- CPU: couldn't read it ({cpu.get('error')})")
    if mem.get("ok"):
        total = mem["total"] / _GIB
        avail = mem.get("available")
        text = f"{total:.1f} GiB total"
        if avail is not None:
            text += f", {avail / _GIB:.1f} GiB available"
        lines.append(f"- Memory: {text}")
    else:
        lines.append(f"- Memory: couldn't read it ({mem.get('error')})")
    if gpu.get("ok"):
        gpus = gpu.get("gpus") or []
        lines.append("- GPU: " + ("; ".join(gpus) if gpus
                                 else "none reported"))
    else:
        lines.append(f"- GPU: couldn't read it ({gpu.get('error')})")
    if disk.get("ok"):
        for row in disk.get("disks") or []:
            total = row["total"] / _GIB
            free = row["free"] / _GIB
            used = (round(100 * row["used"] / row["total"])
                    if row.get("total") else 0)
            lines.append(f"- Disk ({row['label']}): {free:.1f} GiB free "
                         f"of {total:.1f} GiB ({used}% used)")
    else:
        lines.append(f"- Disk: couldn't read it ({disk.get('error')})")
    return "\n".join(lines)


def bluetooth_report() -> str:
    info = bluetooth_info()
    if not info.get("ok"):
        return f"I couldn't read Bluetooth on this machine: {info['error']}"
    powered = info.get("powered")
    controller = str(info.get("controller") or "").strip()
    if powered is None:
        head = "Bluetooth power state was not reported"
    else:
        head = f"Bluetooth is {'on' if powered else 'off'}"
    if controller:
        head += f" (controller {controller})"
    lines = [head + "."]
    connected = info.get("connected") or []
    known = info.get("known") or []
    if powered is False:
        lines.append("No Bluetooth devices are connected while it is off.")
    elif connected:
        lines.append("Connected devices: "
                     + ", ".join(_fmt_device(dev) for dev in connected) + ".")
    else:
        lines.append("Connected devices: none.")
    if powered is not False:
        if known:
            lines.append("Known/paired devices: "
                         + ", ".join(_fmt_device(dev) for dev in known) + ".")
        else:
            lines.append("Known/paired devices: none.")
    if info.get("error"):
        lines.append(f"Note: {info['error']}")
    return "\n".join(lines)


def wifi_report() -> str:
    info = wifi_info()
    if not info.get("ok"):
        return f"I couldn't read Wi-Fi on this machine: {info['error']}"
    radio = info.get("radio")
    lines: list[str] = []
    if radio is True:
        lines.append("Wi-Fi radio is on.")
    elif radio is False:
        lines.append("Wi-Fi radio is off.")
    devices = info.get("devices") or []
    if not devices:
        lines.append("No Wi-Fi devices found.")
    for device in devices:
        name = device.get("device") or "wifi"
        state = device.get("state") or "unknown"
        connection = device.get("connection") or ""
        if state.startswith("connected"):
            if connection:
                lines.append(f'{name}: connected to "{connection}".')
            else:
                lines.append(f"{name}: connected (network name not reported).")
        elif state == "disconnected":
            lines.append(f"{name}: disconnected.")
        else:
            lines.append(f"{name}: {state}.")
    return "\n".join(lines)


def _fmt_bytes(size: int) -> str:
    if size >= _GIB:
        return f"{size / _GIB:.1f} GiB"
    return f"{size / (1024 ** 2):.0f} MiB"


def processes_report() -> str:
    info = processes_info()
    if not info.get("ok"):
        return f"I couldn't read running processes on this machine: {info['error']}"
    rows = info.get("processes") or []
    total = info.get("total") or len(rows)
    lines = [
        "Here are the top processes by CPU from a real ps snapshot "
        f"({total} processes on this machine; CPU% is ps's process-lifetime "
        "average):"
    ]
    for i, row in enumerate(rows, 1):
        command = str(row.get("command") or "?").strip()
        lines.append(
            f"{i}. {command} (pid {row['pid']}) — {row['cpu']:.1f}% CPU, "
            f"{row['mem']:.1f}% RAM ({_fmt_bytes(int(row.get('rss') or 0))})")
    if not rows:
        lines.append("ps returned no process rows.")
    return "\n".join(lines)


def report(topics_: list[str]) -> str:
    parts: list[str] = []
    if "specs" in topics_:
        parts.append(specs_report())
    if "bluetooth" in topics_:
        parts.append(bluetooth_report())
    if "wifi" in topics_:
        parts.append(wifi_report())
    if "processes" in topics_:
        parts.append(processes_report())
    return "\n\n".join(parts) or "I don't have a local system query to run."
