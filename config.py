"""Central settings for JARVIS. Edit values here; no logic lives in this file."""

from pathlib import Path

APP_NAME = "JARVIS"

# Microphone: None = Windows default. Or an index or part of the name from
# `python main.py --list-mics`, for example "Headset".
MIC_DEVICE = None
MIC_PREFER_WASAPI = True    # prefer clean native WASAPI capture when available
SAMPLE_RATE = 16000         # Hz; falls back to the mic's own rate if refused
MIC_TIMEOUT_S = 3.0         # no audio callbacks (or pure zeros) = error
MIC_NEAR_SILENT_PEAK = 50   # 16-bit PCM peak (0..32767) treated as near-silent
MIC_NEAR_SILENT_S = 4.0     # seconds of near-silent audio before showing a hint
MIC_CLIP_PEAK = 32000       # diagnostic warning threshold for near-full-scale peaks

# Speech-to-text engine: "whisper" (default, multilingual) or "vosk" (legacy fallback)
STT_ENGINE = "whisper"

# Whisper (faster-whisper, CPU INT8, offline cached models, no auto-download)
WHISPER_MODEL_DIR = Path(__file__).parent / "assets" / "models" / "whisper"
WHISPER_MODEL_NAME = "small"        # multilingual "small" (0.0% synth WER, p(en)=0.861)
WHISPER_COMPUTE_TYPE = "int8"
WHISPER_CPU_THREADS = 4             # physical core count on Ryzen 3 7335U
WHISPER_BEAM_SIZE = 5
WHISPER_LANGUAGE = "en"             # "en" = faster & accurate English; None = auto (Hinglish)
WHISPER_VAD_FILTER = True
WHISPER_VAD_MIN_SILENCE_MS = 700    # preserve natural mid-sentence pauses
WHISPER_VAD_SPEECH_PAD_MS = 300     # preserve start/end syllables
WHISPER_CONDITION_ON_PREVIOUS_TEXT = False  # reduce cross-segment drift/loops
WHISPER_WITHOUT_TIMESTAMPS = True   # faster & cleaner decoding for voice commands
# Words the recognizer should expect. Technical terms are what it gets wrong, so they take
# most of the space; everyday command words are recognised without help. Whisper reads at
# most about 220 tokens of this, and a longer text makes every transcription slower.
WHISPER_VOCABULARY = (
    "MOSFET, BJT, IGBT, HEMT, FinFET, CMOS, VLSI, op-amp, buck converter, boost converter, "
    "UART, SPI, I2C, CAN bus, PWM, ADC, DAC, PLL, FFT, FIR filter, Verilog, VHDL, FPGA, RTL, testbench, "
    "MATLAB, Simulink, LTspice, KiCad, ESP32, STM32, nRF52, Arduino, Raspberry Pi, microcontroller, "
    "OFDM, QAM, Nyquist, Fourier, Laplace, Bode plot, impedance, transconductance, gallium nitride, "
    "lithium-ion, LFP, BMS"
)
# Your own names, songs, apps and places. Anything JARVIS keeps mishearing belongs here:
# without them "Pesamale" was heard as "pay some money" and "Claude" as "cloud".
WHISPER_MY_WORDS = "Pesamale, Claude"
WHISPER_INITIAL_PROMPT = (
    "Hey Jarvis, open Brave and play a song on YouTube. Lock my screen. "
    + (f"Names: {WHISPER_MY_WORDS}. " if WHISPER_MY_WORDS else "")
    + f"Electronics engineering terms: {WHISPER_VOCABULARY}."
)
WHISPER_HOTWORDS = None         # measured: 50% slower, no better, and repeated back over hum
WHISPER_UNSURE_LOGPROB = -0.5   # below this, ask again unless the words are a known command
MUTE_PC_WHILE_LISTENING = True  # a video playing nearby made every tested command unreadable
WHISPER_OFFLINE_ONLY = True         # never silently download during voice capture

# Legacy Vosk speech model: a folder holding an unpacked Vosk model
SPEECH_MODEL_DIR = (Path(__file__).parent / "assets" / "models"
                    / "vosk-model-small-en-in-0.4")

# Local AI (Ollama)
LLM_ENGINE = "ollama"       # see core/engine.py to add another local engine
OLLAMA_URL = "http://localhost:11434"
OLLAMA_MODEL = "jarvis:latest"
OLLAMA_TIMEOUT_S = 60.0
OLLAMA_MAX_HISTORY = 20     # max messages kept in session context
OLLAMA_KEEP_ALIVE = "30m"   # keep the model loaded between questions (about 1.5 GB of memory)
OLLAMA_PRELOAD = True       # load it at startup so the first question is not slow
OLLAMA_NUM_PREDICT = 512    # longest reply, in tokens; stops a runaway answer
OLLAMA_HISTORY_CHARS = 6000 # older turns are dropped beyond this, to fit the context window
OLLAMA_THINK = False        # disable long <think> blocks on Qwen3.5 CPU inference

# Text-to-speech: "kokoro" (default, natural offline neural) or "sapi" (legacy)
TTS_ENABLED = True
TTS_ENGINE = "kokoro"
KOKORO_MODEL_PATH = (Path(__file__).parent / "assets" / "models" / "kokoro"
                     / "kokoro-v1.0.int8.onnx")
KOKORO_VOICES_PATH = (Path(__file__).parent / "assets" / "models" / "kokoro"
                      / "voices-v1.0.bin")
KOKORO_VOICE = "bm_george"  # British male voice (e.g. bm_george, bm_daniel, bm_fable, am_michael)
KOKORO_LANG = "en-gb"
KOKORO_SPEED = 1.35         # faster, natural conversational pace (0.5..2.0)
KOKORO_CPU_THREADS = 6      # benchmarked fastest on this CPU (1.45s vs 1.58s @ 4t)
KOKORO_SENTENCE_PAUSE_S = 0.06  # replace Kokoro's slower 0.25s internal pause
KOKORO_CLAUSE_PAUSE_S = 0.04    # replace Kokoro's slower 0.10s internal pause
KOKORO_FIRST_CHUNK_CHARS = 60   # smaller first chunk for lower time-to-first-audio
KOKORO_CHUNK_CHARS = 150        # normal chunk size after chunk 0
KOKORO_PRELOAD = True       # prewarm Kokoro in background at startup (0ms cold delay)
TTS_VOICE = "Microsoft David Desktop"   # legacy SAPI voice fallback
TTS_RATE = 0                # legacy SAPI: -10 (slowest) to 10 (fastest)
TTS_VOLUME = 100            # 0 to 100
TTS_TIMEOUT_S = 120.0       # safety timeout per spoken response

# Hands-free wake word (offline Vosk restricted-grammar detector, ~3% of 1 core)
WAKE_WORD_ENABLED = True
WAKE_PHRASES = ("hey jarvis", "hi jarvis", "okay jarvis", "ok jarvis")
WAKE_COOLDOWN_S = 0.4           # ignore residual speaker echo right after TTS finishes
WAKE_PLAY_CHIME = True          # subtle synthesized chime when wake word fires

# Real-time auto-end-of-speech (streaming Silero VAD)
AUTO_END_SPEECH_ENABLED = True
AUTO_VAD_THRESHOLD = 0.5        # speech probability threshold (0..1)
AUTO_VAD_PRE_ROLL_MS = 400      # keep leading consonants before VAD triggers
AUTO_VAD_MIN_SPEECH_MS = 150    # ignore brief clicks/coughs
AUTO_VAD_END_SILENCE_S = 1.1    # pause duration that finalizes the sentence
AUTO_VAD_NO_SPEECH_TIMEOUT_S = 6.0   # return to standby if silent after wake
AUTO_VAD_MAX_UTTERANCE_S = 25.0 # safety cap in noisy rooms

# Recognised-text bubble
CAPTION_WIDTH = 360
CAPTION_SECONDS = 6
THINKING_MIN_MS = 600   # keep THINKING on screen long enough to be seen
SPEAKING_HOLD_MS = 2500     # keep SPEAKING visible while displaying reply (pre-TTS)

# Window
ORB_SIZE = 260          # logical pixels; Windows display scaling is applied on top
SCREEN_MARGIN = 32      # start-up distance from the bottom-right screen corner
FADE_IN_MS = 600

# Frame rate. IDLE moves slowly, so it renders less often to save CPU.
FPS_IDLE = 30
FPS_ACTIVE = 60

# Time taken to blend from one state's look to the next
TRANSITION_MS = 450

# Colours as (r, g, b)
CYAN = (0, 229, 255)
ELECTRIC_BLUE = (30, 120, 255)
DEEP_NAVY = (4, 14, 34)
WARNING_RED = (255, 62, 72)
DARK_RED = (120, 10, 30)

# Phase 6: Windows control (dynamic app discovery + keyboard/mouse + safety guards)
WINDOWS_CONTROL_ENABLED = True
SUGGESTIONS_ENABLED = True      # offer brief follow-up suggestion after actions
WIN_ALLOW_ANY_APP = True        # discover & open/close any installed Windows app
WIN_INPUT_ENABLED = True        # keyboard typing, hotkeys, window & mouse control
WIN_PROTECTED_PROCESSES = frozenset({
    "system", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "dwm.exe", "fontdrvhost.exe",
    "audiodg.exe", "registry", "taskmgr.exe", "conhost.exe",
    "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
})
WIN_VOLUME_STEP = 10            # percent step for increase/decrease volume

# Internet access (live web search, webpage reading, opening sites in browser)
INTERNET_ENABLED = True
WEB_SEARCH_TIMEOUT_S = 10.0
WEB_MAX_RESULTS = 5
WEB_SITES = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "reddit": "https://www.reddit.com",
    "wikipedia": "https://www.wikipedia.org",
    "chatgpt": "https://chatgpt.com",
    "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com",
    "spotify web": "https://open.spotify.com",
    "netflix": "https://www.netflix.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "amazon": "https://www.amazon.in",
    "linkedin": "https://www.linkedin.com",
    "google maps": "https://maps.google.com",
    "maps": "https://maps.google.com",
    "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com",
    "google calendar": "https://calendar.google.com",
    "calendar": "https://calendar.google.com",
    "stack overflow": "https://stackoverflow.com",
    "stackoverflow": "https://stackoverflow.com",
}
WIN_BRIGHTNESS_STEP = 10        # percent step for increase/decrease brightness
WIN_OPEN_TIMEOUT_S = 12.0 # cold starts of Paint/Brave can pass 6 s;       # wait for visible app window before reporting success
WIN_CLOSE_TIMEOUT_S = 5.0       # wait for graceful app close before reporting
WIN_VERIFY_TOLERANCE = 1        # allow +/-1% rounding on volume/brightness readback
WIN_COMMAND_TIMEOUT_S = 10.0    # timeout per approved command
WIN_CONFIRM_TIMEOUT_S = 30.0    # expire unconfirmed pending actions after this

# Power and session control confirmation gate (all 5 operations require voice confirmation)
ERROR_HOLD_S = 4.0              # show ERROR this long, then return to standby
WAKE_RETRY_MAX_S = 60.0         # longest wait between standby retries when the mic fails
POWER_CONFIRM_TIMEOUT_S = 15.0  # seconds to answer confirmation prompt
POWER_CONFIRM_POST_TTS_DELAY_S = 0.25  # brief echo guard after TTS completes before mic opens
POWER_CONFIRM_MAX_RETRIES = 1   # re-ask once on unclear speech, then cancel
POWER_SHUTDOWN_DELAY_S = 15     # Windows shutdown/restart grace period (seconds; 0 = immediate)

# Reusable application & browser interaction settings
APP_INTERACTION_ENABLED = True
BROWSER_PREFERRED = "brave"
BROWSER_CDP_PORT = 9222         # localhost-only CDP port (if Brave exposes it)
BROWSER_PAGE_LOAD_TIMEOUT_S = 12.0
BROWSER_MEDIA_VERIFY_TIMEOUT_S = 8.0
BROWSER_AUDIO_PEAK_THRESHOLD = 0.001
NOTEPAD_WINDOW_TIMEOUT_S = 6.0
NOTEPAD_SAVE_TIMEOUT_S = 5.0
NOTEPAD_DEFAULT_DIR = "documents"
YOUTUBE_SEARCH_TIMEOUT_S = 10.0
YOUTUBE_MAX_CANDIDATES = 10
CLARIFICATION_TIMEOUT_S = 15.0

# Persistent local data directory (memory, sessions, knowledge DB, audit log, scheduler)
DATA_DIR = Path(__file__).parent / "data"

# Security hardening (injection scanner, SSRF filter, credential redaction, hash-chained audit)
SECURITY_ENABLED = True
SECURITY_AUDIT_DB = DATA_DIR / "security_audit.db"
SECURITY_BLOCK_PRIVATE_URLS = True

# Durable long-term memory & session persistence
MEMORY_ENABLED = True
MEMORY_FACTS_PATH = DATA_DIR / "memory_facts.db"   # an older .jsonl beside it is imported once
MEMORY_MAX_FACTS = 200
MEMORY_SESSIONS_DB = DATA_DIR / "sessions.db"
MEMORY_COMPRESS_THRESHOLD = 0.6

# Task traces: what was heard, which action ran, and the verified outcome (this PC only)
TRACE_ENABLED = True
TRACE_DB = DATA_DIR / "traces.db"
TRACE_MAX = 2000

# Local RAG / Knowledge Store (SQLite FTS5 BM25 + optional Ollama embeddings via RRF)
KNOWLEDGE_ENABLED = True
KNOWLEDGE_DB_PATH = DATA_DIR / "knowledge.db"
KNOWLEDGE_EMBED_MODEL = "nomic-embed-text"
KNOWLEDGE_CHUNK_CHARS = 700
KNOWLEDGE_CHUNK_OVERLAP = 100

# Local task scheduler & reminders
SCHEDULER_ENABLED = True
SCHEDULER_DB_PATH = DATA_DIR / "scheduler.db"
SCHEDULER_POLL_S = 1.0

# Morning Digest & built-in live tools (no API keys required)
DEFAULT_CITY = "Bengaluru"
DIGEST_RSS_FEEDS = (
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://hnrss.org/frontpage",
)
DIGEST_MAX_HEADLINES = 4

# Multi-turn agent loop & skills
AGENT_MAX_ITERATIONS = 5
SKILLS_DIR = Path(__file__).parent / "assets" / "skills"
MCP_SERVERS: dict[str, dict] = {}

# Optional cloud LLM fallback (activated ONLY when env API key is set; Ollama stays default)
CLOUD_LLM_ENABLED = False
CLOUD_LLM_PROVIDER = ""     # "openai", "anthropic", "gemini", or "" (auto from env)
CLOUD_LLM_MODEL = ""
CLOUD_LLM_BASE_URL = ""

# Optional remote Telegram channel (disabled unless token + explicit allowed chat IDs are set)
TELEGRAM_ENABLED = False
TELEGRAM_BOT_TOKEN_ENV = "JARVIS_TELEGRAM_BOT_TOKEN"
TELEGRAM_ALLOWED_CHAT_IDS: tuple[int, ...] = ()

# Allowlisted applications. Only entries here can be opened, checked, or closed.
WIN_APPS = {
    "notepad": {
        "label": "Notepad",
        "executable": "notepad.exe",
        "process_names": ("Notepad.exe", "notepad.exe"),
        "window_title_contains": ("notepad",),
        "window_classes": ("Notepad",),
        "aliases": ("notepad", "note pad", "text editor"),
        "can_close": True,
    },
    "calculator": {
        "label": "Calculator",
        "executable": "calc.exe",
        "process_names": ("CalculatorApp.exe", "Calculator.exe", "calc.exe"),
        "window_title_contains": ("calculator",),
        "window_classes": ("ApplicationFrameWindow",),
        "aliases": ("calculator", "calc"),
        "can_close": True,
    },
    "paint": {
        "label": "Paint",
        "executable": "mspaint.exe",
        "process_names": ("mspaint.exe",),
        "window_title_contains": ("paint",),
        "window_classes": ("MSPaintApp",),
        "aliases": ("paint", "ms paint", "mspaint", "microsoft paint"),
        "can_close": True,
    },
    "explorer": {
        "label": "File Explorer",
        "executable": "explorer.exe",
        "process_names": ("explorer.exe",),
        "window_classes": ("CabinetWClass",),
        "is_file_manager": True,     # honour a third-party default file manager
        "close_windows_only": True,  # close folder windows only; never kill the shell
        "aliases": ("explorer", "file explorer", "files", "my files", "windows explorer"),
        "can_close": True,
    },
    "cmd": {
        "label": "Command Prompt",
        "executable": "cmd.exe",
        "process_names": ("cmd.exe",),
        "console": True,
        "host_classes": ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"),
        "window_title_contains": ("command prompt", "cmd.exe"),
        "aliases": ("cmd", "command prompt"),
        "can_close": True,
    },
    "powershell": {
        "label": "PowerShell",
        "executable": "powershell.exe",
        "process_names": ("powershell.exe",),
        "console": True,
        "host_classes": ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"),
        "window_title_contains": ("windows powershell", "powershell.exe"),
        "aliases": ("powershell", "power shell", "terminal"),
        "can_close": True,
    },
    "task_manager": {
        "label": "Task Manager",
        "executable": "taskmgr.exe",
        "process_names": ("Taskmgr.exe", "taskmgr.exe"),
        "aliases": ("task manager", "taskmgr"),
        "can_close": False,
    },
    "vscode": {
        "label": "Visual Studio Code",
        "executable": "code",
        "process_names": ("Code.exe",),
        "aliases": ("vscode", "vs code", "visual studio code", "code"),
        "can_close": True,
        "extra_paths": (
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%ProgramFiles%\Microsoft VS Code\Code.exe",
        ),
    },
    "chrome": {
        "label": "Google Chrome",
        "executable": "chrome.exe",
        "process_names": ("chrome.exe",),
        "aliases": ("chrome", "google chrome"),
        "can_close": True,
        "extra_paths": (
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ),
    },
    "brave": {
        "label": "Brave Browser",
        "executable": "brave.exe",
        "process_names": ("brave.exe",),
        "aliases": ("brave", "brave browser"),
        "can_close": True,
        "extra_paths": (
            r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
        ),
    },
    "edge": {
        "label": "Microsoft Edge",
        "executable": "msedge.exe",
        "process_names": ("msedge.exe",),
        "aliases": ("edge", "microsoft edge", "browser"),
        "can_close": True,
        "extra_paths": (
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        ),
    },
    "firefox": {
        "label": "Mozilla Firefox",
        "executable": "firefox.exe",
        "process_names": ("firefox.exe",),
        "aliases": ("firefox", "mozilla firefox"),
        "can_close": True,
        "extra_paths": (
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
            r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
        ),
    },
    "snipping_tool": {
        "label": "Snipping Tool",
        "executable": "SnippingTool.exe",
        "process_names": ("SnippingTool.exe",),
        "aliases": ("snipping tool", "snip"),
        "can_close": True,
    },
    "settings": {
        "label": "Windows Settings",
        "uri": "ms-settings:",
        "process_names": ("SystemSettings.exe",),
        "window_classes": ("ApplicationFrameWindow",),
        "window_title_contains": ("settings",),
        "aliases": ("settings", "windows settings", "system settings"),
        "can_close": True,
    },
}

# Common user folder aliases mapped relative to Path.home() (or absolute Path).
WIN_COMMON_DIRS = {
    "desktop": "Desktop",
    "documents": "Documents",
    "downloads": "Downloads",
    "pictures": "Pictures",
    "music": "Music",
    "videos": "Videos",
    "home": ".",
    "jarvis": str(Path(__file__).parent),
}

# Executable/script extensions requiring explicit user confirmation to open.
WIN_BLOCKED_EXTENSIONS = frozenset({
    ".exe", ".msi", ".msix", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".scr", ".com", ".pif", ".reg", ".hta",
    ".lnk", ".cpl", ".dll", ".msc", ".jar", ".pyw",
})

# Predefined allowlisted commands. All argv entries are fixed constants;
# raw LLM output is never passed to a shell or subprocess.
WIN_COMMANDS = {
    "date_time": {
        "description": "Show the current date and time",
        "argv": (
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-Date -Format 'dddd, dd MMMM yyyy hh:mm tt'",
        ),
        "requires_confirmation": False,
        "capture_output": True,
    },
    "battery_status": {
        "description": "Check battery charge and power status",
        "argv": (
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$b = Get-CimInstance Win32_Battery; "
            "if (-not $b) { 'No battery detected (desktop or AC-only).' } "
            "else { foreach ($i in $b) { "
            "$s = if ($i.BatteryStatus -eq 2) {'charging'} else {'on battery'}; "
            "\"Battery: $($i.EstimatedChargeRemaining)% ($s)\" } }",
        ),
        "requires_confirmation": False,
        "capture_output": True,
    },
    "disk_space": {
        "description": "Check free disk space on local drives",
        "argv": (
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-PSDrive -PSProvider FileSystem | "
            "Where-Object { $_.Used -ne $null -and $_.Free -ne $null } | "
            "ForEach-Object { \"$($_.Name): $([math]::Round($_.Free/1GB,1)) GB free\" }",
        ),
        "requires_confirmation": False,
        "capture_output": True,
    },
    "ip_address": {
        "description": "Show the active IPv4 address",
        "argv": (
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$ips = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
            "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
            "Select-Object -ExpandProperty IPAddress; "
            "if ($ips) { $ips -join ', ' } else { 'No active IPv4 address found.' }",
        ),
        "requires_confirmation": False,
        "capture_output": True,
    },
    "system_info": {
        "description": "Show basic system summary (OS, CPU, RAM)",
        "argv": (
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$os = Get-CimInstance Win32_OperatingSystem; "
            "$ram = [math]::Round($os.TotalVisibleMemorySize/1MB,1); "
            "$free = [math]::Round($os.FreePhysicalMemory/1MB,1); "
            "\"$($os.Caption) | RAM: $free/$ram GB free\"",
        ),
        "requires_confirmation": False,
        "capture_output": True,
    },
    "lock_screen": {
        "description": "Lock your computer",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": True,
        "capture_output": False,
    },
    "sleep_pc": {
        "description": "Put your computer to sleep",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": True,
        "capture_output": False,
    },
    "hibernate_pc": {
        "description": "Hibernate your computer",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": True,
        "capture_output": False,
    },
    "restart_pc": {
        "description": "Restart your computer",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": True,
        "capture_output": False,
    },
    "shutdown_pc": {
        "description": "Shut down your computer",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": True,
        "capture_output": False,
    },
    "cancel_shutdown": {
        "description": "Cancel a scheduled shutdown or restart",
        "argv": (),
        "power_managed": True,
        "requires_confirmation": False,
        "capture_output": False,
    },
}

# Phase 7: Computer vision (user-initiated, local-only, no continuous capture)
VISION_ENABLED = True
VISION_SAVE_SCREENSHOTS = False     # never persist screenshots by default
VISION_OCR_LANGUAGE = "en-US"       # installed Windows.Media.Ocr language tag
VISION_OCR_TIMEOUT_S = 15.0         # timeout per OCR pass
VISION_UIA_TIMEOUT_S = 10.0         # timeout per UI Automation inspection
VISION_UIA_MAX_ELEMENTS = 80        # cap extracted UI elements per window
VISION_UIA_MAX_DEPTH = 6            # max UIA tree traversal depth
VISION_CONTEXT_MAX_CHARS = 3500     # cap structured context sent to Ollama
VISION_MODEL_BACKEND = "structured_ollama"  # "structured_ollama" or future VLM

