# JARVIS audit and upgrade

Compared with OpenJarvis at commit `ebe0e768` (about 153,000 lines, read as source). Checks ran on
27 December 2026 on this PC (Ryzen 3 7335U, Windows 11).

"Real check" below means it ran against the real Windows, browser or model. "Mocked" means only
unit tests with stand-ins cover it.

## 1. How JARVIS works now

```mermaid
flowchart TD
    Mic[Microphone] --> Wake[Vosk wake word]
    Click[Orb click] --> Listen
    Wake --> Listen[Silero voice detection] --> STT[Whisper small]
    STT --> Route{Assistant: route}
    Route -->|skill phrase| Skill[Skill steps]
    Route -->|one or more commands| Plan[Rule-based planner]
    Route -->|sounds like a task| ModelPlan[Model splits it into steps]
    Route -->|anything else| Chat[Ollama reply]
    Chat -->|structured action| Exec
    Skill --> Exec
    Plan --> Exec
    ModelPlan --> Exec
    Exec[WindowsController.execute] --> Check[Validate arguments, check permission, limit time]
    Check --> Do[Windows, browser, files, web]
    Do --> Verify[Read the result back]
    Verify --> Trace[(Trace, action log)]
    Verify --> Speak[Kokoro speech]
    Chat --> Speak
```

| Part | Where | Notes |
|---|---|---|
| Start-up and wiring | `main.py` | Also `--doctor`, `--traces`, `--clear-history` |
| State machine | `core/assistant.py`, `interface/state.py` | Each slow job is a `QThread`; results return as Qt signals |
| Every action | `core/tools/actions.py` | One list: id, description, schema, permission, time limit, how it is verified |
| Execution | `core/windows/controller.py` | The only way to run an action |
| Splitting requests | `core/planner.py`, `core/agent.py` | Rules first, model only when rules do not match |
| Model | `core/engine.py`, `core/ollama_client.py` | Other local engines can be added to `ENGINES` |
| Memory | `core/memory/` | Facts and conversations, SQLite on this PC |
| Task history | `core/trace.py` | Each step, result and reason for failure |
| Skills | `core/skills.py`, `assets/skills/` | YAML steps, no code |

**Temporary:** the model's running conversation, pending confirmations, the last action.
**Kept on disk (`data/`):** facts, conversations, reminders, task history, indexed documents, audit log.
Text that looks like a password, PIN or token is not stored, and dictated text is recorded only by length.

## 2. Feature status

| Feature | Status | Evidence |
|---|---|---|
| Volume, brightness | Working | Real check, read back afterwards |
| Open and close apps | Working | Real check: Paint, Calculator, Settings, Command Prompt, File Explorer |
| Notepad write, replace, save | Working | Real check; writing was not repeated after the final execution changes, reading was |
| YouTube play, pause, resume | Working | Real check: the playing title matched the request |
| Several steps in one request | Working | Real check: open Paint, set volume, close Paint |
| Speech to action | Working | Real check with a synthetic recording through the full pipeline |
| Speech with your voice and microphone | Partly working | Live use: volume, YouTube, minimise and lock worked; names and background sound caused errors, since addressed |
| Wake word, hands-free | Not verified live | Mocked |
| Shutdown | Starts and cancels | Real check: Windows accepted JARVIS's shutdown, and "cancel shutdown" stopped it 2 seconds later. Never left to finish |
| Lock | Working | Live use: spoken request, spoken yes, screen locked |
| Restart, sleep, hibernate | **Never executed** | Support and "asks first" are real checks; the final Windows call is mocked. Restart uses the same call as shutdown |
| Power confirmation by voice | Working | Live use, with lock |
| Local model replies, planning, health | Working | Real check |
| Web search | Limited | The search site currently asks JARVIS for a human check. Wikipedia is used instead, except for live topics |
| Skills | Working | Real check on two of seven; all seven load |
| Reminders | Mocked | Now spoken; before, they were shown but not said |
| Screen reading (vision, OCR) | Mocked | Not changed |
| `OrchestratorAgent`, `llm_router`, `mcp_client`, Telegram | Present, **not connected** | Nothing in the running app uses them |

## 3. Bugs fixed

| Problem | Cause | Fix |
|---|---|---|
| File Explorer "failed" to open | Folders on this PC open in another program (`rustyfiles.exe`); JARVIS waited for Explorer | Looks up the program that handles folders |
| Apps not opening or closing | Loose name matching, hidden windows counted as open, short waits | Strict matching, hidden windows ignored, result verified |
| "Close Brave" reported success wrongly | Success was assumed after sending the request | Checked that the window is gone |
| Volume and brightness intermittent | Few phrases understood; volume set while muted; slow repeated brightness calls | Wider parser, unmute on set, one call, read back |
| YouTube not playing the song | Success judged from the window title | Compares Windows' "now playing" title with the request |
| Failures were silent | Errors were not spoken and the orb stayed red | Spoken, then returns to standby |
| Claims of things not done | The model said "I've opened X" with no action behind it | Blocked and replaced |
| Whisper inventing words | Command list repeated over hum | List removed, invented text filtered |
| Technical words misheard | No engineering vocabulary | Vocabulary in `config.py` |
| Shorter answer time ignored | Per-call limits not passed to the voice detector | Passed on |
| Search block reported as "no results" | The human-check page was parsed as an empty list | Reported as what it is |
| Formulas read as symbols | Model output sent straight to speech | Cleaned first |
| A unit test opened real Brave tabs | It was not mocked | Mocked |

**Shutdown:** the logs contain no recorded shutdown attempt, so the original failure could not be traced.
The code now accepts more phrases and reports the Windows error if the call is refused.

**Speech, measured** on 10 phrases with synthetic Indian-accented voices and light noise:

| | Before | After |
|---|---|---|
| Word error rate | 0.257 | 0.143 |
| Time per phrase | 5.7 s | 3.7 s |

Most remaining "errors" are number formats ("40%" for "forty percent"). Four phrases using words outside
the vocabulary gave one spelling error.

**After the first live use,** the log showed names misheard and nearby videos taken as speech. Replaying six such
commands: "Pesamale" and "Claude" are right once listed in `WHISPER_MY_WORDS`; with a video playing, none of the six
were understood, so JARVIS now mutes the PC while the microphone is open (`MUTE_PC_WHILE_LISTENING`). It also asks
again when it is unsure and the words are not a command. These figures use synthetic voices, not your own.

## 4. Compared with OpenJarvis

| Area | OpenJarvis | JARVIS before | Better in | Done here | Cost and risk |
|---|---|---|---|---|---|
| Tools | Schema, permissions, time limits | Action names, checks scattered | OpenJarvis | One catalogue with all of these, plus verification, which OpenJarvis lacks | Medium; every action now passes one gate |
| Agents | Several agent types, loop guard | One action per request | OpenJarvis | Ordered steps, at most 8, stop at first failure | Medium; small model, so rules go first |
| Model engines | Many engines, health checks, typed errors | One client, vague errors | OpenJarvis | Health, retry once, clear errors, engine registry | Low |
| Memory | Several stores, needs a Rust part | Text file, conversations not searchable by meaning | Mixed | SQLite with word search, secrets refused, deletion | Low |
| Traces | Steps in SQLite | Log lines | OpenJarvis | Traces and "what went wrong?" | Low |
| Skills | Manifests with steps | Text descriptions only | OpenJarvis | Seven checked skills, no code, no power actions | Low |
| Speech | Volume-based recording | Silero voice detection | JARVIS | Kept | None |
| Windows control | Little | Broad | JARVIS | Kept and repaired | None |
| Efficiency | Hardware detection, energy measurement | Fixed settings | OpenJarvis | Model kept loaded, reply length and history limited | Low |

## 5. Changes by class

1. **Critical fixes (done):** section 3.
2. **Architecture (done):** action catalogue, single execution gate, planner, traces, typed model errors.
3. **New capabilities (done):** multi-step requests, skills, searchable memory, file search, system status, history deletion.
4. **Optional later:** a proper search service with a key; meaning-based memory search (needs another model);
   comparing models on this PC; connecting MCP tools with the same permissions.
5. **Not integrated:** cloud model routing and Telegram (your data would leave the PC), learning loops and
   training (too heavy here), code-running skills (unsafe), energy telemetry, agent-to-agent networking,
   the Rust memory part. None helps a desktop assistant enough to justify the risk or upkeep.

## 6. Known limits

- The model is **Qwen3.5-2B**, not Qwen 2.5 3B. It is the only one installed and was not changed.
- That model splits loosely worded requests in 8 to 18 seconds, and sometimes declines. If any step is
  unsupported, JARVIS runs none of them. Plainly worded requests use rules and start at once.
- An action that passes its time limit is reported as such, but Windows may still finish it.
- JARVIS only knows a song is playing when Brave reports it to Windows.

## 7. Checking it yourself

Mocked tests, which change nothing on the PC:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

Real checks, which restore volume and brightness (`voice`, `model` and `youtube` are separate):

```powershell
.\.venv\Scripts\python.exe tests\integration\run_windows_checks.py
```

Failed tasks:

```powershell
.\.venv\Scripts\python.exe main.py --traces failed
```
