#!/usr/bin/env python3
"""
bcstream - Stream a Linux audio device (or an output's monitor) to Broadcastify.

Broadcastify feeds are Icecast mount points. This program captures audio from
PulseAudio / PipeWire, encodes it with ffmpeg (MP3, mono, 16 kbps, 22050 Hz)
and sends it to the Icecast server.

Everything (config, logs, status) is stored in the folder this script lives in,
so you can copy the script into several folders to run several feeds at once.

Usage:
    python3 bcstream.py            interactive menu (first run = setup wizard)
    python3 bcstream.py --setup    run the setup wizard again
    python3 bcstream.py --list     list audio devices and exit
    python3 bcstream.py --run      stream with saved settings, no prompts
                                   (this is what the autostart service runs)
"""

import argparse
import fcntl
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

VERSION = "1.1.0"

# ---------------------------------------------------------------------------
# Paths: everything lives next to the script
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "bcstream.conf"
LOG_FILE = APP_DIR / "bcstream.log"
STATUS_FILE = APP_DIR / ".bcstream.status"
LOCK_FILE = APP_DIR / ".bcstream.lock"

# Broadcastify recommended audio settings
AUDIO_CHANNELS = 1
AUDIO_BITRATE = "16k"
AUDIO_RATE = 22050
# Optional Hi-Fi mode (chosen during setup)
HIFI_BITRATE = "128k"
HIFI_RATE = 44100


def audio_settings(cfg):
    """Returns (sample_rate, bitrate) for this config."""
    return (HIFI_RATE, HIFI_BITRATE) if cfg.get("hifi") else (AUDIO_RATE, AUDIO_BITRATE)


def audio_summary(cfg):
    rate, br = audio_settings(cfg)
    mode = "Hi-Fi" if cfg.get("hifi") else "Standard"
    return f"{mode}: MP3, mono, {br}bps, {rate} Hz"

DEFAULT_CONFIG = {
    "host": "",
    "port": 80,
    "mount": "",
    "password": "",
    "username": "source",          # Icecast source user (Broadcastify uses "source")
    "stream_name": "Broadcastify Feed",
    "device": "",                  # PulseAudio/PipeWire source name
    "device_description": "",
    "autostart": False,
    "hifi": False,                 # True = 44100 Hz / 128 kbps instead of 22050 Hz / 16 kbps
    "legacy_icecast": False,       # True = SOURCE login (older Icecast servers), set automatically
}

# ---------------------------------------------------------------------------
# Terminal helpers
# ---------------------------------------------------------------------------
IS_TTY = sys.stdout.isatty()
USE_COLOR = IS_TTY and os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"
try:
    "♥♡█░⠋".encode(sys.stdout.encoding or "ascii")
    UNICODE = True
except (UnicodeEncodeError, LookupError):
    UNICODE = False


def _c(code):
    return f"\033[{code}m" if USE_COLOR else ""


RESET, BOLD, DIM = _c(0), _c(1), _c(2)
RED, GREEN, YELLOW, BLUE, CYAN = _c(31), _c(32), _c(33), _c(34), _c(36)

HEART_ON = "♥" if UNICODE else "*"
HEART_OFF = "♡" if UNICODE else "o"
OK_MARK = "✔" if UNICODE else "OK"
ERR_MARK = "✖" if UNICODE else "!!"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if UNICODE else "|/-\\"
BAR_FULL = "█" if UNICODE else "#"
BAR_EMPTY = "░" if UNICODE else "."

_print_lock = threading.Lock()
_status_line_active = False


def clear_status_line():
    global _status_line_active
    if _status_line_active and IS_TTY:
        sys.stdout.write("\r\033[2K")
        sys.stdout.flush()
    _status_line_active = False


def say(msg="", color="", end="\n"):
    """Print a normal message (clears the heartbeat line first)."""
    with _print_lock:
        clear_status_line()
        try:
            sys.stdout.write(f"{color}{msg}{RESET if color else ''}{end}")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            pass


def status_line(text):
    """Draw/replace the single live heartbeat line (TTY only)."""
    global _status_line_active
    if not IS_TTY:
        return
    with _print_lock:
        sys.stdout.write("\r\033[2K" + text)
        sys.stdout.flush()
        _status_line_active = True


def ts():
    return time.strftime("%H:%M:%S")


def info(msg):
    log.info(msg)
    say(f"{DIM}[{ts()}]{RESET} {msg}")


def success(msg):
    log.info(msg)
    say(f"{DIM}[{ts()}]{RESET} {GREEN}{OK_MARK} {msg}{RESET}")


def warn(msg):
    log.warning(msg)
    say(f"{DIM}[{ts()}]{RESET} {YELLOW}! {msg}{RESET}")


def error(msg):
    log.error(msg)
    say(f"{DIM}[{ts()}]{RESET} {RED}{ERR_MARK} {msg}{RESET}")


def ask(prompt, default=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    try:
        val = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        print()
        sys.exit(0)
    return val if val else ("" if default is None else str(default))


def ask_yes_no(prompt, default=True):
    d = "Y/n" if default else "y/N"
    while True:
        val = ask(f"{prompt} ({d})").lower()
        if val == "":
            return default
        if val in ("y", "yes"):
            return True
        if val in ("n", "no"):
            return False
        say("  Please answer y or n.", YELLOW)


def ask_number(prompt, lo, hi, allow=()):
    """Ask for a number in [lo, hi] or one of the extra letters in `allow`."""
    while True:
        val = ask(prompt).lower()
        if val in allow:
            return val
        if val.isdigit() and lo <= int(val) <= hi:
            return int(val)
        extra = (" or " + "/".join(allow)) if allow else ""
        say(f"  Please enter a number from {lo} to {hi}{extra}.", YELLOW)


def human_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_time(sec):
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


def level_meter(db, width=12):
    """Turn an RMS dB value into a small bar.  -60 dB = empty, 0 dB = full."""
    if db is None:
        return f"[{BAR_EMPTY * width}]  -- dB"
    frac = max(0.0, min(1.0, (db + 60) / 60))
    filled = int(round(frac * width))
    color = GREEN if db < -12 else (YELLOW if db < -3 else RED)
    bar = f"{color}{BAR_FULL * filled}{RESET}{DIM}{BAR_EMPTY * (width - filled)}{RESET}"
    label = "-inf" if db <= -99 else f"{db:5.1f}"
    return f"[{bar}] {label} dB"


# ---------------------------------------------------------------------------
# Logging (file in the app folder, rotated)
# ---------------------------------------------------------------------------
log = logging.getLogger("bcstream")


def setup_logging():
    log.setLevel(logging.INFO)
    try:
        h = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        log.addHandler(h)
    except OSError as e:
        print(f"Warning: cannot write log file {LOG_FILE}: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text()))
        except (OSError, ValueError) as e:
            error(f"Could not read {CONFIG_FILE.name}: {e}")
            sys.exit(1)
    return cfg


def save_config(cfg):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.chmod(tmp, 0o600)          # contains the stream password
    tmp.replace(CONFIG_FILE)
    log.info("Configuration saved")


def config_complete(cfg):
    return all([cfg.get("host"), cfg.get("port"), cfg.get("mount"), cfg.get("password")])


def masked_url(cfg):
    return f"icecast://{cfg['host']}:{cfg['port']}{cfg['mount']}"


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
def check_dependencies(interactive=True):
    missing = []
    if not shutil.which("ffmpeg"):
        missing.append(("ffmpeg", "ffmpeg"))
    if not shutil.which("pactl"):
        missing.append(("pactl", "pulseaudio-utils"))
    if not missing:
        return True
    names = ", ".join(m[0] for m in missing)
    pkgs = " ".join(m[1] for m in missing)
    error(f"Missing required program(s): {names}")
    cmd = f"sudo apt-get install -y {pkgs}"
    if not interactive:
        error(f"Install with:  {cmd}")
        return False
    if ask_yes_no(f"Install them now with '{cmd}'?", True):
        rc = subprocess.call(["sudo", "apt-get", "install", "-y", *pkgs.split()])
        if rc == 0 and all(shutil.which(m[0]) for m in missing):
            success("Dependencies installed")
            return True
        error("Installation failed. Please install the packages manually and try again.")
    return False


# ---------------------------------------------------------------------------
# Audio devices (PulseAudio / PipeWire via pactl)
# ---------------------------------------------------------------------------
def _pactl(*args):
    env = dict(os.environ, LC_ALL="C")
    return subprocess.run(["pactl", *args], capture_output=True, text=True, env=env, timeout=10)


def list_sources():
    """Return (sources, default_name).  Each source is a dict."""
    r = _pactl("list", "sources")
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"Could not talk to the audio server (PulseAudio/PipeWire): {msg}")
    sources, cur = [], None
    for line in r.stdout.splitlines():
        if line.startswith("Source #"):
            cur = {"index": line.split("#", 1)[1].strip(), "name": "", "description": "",
                   "state": "", "monitor_of": "n/a", "spec": ""}
            sources.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        for key, field in (("Name:", "name"), ("Description:", "description"),
                           ("State:", "state"), ("Monitor of Sink:", "monitor_of"),
                           ("Sample Specification:", "spec")):
            if s.startswith(key) and not cur.get(f"_{field}"):
                cur[field] = s[len(key):].strip()
                cur[f"_{field}"] = True
    for src in sources:
        src["is_monitor"] = src["monitor_of"] != "n/a" or src["name"].endswith(".monitor")

    default = ""
    r = _pactl("get-default-source")
    if r.returncode == 0:
        default = r.stdout.strip()
    else:
        r = _pactl("info")
        for line in r.stdout.splitlines():
            if line.startswith("Default Source:"):
                default = line.split(":", 1)[1].strip()
    return sources, default


def source_exists(name):
    try:
        sources, _ = list_sources()
    except Exception:
        return None          # unknown (audio server not reachable)
    return any(s["name"] == name for s in sources)


def print_device_list(sources, default, current=""):
    inputs = [s for s in sources if not s["is_monitor"]]
    monitors = [s for s in sources if s["is_monitor"]]
    numbered = []
    width = max([len(s["description"] or s["name"]) for s in sources] + [20])
    width = min(width, 55)

    def show(group):
        for s in group:
            numbered.append(s)
            n = len(numbered)
            desc = (s["description"] or s["name"])[:width]
            tags = []
            state = s["state"].lower()
            if state:
                tags.append(GREEN + state + RESET if state == "running" else DIM + state + RESET)
            if s["name"] == default:
                tags.append(CYAN + "default" + RESET)
            if s["name"] == current:
                tags.append(BOLD + YELLOW + "selected" + RESET)
            say(f"  {BOLD}{n:>2}){RESET} {desc:<{width}}  {' '.join(tags)}")
            say(f"      {DIM}{s['name']}{RESET}")

    say(f"\n{BOLD}{BLUE}INPUT DEVICES{RESET} {DIM}(microphones, line-in, USB sound cards){RESET}")
    if inputs:
        show(inputs)
    else:
        say("   (none found)", DIM)
    say(f"\n{BOLD}{BLUE}OUTPUT MONITORS{RESET} {DIM}(captures whatever is playing on that output){RESET}")
    if monitors:
        show(monitors)
    else:
        say("   (none found)", DIM)
    return numbered


def choose_device(cfg):
    """Interactive numbered device picker. Returns True if a device was chosen."""
    while True:
        try:
            sources, default = list_sources()
        except Exception as e:
            error(str(e))
            say("Make sure you are running this as your normal desktop user (not root) and that\n"
                "PulseAudio or PipeWire is running ('pactl info' should work).")
            return False
        if not sources:
            error("No audio devices were found.")
            if ask_yes_no("Scan again?", True):
                continue
            return False
        numbered = print_device_list(sources, default, cfg.get("device", ""))
        say(f"\n  {DIM}r = rescan, 0 = cancel{RESET}")
        choice = ask_number("Enter the number of the device to stream", 0, len(numbered), allow=("r",))
        if choice == "r":
            continue
        if choice == 0:
            return False
        dev = numbered[choice - 1]
        cfg["device"] = dev["name"]
        cfg["device_description"] = dev["description"] or dev["name"]
        success(f"Selected: {cfg['device_description']}")
        if ask_yes_no("Check the audio level on this device for 5 seconds?", False):
            test_device_level(dev["name"])
            if not ask_yes_no("Keep this device?", True):
                continue
        return True


def test_device_level(device, seconds=5):
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "level+info", "-nostats",
           "-f", "pulse", "-i", device, "-t", str(seconds),
           "-af", meter_filter(AUDIO_RATE), "-f", "null", "-"]
    say(f"  Listening to the device for {seconds} seconds...")
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             errors="replace")
    except OSError as e:
        error(f"Could not run ffmpeg: {e}")
        return
    peak, last_err = None, ""
    for line in p.stderr:
        m = RMS_RE.search(line)
        if m:
            db = parse_db(m.group(1))
            if db is not None:
                peak = db if peak is None else max(peak, db)
            status_line(f"  Level {level_meter(db)}")
        elif "[error]" in line or "[fatal]" in line:
            last_err = line.strip()
    p.wait()
    clear_status_line()
    if p.returncode != 0:
        error(f"Level test failed: {friendly_error([last_err]) or last_err}")
    elif peak is None or peak < -55:
        warn("Very little or no audio detected. That's fine if the device is quiet right now,\n"
             "  otherwise check volume/mute in your sound settings (or pavucontrol).")
    else:
        success(f"Audio detected (loudest moment {peak:.1f} dB)")


# ---------------------------------------------------------------------------
# Setup wizard
# ---------------------------------------------------------------------------
def setup_server(cfg):
    say(f"\n{BOLD}Broadcastify / Icecast server settings{RESET}")
    say(f"{DIM}Find these on your feed's 'Technicals' page at broadcastify.com.\n"
        f"Press Enter to keep the value shown in [brackets].{RESET}\n")

    while True:
        raw = ask("Server URL (e.g. audio9.broadcastify.com)", cfg.get("host") or None)
        if not raw:
            say("  The server address is required.", YELLOW)
            continue
        # Accept full URLs like http://audio9.broadcastify.com:80/abc123
        url = raw if "://" in raw else "http://" + raw
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            url_port = parts.port
        except ValueError:
            host, url_port = "", None
        if not host or " " in host:
            say("  That doesn't look like a valid server address.", YELLOW)
            continue
        cfg["host"] = host
        # Broadcastify runs older Icecast servers that need the legacy SOURCE login
        cfg["legacy_icecast"] = host.lower().endswith("broadcastify.com")
        if url_port:
            cfg["port"] = url_port
        if parts.path and parts.path != "/":
            cfg["mount"] = parts.path
        break

    while True:
        p = ask("Port", cfg.get("port") or 80)
        if p.isdigit() and 1 <= int(p) <= 65535:
            cfg["port"] = int(p)
            break
        say("  Port must be a number between 1 and 65535.", YELLOW)

    while True:
        m = ask("Mount point (e.g. /abc123xyz)", cfg.get("mount") or None)
        m = m.strip()
        if not m:
            say("  The mount point is required.", YELLOW)
            continue
        cfg["mount"] = m if m.startswith("/") else "/" + m
        break

    while True:
        current = cfg.get("password")
        hint = "keep current" if current else None
        pw = ask("Password (shown as you type)", hint)
        if pw == "keep current" and current:
            break
        if pw:
            cfg["password"] = pw
            break
        say("  The password is required.", YELLOW)

    name = ask("Feed name (optional, sent to the server)", cfg.get("stream_name") or "Broadcastify Feed")
    cfg["stream_name"] = name or "Broadcastify Feed"

    say(f"\n{BOLD}Audio quality{RESET}")
    say(f"  {DIM}Standard = Broadcastify's recommended 16 kbps, 22050 Hz (mono)\n"
        f"  Hi-Fi    = 128 kbps, 44100 Hz (mono){RESET}")
    say(f"  {YELLOW}! Warning: a Hi-Fi stream is technically unsupported by Broadcastify.\n"
        f"    Only use it if you have a high quality audio feed from the source.{RESET}")
    cfg["hifi"] = ask_yes_no("Enable the Hi-Fi stream?", bool(cfg.get("hifi")))
    if cfg["hifi"]:
        warn("Hi-Fi enabled (unsupported by Broadcastify - use only with a high quality source).")
    save_config(cfg)
    success(f"Server set to {masked_url(cfg)}")


def first_run_setup(cfg):
    banner()
    say(f"{BOLD}Welcome! Let's set up this stream.{RESET}")
    say(f"Settings will be saved in: {CYAN}{APP_DIR}{RESET}\n")
    setup_server(cfg)
    say(f"\n{BOLD}Choose the audio source to stream{RESET}")
    if choose_device(cfg):
        save_config(cfg)
    else:
        warn("No device selected. You can choose one later from the menu.")
    say(f"\n{BOLD}Start on boot{RESET}")
    if cfg.get("device") and ask_yes_no(
            "Start this stream automatically when the computer boots or reboots?", False):
        enable_autostart(cfg)
    else:
        cfg["autostart"] = False
        save_config(cfg)
    say("")


# ---------------------------------------------------------------------------
# ffmpeg streaming
# ---------------------------------------------------------------------------
# Audio level meter: measure RMS in 0.1 s blocks and print it to ffmpeg's log.
def meter_filter(rate):
    return METER_FILTER.replace("RATE", str(rate)).replace("BLOCK", str(rate // 10))


METER_FILTER = ("aresample=RATE,aformat=channel_layouts=mono,asetnsamples=n=BLOCK:p=0,"
                "astats=metadata=1:reset=1,"
                "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level")
RMS_RE = re.compile(r"lavfi\.astats\.Overall\.RMS_level=(\S+)")


def parse_db(s):
    try:
        v = float(s)
    except ValueError:
        return -100.0 if "inf" in s else None
    return max(v, -100.0)


def build_ffmpeg_cmd(cfg, with_meter=True):
    user = quote(cfg.get("username") or "source", safe="")
    pw = quote(cfg["password"], safe="")
    mount = cfg["mount"] if cfg["mount"].startswith("/") else "/" + cfg["mount"]
    url = f"icecast://{user}:{pw}@{cfg['host']}:{int(cfg['port'])}{quote(mount, safe='/')}"
    rate, bitrate = audio_settings(cfg)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "level+info", "-nostats",
           "-progress", "pipe:1",
           "-f", "pulse", "-name", "bcstream", "-stream_name", f"Broadcastify: {APP_DIR.name}",
           "-i", cfg["device"]]
    if with_meter:
        cmd += ["-af", meter_filter(rate)]
    cmd += ["-ac", str(AUDIO_CHANNELS), "-ar", str(rate),
            "-c:a", "libmp3lame", "-b:a", bitrate,
            "-write_xing", "0", "-id3v2_version", "0",
            "-content_type", "audio/mpeg",
            "-ice_name", cfg.get("stream_name") or "Broadcastify Feed",
            "-ice_public", "0",
            "-legacy_icecast", "1" if cfg.get("legacy_icecast") else "0",
            "-f", "mp3", url]
    return cmd


ERROR_HINTS = [
    # (pattern, friendly message) - first match wins, checked against error lines
    (r"\[pulse.*(No such entity|No such file)|pa_stream_connect_record.*failed|"
     r"Error opening input",
     "Audio device not found. It may be unplugged or renamed - choose the device again from the menu."),
    (r"\[pulse.*(Connection refused|Access denied|failed)|pa_context_connect",
     "Could not connect to the audio server (PulseAudio/PipeWire). Is a user audio session running?"),
    (r"401|Unauthorized",
     "Server rejected the login (401 Unauthorized). Check the password and mount point."),
    (r"403|Forbidden",
     "Server refused the stream (403 Forbidden). The mount point may already be in use by "
     "another source, or the mount is not allowed."),
    (r"404|Not Found",
     "Mount point not found on the server (404). Check the mount point."),
    (r"Name or service not known|Temporary failure in name resolution|Failed to resolve|"
     r"No address associated|nodename nor servname",
     "Could not find the server. Check the server URL and your internet connection."),
    (r"Connection refused",
     "Connection refused by the server. Check the server URL and port."),
    (r"timed out|Timeout|ETIMEDOUT",
     "Connection to the server timed out. Check your internet connection and the port."),
    (r"Network is unreachable|No route to host",
     "Network is unreachable. Check your internet connection."),
    (r"Error opening output.*(End of file|Connection reset|Invalid data)",
     "The server closed the connection during login. Check the mount point and password, and "
     "make sure the feed is active on Broadcastify."),
    (r"Broken pipe|Connection reset|End of file|Error writing trailer|Error in the pull function",
     "Lost the connection to the server."),
    (r"Unknown encoder|libmp3lame",
     "This ffmpeg build has no MP3 encoder. Install the Ubuntu 'ffmpeg' package."),
]


def friendly_error(lines):
    text = "\n".join(lines)
    for pat, msg in ERROR_HINTS:
        if re.search(pat, text, re.IGNORECASE):
            return msg
    return ""


class StatusWriter:
    """Writes a tiny JSON status file so the menu can show a background stream's heartbeat."""

    def __init__(self):
        self.last = 0

    def write(self, state, force=False, **data):
        now = time.time()
        if not force and now - self.last < 2:
            return
        self.last = now
        try:
            tmp = STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"state": state, "time": now, "pid": os.getpid(), **data}))
            tmp.replace(STATUS_FILE)
        except OSError:
            pass


class StreamSession:
    """Runs a single ffmpeg process and reports what happens."""

    CONNECT_TIMEOUT = 30   # seconds without audio reaching the server -> give up
    STALL_TIMEOUT = 20     # seconds without progress after connecting -> restart

    def __init__(self, cfg, with_meter, status, stop_event):
        self.cfg = cfg
        self.with_meter = with_meter
        self.status = status
        self.stop_event = stop_event
        self.out_time = 0.0
        self.total_size = 0
        self.level = None
        self.err_lines = []
        self.connected = False
        self.connected_at = None

    def _read_progress(self, pipe):
        for line in pipe:
            key, _, val = line.strip().partition("=")
            if key == "out_time_us" and val.isdigit():
                self.out_time = int(val) / 1_000_000
            elif key == "total_size" and val.isdigit():
                self.total_size = int(val)

    def _read_stderr(self, pipe):
        for line in pipe:
            m = RMS_RE.search(line)
            if m:
                self.level = parse_db(m.group(1))
                continue
            # Never let the stream password reach the log or the screen
            line = re.sub(r"(icecast://[^:/@\s]+):[^@\s]*@", r"\1:***@", line)
            low = line.lower()
            if "guessed channel layout" in low:
                continue
            if "[error]" in low or "[fatal]" in low or "[warning]" in low:
                clean = re.sub(r"^\[[^\]]*@ 0x[0-9a-f]+\] ", "", line.strip())
                if "[warning]" in low:
                    log.warning("ffmpeg: %s", clean)
                else:
                    log.error("ffmpeg: %s", clean)
                self.err_lines.append(line.strip())
                self.err_lines = self.err_lines[-30:]

    def run(self, interactive):
        """Returns (uptime_seconds, reason_message, meter_failed)."""
        cmd = build_ffmpeg_cmd(self.cfg, self.with_meter)
        info(f"Connecting to {masked_url(self.cfg)} ...")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, errors="replace", start_new_session=True)
        except OSError as e:
            return 0, f"Could not start ffmpeg: {e}", False

        t1 = threading.Thread(target=self._read_progress, args=(proc.stdout,), daemon=True)
        t2 = threading.Thread(target=self._read_stderr, args=(proc.stderr,), daemon=True)
        t1.start()
        t2.start()

        started = time.time()
        last_progress_val, last_progress_at = 0.0, started
        last_log_heartbeat = started
        tick = 0
        reason = ""
        try:
            while proc.poll() is None:
                if self.stop_event.is_set():
                    reason = "stopped"
                    break
                time.sleep(0.25)
                tick += 1
                now = time.time()

                if not self.connected and self.out_time > 0:
                    self.connected = True
                    self.connected_at = now
                    if self.cfg.get("legacy_icecast") != load_config().get("legacy_icecast"):
                        saved = load_config()
                        saved["legacy_icecast"] = self.cfg.get("legacy_icecast")
                        save_config(saved)
                        log.info("Remembering login method: %s",
                                 "legacy SOURCE" if self.cfg.get("legacy_icecast") else "PUT")
                    success(f"Streaming connected successfully -> {masked_url(self.cfg)}")
                    if interactive:
                        say(f"  {DIM}Press Ctrl+C to stop streaming.{RESET}")

                if self.out_time != last_progress_val:
                    last_progress_val, last_progress_at = self.out_time, now

                if not self.connected:
                    if now - started > self.CONNECT_TIMEOUT:
                        reason = ("Timed out waiting for the stream to start. The server did not "
                                  "accept the connection, or the audio device sent no data.")
                        break
                    status_line(f"  {YELLOW}{SPINNER[tick % len(SPINNER)]}{RESET} Connecting...")
                    self.status.write("connecting")
                    continue

                if now - last_progress_at > self.STALL_TIMEOUT:
                    reason = "Audio input stalled (no audio data for 20 seconds)."
                    break

                uptime = now - self.connected_at
                beat = (tick // 2) % 2 == 0
                heart = f"{RED}{BOLD}{HEART_ON}{RESET}" if beat else f"{RED}{HEART_OFF}{RESET}"
                meter = f"  Level {level_meter(self.level)}" if self.with_meter else ""
                status_line(f"  {heart} {GREEN}{BOLD}LIVE{RESET}  {human_time(uptime)}  "
                            f"{DIM}sent{RESET} {human_bytes(self.total_size)}{meter}")
                self.status.write("live", uptime=uptime, bytes=self.total_size, level=self.level,
                                  device=self.cfg.get("device_description"),
                                  server=masked_url(self.cfg))
                if not interactive and now - last_log_heartbeat > 600:
                    last_log_heartbeat = now
                    lvl = f", level {self.level:.1f} dB" if self.level is not None else ""
                    info(f"{HEART_ON} still streaming - up {human_time(uptime)}, "
                         f"sent {human_bytes(self.total_size)}{lvl}")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
            t2.join(timeout=2)
            clear_status_line()

        uptime = (time.time() - self.connected_at) if self.connected_at else 0
        if reason == "stopped":
            return uptime, "stopped", False
        meter_failed = self.with_meter and not self.connected and any(
            re.search(r"filter|Option not found|No such filter|Error (initializing|reinitializing)",
                      l, re.I) for l in self.err_lines)
        if not reason:
            reason = friendly_error(self.err_lines)
            if not reason:
                last = next((l for l in reversed(self.err_lines) if "[warning]" not in l), "")
                reason = f"ffmpeg exited (code {proc.returncode})" + (f": {last}" if last else "")
        return uptime, reason, meter_failed


def acquire_lock():
    """One stream per folder. Returns an open file handle, or None if already locked."""
    fh = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def stream_forever(cfg, interactive):
    """Stream, reconnecting automatically, until Ctrl+C / SIGTERM."""
    if not config_complete(cfg):
        error("Server settings are incomplete. Run the program interactively to set them up.")
        return 2
    if not cfg.get("device"):
        error("No audio device selected. Run the program interactively and choose one.")
        return 2

    lock = acquire_lock()
    if lock is None:
        error("A stream from this folder is already running "
              "(probably the autostart service). Stop it first, or watch it from the menu.")
        return 3

    stop_event = threading.Event()
    status = StatusWriter()

    def on_term(signum, frame):
        stop_event.set()
    old_term = signal.signal(signal.SIGTERM, on_term)

    info(f"bcstream {VERSION} | folder: {APP_DIR}")
    info(f"Device: {cfg.get('device_description') or cfg['device']}")
    info(f"Audio : {audio_summary(cfg)}")

    backoff = 5
    with_meter = True
    tried_methods = set()     # Icecast login methods tried since the last good connection
    try:
        while not stop_event.is_set():
            exists = source_exists(cfg["device"])
            if exists is False:
                warn(f"Audio device '{cfg['device']}' is not listed right now (unplugged?). "
                     "Trying anyway...")
            session = StreamSession(cfg, with_meter, status, stop_event)
            try:
                uptime, reason, meter_failed = session.run(interactive)
            except KeyboardInterrupt:
                stop_event.set()
                break
            if reason == "stopped" or stop_event.is_set():
                break
            if meter_failed:
                warn("Level meter isn't supported by this ffmpeg version - continuing without it.")
                with_meter = False
                continue
            legacy = bool(cfg.get("legacy_icecast"))
            if session.connected:
                tried_methods.clear()
            elif any(re.search(r"Error opening output.*(End of file|Connection reset|Invalid data)",
                               l, re.I) for l in session.err_lines):
                # The server hung up during login. Older Icecast servers (e.g. Broadcastify's)
                # only understand the legacy SOURCE login, newer ones prefer PUT: try the other.
                tried_methods.add(legacy)
                if (not legacy) not in tried_methods:
                    cfg["legacy_icecast"] = not legacy
                    warn("Server closed the connection during login. Retrying with the "
                         f"{'legacy SOURCE' if not legacy else 'standard PUT'} login method...")
                    continue
            if uptime:
                error(f"Stream stopped after {human_time(uptime)}: {reason}")
            else:
                error(reason)
            if uptime > 120:
                backoff = 5
            status.write("reconnecting", force=True, reason=reason)
            # Wait before reconnecting (with a visible countdown)
            end = time.time() + backoff
            while time.time() < end and not stop_event.is_set():
                status_line(f"  {YELLOW}Reconnecting in {int(end - time.time()) + 1}s...{RESET}"
                            f"  {DIM}(Ctrl+C to stop){RESET}")
                time.sleep(0.25)
            clear_status_line()
            backoff = min(backoff * 2, 60)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, old_term)
        status.write("stopped", force=True)
        clear_status_line()
        info("Streaming stopped.")
        lock.close()
    return 0


# ---------------------------------------------------------------------------
# Autostart (systemd user service, one per folder)
# ---------------------------------------------------------------------------
def service_name():
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", APP_DIR.name).strip("-")[:30] or "stream"
    h = hashlib.sha1(str(APP_DIR).encode()).hexdigest()[:6]
    return f"bcstream-{slug}-{h}.service"


def service_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "systemd" / "user" / service_name()


def systemctl(*args, check=False):
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r


def service_state():
    """Returns (installed, enabled, active) for this folder's service."""
    if not shutil.which("systemctl"):
        return False, False, False
    installed = service_path().exists()
    enabled = systemctl("is-enabled", service_name()).stdout.strip() == "enabled"
    active = systemctl("is-active", service_name()).stdout.strip() == "active"
    return installed, enabled, active


def enable_linger():
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if not user:
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
    r = subprocess.run(["loginctl", "show-user", user, "-p", "Linger"], capture_output=True, text=True)
    if "Linger=yes" in r.stdout:
        return True
    info("Allowing your user services to start at boot without logging in (loginctl enable-linger)...")
    if subprocess.run(["loginctl", "enable-linger", user], capture_output=True).returncode == 0:
        return True
    info("That needs administrator rights - you may be asked for your password.")
    return subprocess.call(["sudo", "loginctl", "enable-linger", user]) == 0


def ensure_audio_group():
    """Before anyone logs in, sound hardware is only accessible to members of 'audio'."""
    import grp
    import pwd
    if os.geteuid() == 0:
        return
    user = pwd.getpwuid(os.getuid()).pw_name
    try:
        members = grp.getgrnam("audio").gr_mem
        gid = grp.getgrnam("audio").gr_gid
    except KeyError:
        return
    if user in members or gid in os.getgroups() or pwd.getpwnam(user).pw_gid == gid:
        return
    say(f"\n{YELLOW}To capture sound cards at boot before anyone logs in, your user needs to be "
        f"in the 'audio' group.{RESET}")
    say(f"{DIM}(Not needed if this computer logs in automatically, or for monitors of virtual "
        f"outputs.){RESET}")
    if ask_yes_no(f"Add '{user}' to the audio group now? (uses sudo, applies after reboot)", True):
        if subprocess.call(["sudo", "usermod", "-aG", "audio", user]) == 0:
            success("Added to the audio group. It takes effect after the next reboot.")
        else:
            warn(f"Could not change groups. Run manually: sudo usermod -aG audio {user}")


def enable_autostart(cfg, start_now=None):
    if not shutil.which("systemctl"):
        error("systemd was not found, so autostart cannot be set up on this system.")
        return False
    if os.geteuid() == 0:
        warn("You are running as root. Audio servers run per user, so autostart should be set up "
             "as the normal user who owns the audio devices.")
    unit = f"""[Unit]
Description=Broadcastify stream ({APP_DIR})
After=pipewire.service pipewire-pulse.service pulseaudio.service sound.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={APP_DIR}
ExecStart="{sys.executable}" -u "{Path(__file__).resolve()}" --run
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    try:
        service_path().parent.mkdir(parents=True, exist_ok=True)
        service_path().write_text(unit)
        systemctl("daemon-reload", check=True)
        systemctl("enable", service_name(), check=True)
    except (OSError, RuntimeError) as e:
        error(f"Could not install the autostart service: {e}")
        return False
    if not enable_linger():
        warn("Could not enable 'linger'. The stream will start when you log in, "
             "but not at boot before login. Fix with: sudo loginctl enable-linger $USER")
    ensure_audio_group()
    cfg["autostart"] = True
    save_config(cfg)
    success(f"Autostart enabled (service: {service_name()})")

    if start_now is None:
        start_now = ask_yes_no("Start the background stream now?", True)
    if start_now:
        r = systemctl("restart", service_name())
        if r.returncode == 0:
            success("Background stream started.")
        else:
            error(f"Could not start the service: {(r.stderr or r.stdout).strip()}")
    else:
        info("The stream will start automatically at the next boot.")
    return True


def disable_autostart(cfg):
    if shutil.which("systemctl"):
        systemctl("disable", "--now", service_name())
        try:
            service_path().unlink()
        except FileNotFoundError:
            pass
        systemctl("daemon-reload")
    cfg["autostart"] = False
    save_config(cfg)
    success("Autostart disabled and background stream stopped.")


def watch_background():
    """Show the heartbeat of the background (service) stream using its status file."""
    say(f"\n{DIM}Watching the background stream. Press Ctrl+C to return to the menu.{RESET}\n")
    tick = 0
    try:
        while True:
            tick += 1
            try:
                st = json.loads(STATUS_FILE.read_text())
            except (OSError, ValueError):
                st = {}
            age = time.time() - st.get("time", 0)
            state = st.get("state", "unknown")
            if age > 15 and state != "stopped":
                status_line(f"  {YELLOW}No recent status from the background stream "
                            f"(last update {int(age)}s ago).{RESET}")
            elif state == "live":
                beat = (tick // 2) % 2 == 0
                heart = f"{RED}{BOLD}{HEART_ON}{RESET}" if beat else f"{RED}{HEART_OFF}{RESET}"
                status_line(f"  {heart} {GREEN}{BOLD}LIVE{RESET}  {human_time(st.get('uptime', 0))}  "
                            f"{DIM}sent{RESET} {human_bytes(st.get('bytes', 0))}  "
                            f"Level {level_meter(st.get('level'))}")
            elif state == "reconnecting":
                status_line(f"  {YELLOW}Reconnecting - {st.get('reason', '')}{RESET}"[:200])
            else:
                status_line(f"  {YELLOW}{SPINNER[tick % len(SPINNER)]}{RESET} {state}")
            time.sleep(0.25)
    except KeyboardInterrupt:
        clear_status_line()
        say("")


def autostart_menu(cfg):
    while True:
        installed, enabled, active = service_state()
        say(f"\n{BOLD}Autostart on boot{RESET}  ({service_name()})")
        state = (GREEN + "enabled" + RESET) if enabled else (DIM + "disabled" + RESET)
        run = (GREEN + "running" + RESET) if active else (DIM + "not running" + RESET)
        say(f"  Status: {state}, background stream {run}\n")
        if enabled:
            say("  1) Disable autostart (and stop background stream)")
        else:
            say("  1) Enable autostart on boot")
        say("  2) Start / restart background stream")
        say("  3) Stop background stream")
        say("  4) Watch background stream (live heartbeat)")
        say("  5) Show service log (last 40 lines)")
        say("  0) Back")
        c = ask_number("Choose an option", 0, 5)
        if c == 0:
            return
        if c == 1:
            if enabled:
                disable_autostart(cfg)
            elif not cfg.get("device") or not config_complete(cfg):
                error("Set up the server and choose a device first.")
            else:
                enable_autostart(cfg)
        elif c == 2:
            if not installed:
                error("Autostart service is not installed. Enable it first.")
                continue
            r = systemctl("restart", service_name())
            (success("Background stream (re)started.") if r.returncode == 0
             else error((r.stderr or r.stdout).strip()))
        elif c == 3:
            systemctl("stop", service_name())
            success("Background stream stopped (it will start again at next boot if enabled).")
        elif c == 4:
            if not active:
                warn("The background stream is not running.")
            watch_background()
        elif c == 5:
            subprocess.call(["journalctl", "--user", "-u", service_name(), "-n", "40",
                             "--no-pager", "-o", "cat"])


def restart_service_if_running():
    _, _, active = service_state()
    if active and ask_yes_no("The background stream is running. Restart it to use the new settings?",
                             True):
        systemctl("restart", service_name())
        success("Background stream restarted.")


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------
def banner():
    say(f"\n{BOLD}{CYAN}=== Broadcastify Streamer {VERSION} ==={RESET}")


def main_menu(cfg):
    while True:
        banner()
        _, enabled, active = service_state()
        say(f"  Folder   : {APP_DIR}")
        say(f"  Server   : {masked_url(cfg) if config_complete(cfg) else YELLOW + 'not set' + RESET}")
        say(f"  Device   : {cfg.get('device_description') or YELLOW + 'not selected' + RESET}")
        say(f"  Audio    : {audio_summary(cfg)}")
        auto = (GREEN + "enabled" + RESET) if enabled else (DIM + "disabled" + RESET)
        bg = f" - background stream {GREEN}running{RESET}" if active else ""
        say(f"  Autostart: {auto}{bg}\n")
        say("  1) Start streaming (in this terminal)")
        say("  2) Choose audio device")
        say("  3) Edit server settings / audio quality")
        say("  4) Autostart / background stream")
        say("  5) Show recent log")
        say("  0) Exit")
        c = ask_number("Choose an option", 0, 5)
        if c == 0:
            return 0
        if c == 1:
            if active:
                warn("This stream is already running in the background (autostart service).")
                if ask_yes_no("Watch its heartbeat instead?", True):
                    watch_background()
                    continue
                if not ask_yes_no("Stop the background stream and stream in this terminal?", False):
                    continue
                systemctl("stop", service_name())
            say("")
            stream_forever(cfg, interactive=True)
        elif c == 2:
            if choose_device(cfg):
                save_config(cfg)
                restart_service_if_running()
        elif c == 3:
            setup_server(cfg)
            restart_service_if_running()
        elif c == 4:
            autostart_menu(cfg)
        elif c == 5:
            try:
                lines = LOG_FILE.read_text(errors="replace").splitlines()[-40:]
                say("\n".join(lines) if lines else "(log is empty)")
            except OSError:
                say("(no log yet)")


def main():
    ap = argparse.ArgumentParser(description="Stream an audio device to Broadcastify (Icecast).")
    ap.add_argument("--run", action="store_true",
                    help="stream with the saved settings, no prompts (used by autostart)")
    ap.add_argument("--setup", action="store_true", help="run the setup wizard again")
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    ap.add_argument("--version", action="version", version=f"bcstream {VERSION}")
    args = ap.parse_args()

    setup_logging()
    cfg = load_config()

    if args.run:
        if not check_dependencies(interactive=False):
            return 1
        return stream_forever(cfg, interactive=IS_TTY)

    if not check_dependencies(interactive=True):
        return 1

    if args.list:
        try:
            sources, default = list_sources()
        except Exception as e:
            error(str(e))
            return 1
        print_device_list(sources, default, cfg.get("device", ""))
        say("")
        return 0

    try:
        if args.setup or not config_complete(cfg):
            first_run_setup(cfg)
            if cfg.get("device") and not cfg.get("autostart"):
                if ask_yes_no("Start streaming now?", True):
                    say("")
                    stream_forever(cfg, interactive=True)
        return main_menu(cfg)
    except KeyboardInterrupt:
        say("\nBye.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
