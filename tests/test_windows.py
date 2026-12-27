"""Unit tests for Phase 6 Windows control (all disruptive ops mocked)."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.vad import EndOfSpeechDetector  # noqa: E402
from core.windows import (  # noqa: E402
    ActionRequest,
    ActionStatus,
    AppManager,
    BrightnessController,
    CommandRunner,
    FileManager,
    PowerCapabilities,
    PowerController,
    VolumeController,
    WindowsControlError,
    WindowsController,
    check_ambiguous_command,
    parse_confirmation,
    parse_direct_command,
    parse_llm_action,
)
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import (FakeAudioSource, FakeRecognizer, FakeStream,  # noqa: E402
                              _pcm_block, _pump_until)


class _FakeVolumeBackend:
    def __init__(self, level: int = 50, muted: bool = False,
                 fail: Exception | None = None) -> None:
        self.level = level
        self.muted = muted
        self.fail = fail
        self.set_calls: list[int] = []
        self.mute_calls: list[bool] = []

    def get_volume(self) -> int:
        if self.fail:
            raise self.fail
        return self.level

    def set_volume(self, percent: int) -> None:
        if self.fail:
            raise self.fail
        self.level = percent
        self.set_calls.append(percent)

    def is_muted(self) -> bool:
        if self.fail:
            raise self.fail
        return self.muted

    def set_mute(self, muted: bool) -> None:
        if self.fail:
            raise self.fail
        self.muted = muted
        self.mute_calls.append(muted)


class _FakeOllama:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.reply


class AppManagerTests(unittest.TestCase):
    def test_open_allowlisted_app_and_alias(self) -> None:
        launched: list[list[str]] = []
        mgr = AppManager(
            launcher=lambda argv: launched.append(argv),
            which_fn=lambda exe: r"C:\Windows\System32\notepad.exe" if exe == "notepad.exe" else None,
        )
        res = mgr.open_app("Note Pad app")
        self.assertTrue(res.ok)
        self.assertEqual(launched, [[r"C:\Windows\System32\notepad.exe"]])
        self.assertIn("Notepad", res.message)

    def test_open_uri_app(self) -> None:
        opened: list[str] = []
        mgr = AppManager(uri_opener=lambda uri: opened.append(uri))
        res = mgr.open_app("settings")
        self.assertTrue(res.ok)
        self.assertEqual(opened, ["ms-settings:"])

    def test_rejects_unallowlisted_app(self) -> None:
        mgr = AppManager(launcher=lambda _argv: self.fail("Should not launch"))
        res = mgr.open_app("rm -rf / && evil.exe")
        self.assertFalse(res.ok)
        self.assertIn("not in the allowed", res.message)

    def test_open_missing_executable_reports_error(self) -> None:
        mgr = AppManager(
            registry={"fake": {"label": "FakeApp", "executable": "nonexistent_xyz.exe",
                               "process_names": ("fake.exe",)}},
            which_fn=lambda _exe: None,
        )
        res = mgr.open_app("fake")
        self.assertFalse(res.ok)
        self.assertIn("Could not find FakeApp", res.message)

    def test_is_running(self) -> None:
        mgr = AppManager(pid_lister=lambda _names: [1234, 5678])
        res = mgr.is_running("notepad")
        self.assertTrue(res.ok)
        self.assertTrue(res.data["running"])
        self.assertEqual(res.data["pids"], [1234, 5678])

    def test_close_app_graceful_success_and_no_force_kill(self) -> None:
        calls = {"pids": 0, "wm_close": [], "taskkill": []}

        def fake_pids(_names):
            calls["pids"] += 1
            return [4242] if calls["pids"] == 1 else []

        mgr = AppManager(
            close_timeout_s=0.5,
            pid_lister=fake_pids,
            window_closer=lambda pids: (calls["wm_close"].append(pids) or 1),
            taskkill_sender=lambda names: (calls["taskkill"].append(names) or True),
        )
        res = mgr.close_app("notepad")
        self.assertTrue(res.ok)
        self.assertTrue(res.data["closed"])
        self.assertEqual(calls["wm_close"], [[4242]])
        self.assertEqual(calls["taskkill"], [])

    def test_close_app_falls_back_to_non_forced_taskkill(self) -> None:
        state = {"alive": True}
        sent = []

        def fake_pids(_names):
            return [999] if state["alive"] else []

        def fake_taskkill(names):
            sent.append(names)
            state["alive"] = False
            return True

        mgr = AppManager(
            close_timeout_s=0.5,
            pid_lister=fake_pids,
            window_closer=lambda _pids: 0,
            taskkill_sender=fake_taskkill,
        )
        res = mgr.close_app("notepad")
        self.assertTrue(res.ok)
        self.assertEqual(sent, [("Notepad.exe", "notepad.exe")])

    def test_close_app_still_open_reports_failure(self) -> None:
        mgr = AppManager(
            close_timeout_s=0.05,
            pid_lister=lambda _names: [111],
            window_closer=lambda _pids: 1,
        )
        res = mgr.close_app("notepad")
        self.assertFalse(res.ok)
        self.assertIn("still open", res.message)

    def test_close_protected_shell_app_is_refused(self) -> None:
        mgr = AppManager(pid_lister=lambda _names: self.fail("Should not query"))
        res = mgr.close_app("task_manager")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.FAILED)
        self.assertIn("disabled for safety", res.message)

    def test_explorer_closes_only_cabinet_windows_not_shell(self) -> None:
        state = {"windows": [(1001, 500, "CabinetWClass", "Downloads")]}
        closed_hwnds = []

        def fake_close(hwnds):
            closed_hwnds.extend(hwnds)
            state["windows"] = []
            return len(hwnds)

        mgr = AppManager(
            close_timeout_s=0.3,
            pid_lister=lambda _names: [500],  # shell process stays alive!
            window_lister=lambda: list(state["windows"]),
            hwnd_closer=fake_close,
            taskkill_sender=lambda _n: self.fail("Must NEVER taskkill explorer.exe!"),
        )
        res = mgr.close_app("explorer")
        self.assertTrue(res.ok)
        self.assertEqual(res.status, ActionStatus.SUCCESS)
        self.assertTrue(res.verified)
        self.assertEqual(closed_hwnds, [1001])

    def test_open_app_already_running_and_window_verification_partial(self) -> None:
        launched = []
        mgr_open = AppManager(
            launcher=lambda argv: launched.append(argv),
            pid_lister=lambda _names: [42],
            window_lister=lambda: [(900, 42, "MSPaintApp", "Untitled - Paint")],
        )
        res = mgr_open.open_app("paint")
        self.assertTrue(res.ok)
        self.assertTrue(res.verified)
        self.assertTrue(res.data["already_running"])
        self.assertEqual(launched, [])

        # Process started but no visible window appeared -> PARTIAL, NOT SUCCESS!
        mgr_partial = AppManager(
            open_timeout_s=0.05,
            launcher=lambda argv: launched.append(argv),
            which_fn=lambda _exe: r"C:\fake\mspaint.exe",
            pid_lister=lambda _names: [99] if launched else [],
            window_lister=lambda: [],
        )
        res_p = mgr_partial.open_app("paint")
        self.assertFalse(res_p.ok)
        self.assertEqual(res_p.status, ActionStatus.PARTIAL)
        self.assertFalse(res_p.verified)

    def test_open_app_permission_error(self) -> None:
        def deny(_argv):
            raise PermissionError("Access denied")

        mgr = AppManager(
            launcher=deny,
            which_fn=lambda _exe: r"C:\Windows\System32\notepad.exe",
            pid_lister=lambda _n: [],
            window_lister=lambda: [],
        )
        res = mgr.open_app("notepad")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.FAILED)
        self.assertIn("Access denied", res.message)

    def test_close_not_running_app(self) -> None:
        mgr = AppManager(pid_lister=lambda _names: [])
        res = mgr.close_app("notepad")
        self.assertTrue(res.ok)
        self.assertFalse(res.data["was_running"])


class SystemControlTests(unittest.TestCase):
    def test_volume_get_set_change_and_mute(self) -> None:
        backend = _FakeVolumeBackend(level=50, muted=False)
        vol = VolumeController(backend=backend, default_step=15)

        self.assertEqual(vol.get_volume().data, {"volume": 50, "muted": False})
        self.assertTrue(vol.set_volume(75).ok)
        self.assertEqual(backend.level, 75)
        self.assertTrue(vol.change_volume(40).ok)
        self.assertEqual(backend.level, 100)  # clamped
        self.assertTrue(vol.change_volume(-150).ok)
        self.assertEqual(backend.level, 0)    # clamped
        self.assertTrue(vol.set_mute(True).ok)
        self.assertTrue(backend.muted)
        self.assertTrue(vol.set_mute(False).ok)
        self.assertFalse(backend.muted)

    def test_volume_rejects_invalid_values(self) -> None:
        backend = _FakeVolumeBackend()
        vol = VolumeController(backend=backend)
        for bad in (-1, 101, "loud", True, float("nan"), float("inf"), None):
            res = vol.set_volume(bad)
            self.assertFalse(res.ok, f"Expected failure for {bad!r}")
        self.assertEqual(backend.set_calls, [])

    def test_volume_backend_error_never_reports_success(self) -> None:
        vol = VolumeController(backend=_FakeVolumeBackend(fail=WindowsControlError("No device")))
        self.assertFalse(vol.get_volume().ok)
        self.assertFalse(vol.set_volume(40).ok)
        self.assertFalse(vol.change_volume(10).ok)
        self.assertFalse(vol.set_mute(True).ok)

    def test_volume_verification_mismatch_reports_failed(self) -> None:
        class LyingVolumeBackend(_FakeVolumeBackend):
            def set_volume(self, percent: int) -> None:
                # Pretends to succeed without actually changing hardware level.
                self.set_calls.append(percent)

        vol = VolumeController(backend=LyingVolumeBackend(level=20))
        res = vol.set_volume(70)
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.FAILED)
        self.assertFalse(res.verified)
        self.assertIn("verify_mismatch", res.failure_reason)

    def test_brightness_supported_operations(self) -> None:
        state = {"level": 60}

        def fake_runner(script, env_vars, _timeout):
            if env_vars and "JARVIS_BRIGHTNESS" in env_vars:
                old, delta = state["level"], env_vars["JARVIS_BRIGHTNESS_DELTA"]
                want = old + int(delta) if delta else int(env_vars["JARVIS_BRIGHTNESS"])
                state["level"] = max(0, min(100, want))
                return subprocess.CompletedProcess(
                    script, 0, stdout=f"{old} {state['level']} {state['level']}\n", stderr="")
            return subprocess.CompletedProcess(script, 0, stdout=f"{state['level']}\n", stderr="")

        br = BrightnessController(runner=fake_runner, default_step=15)
        self.assertEqual(br.get_brightness().data["brightness"], 60)
        self.assertTrue(br.set_brightness(80).ok)
        self.assertEqual(state["level"], 80)
        self.assertTrue(br.change_brightness(50).ok)
        self.assertEqual(state["level"], 100)
        self.assertTrue(br.change_brightness(-200).ok)
        self.assertEqual(state["level"], 0)
        self.assertFalse(br.set_brightness(120).ok)

    def test_brightness_unsupported_hardware_returns_failure(self) -> None:
        def unsupported(script, _env, _timeout):
            return subprocess.CompletedProcess(script, 1, stdout="", stderr="Not supported")

        br = BrightnessController(runner=unsupported)
        res = br.get_brightness()
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.UNSUPPORTED)
        self.assertEqual(br.set_brightness(50).status, ActionStatus.UNSUPPORTED)
        self.assertEqual(br.change_brightness(10).status, ActionStatus.UNSUPPORTED)
        self.assertIn("not supported", res.message.lower())

    def test_brightness_verification_mismatch_and_timeout(self) -> None:
        def stuck_runner(script, env_vars, _timeout):
            if env_vars and "JARVIS_BRIGHTNESS" in env_vars:
                return subprocess.CompletedProcess(script, 0, stdout="40 80 40\n", stderr="")
            return subprocess.CompletedProcess(script, 0, stdout="40\n", stderr="")

        res = BrightnessController(runner=stuck_runner).set_brightness(80)
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.FAILED)
        self.assertFalse(res.verified)

        def timeout_runner(_script, _env, _timeout):
            raise subprocess.TimeoutExpired("powershell", 6.0)

        t_res = BrightnessController(runner=timeout_runner).set_brightness(50)
        self.assertFalse(t_res.ok)
        self.assertEqual(t_res.status, ActionStatus.FAILED)


class FileManagerTests(unittest.TestCase):
    def test_open_common_and_explicit_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name in ("Desktop", "Documents", "Downloads", "Pictures"):
                (home / name).mkdir()
            opened: list[Path] = []
            fm = FileManager(home_dir=home, explorer_opener=lambda p: opened.append(p))

            for alias in ("desktop", "documents", "downloads", "pictures"):
                res = fm.open_directory(alias)
                self.assertTrue(res.ok, res.message)
            self.assertEqual(len(opened), 4)

            missing = fm.open_directory(str(home / "does_not_exist"))
            self.assertFalse(missing.ok)

    def test_open_file_validation_and_executable_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            notes = home / "notes.txt"
            notes.write_text("hello", encoding="utf-8")
            script = home / "setup.exe"
            script.write_bytes(b"MZ")
            opened: list[Path] = []
            fm = FileManager(home_dir=home, file_opener=lambda p: opened.append(p),
                             explorer_opener=lambda p: opened.append(p))

            # Safe document opens immediately.
            res = fm.open_file(str(notes))
            self.assertTrue(res.ok)
            self.assertEqual(opened, [notes.resolve()])

            # Invalid paths rejected.
            self.assertFalse(fm.open_file("").ok)
            self.assertFalse(fm.open_file("bad\x00path.txt").ok)
            self.assertFalse(fm.open_file(str(home / "missing.txt")).ok)

            # Executable requires explicit confirmation.
            exe_res = fm.open_file(str(script))
            self.assertFalse(exe_res.ok)
            self.assertTrue(exe_res.requires_confirmation)
            self.assertEqual(exe_res.pending_action.action, "open_file")
            self.assertEqual(len(opened), 1)

            # Approved executable opens.
            ok_res = fm.open_file(str(script), confirmed=True)
            self.assertTrue(ok_res.ok)
            self.assertEqual(len(opened), 2)


class CommandRunnerTests(unittest.TestCase):
    def test_approved_command_and_output(self) -> None:
        seen = []

        def fake_run(argv, timeout):
            seen.append((argv, timeout))
            return subprocess.CompletedProcess(argv, 0, stdout="Battery: 85% (on battery)\n", stderr="")

        runner = CommandRunner(runner=fake_run)
        res = runner.run("battery_status")
        self.assertTrue(res.ok)
        self.assertIn("85%", res.message)
        self.assertEqual(len(seen), 1)

    def test_rejects_unknown_unexpected_args_and_privilege_escalation(self) -> None:
        runner = CommandRunner(
            commands={
                "safe_cmd": {
                    "description": "Safe test command",
                    "argv": ("echo", "ok"),
                    "allowed_args": {"mode": ("short", "full")},
                },
                "elevated": {
                    "description": "Bad elevated command",
                    "argv": ("runas.exe", "/user:admin", "cmd.exe"),
                },
            },
            runner=lambda argv, _t: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
        self.assertFalse(runner.run("powershell -c whoami").ok)
        self.assertFalse(runner.run("safe_cmd", args={"extra": "x"}).ok)
        self.assertFalse(runner.run("safe_cmd", args={"mode": "evil"}).ok)
        self.assertTrue(runner.run("safe_cmd", args={"mode": "short"}).ok)
        self.assertFalse(runner.run("elevated").ok)

    def test_disruptive_command_requires_confirmation(self) -> None:
        executed = []
        runner = CommandRunner(
            runner=lambda argv, _t: (
                executed.append(argv)
                or subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            )
        )
        # Power-managed commands refuse direct shell/subprocess execution and require confirmation.
        first = runner.run("restart_pc")
        self.assertFalse(first.ok)
        self.assertTrue(first.requires_confirmation)
        self.assertEqual(executed, [])

        second = runner.run("restart_pc", confirmed=True)
        self.assertFalse(second.ok)
        self.assertEqual(second.failure_reason, "power_controller_required")
        self.assertEqual(executed, [])

    def test_handles_command_timeout_and_nonzero_exit(self) -> None:
        def timeout_run(_argv, _t):
            raise subprocess.TimeoutExpired("cmd", 1.0)

        self.assertFalse(CommandRunner(runner=timeout_run).run("date_time").ok)

        def fail_run(argv, _t):
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="Access denied")

        res = CommandRunner(runner=fail_run).run("date_time")
        self.assertFalse(res.ok)
        self.assertIn("Access denied", res.message)


class RouterAndAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_direct_command_and_confirmation_parsers(self) -> None:
        self.assertEqual(parse_direct_command("open notepad"), ActionRequest("open_app", {"name": "notepad"}))
        self.assertEqual(parse_direct_command("close chrome"), ActionRequest("close_app", {"name": "chrome"}))
        self.assertEqual(parse_direct_command("is vscode running"), ActionRequest("is_app_running", {"name": "vscode"}))
        self.assertEqual(parse_direct_command("set volume to 45%"), ActionRequest("set_volume", {"percent": 45}))
        self.assertEqual(parse_direct_command("mute"), ActionRequest("mute"))
        self.assertEqual(parse_direct_command("open my downloads folder"), ActionRequest("open_directory", {"path": "downloads"}))
        self.assertEqual(parse_direct_command("open folder C:\\Temp"), ActionRequest("open_directory", {"path": "c:\\temp"}))
        self.assertEqual(parse_direct_command("open file C:\\Temp\\notes.txt"), ActionRequest("open_file", {"path": "c:\\temp\\notes.txt"}))
        self.assertEqual(parse_direct_command('open "C:\\Temp\\notes.txt"'), ActionRequest("open_file", {"path": '"c:\\temp\\notes.txt"'}))
        self.assertEqual(parse_direct_command("lock screen"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my screen"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my screen, please."), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my screen, please, Jarvis."), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my desktop"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("Jarvis, lock my screen."), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my computer"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock this pc"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock the laptop"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock my windows screen"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertEqual(parse_direct_command("lock workstation"), ActionRequest("run_command", {"name": "lock_screen"}))
        self.assertIsNone(parse_direct_command("lock the door"))
        self.assertEqual(parse_direct_command("put my computer to sleep"), ActionRequest("run_command", {"name": "sleep_pc"}))
        self.assertEqual(parse_direct_command("restart my laptop"), ActionRequest("run_command", {"name": "restart_pc"}))
        self.assertEqual(parse_direct_command("shut down my pc"), ActionRequest("run_command", {"name": "shutdown_pc"}))
        self.assertEqual(parse_direct_command("turn off my computer"), ActionRequest("run_command", {"name": "shutdown_pc"}))
        self.assertEqual(parse_direct_command("Hey Jarvis, open notepad."), ActionRequest("open_app", {"name": "notepad"}))
        self.assertEqual(parse_direct_command("Jarvis, please set volume to fifty."), ActionRequest("set_volume", {"percent": 50}))
        self.assertEqual(parse_direct_command("Hey Jarvis, set brightness to seventy-five percent!"), ActionRequest("set_brightness", {"percent": 75}))
        self.assertEqual(parse_direct_command("Increase volume by twenty"), ActionRequest("change_volume", {"direction": 1, "delta": 20}))
        self.assertEqual(parse_direct_command("Okay Jarvis, check battery?"), ActionRequest("run_command", {"name": "battery_status"}))
        self.assertEqual(parse_direct_command("Increase my volume."), ActionRequest("change_volume", {"direction": 1, "delta": None}))
        self.assertEqual(parse_direct_command("Make the volume louder."), ActionRequest("change_volume", {"direction": 1}))
        self.assertEqual(parse_direct_command("Reduce the sound."), ActionRequest("change_volume", {"direction": -1, "delta": None}))
        self.assertEqual(parse_direct_command("Set my volume to 40 percent."), ActionRequest("set_volume", {"percent": 40}))
        self.assertEqual(parse_direct_command("Make the screen brighter."), ActionRequest("change_brightness", {"direction": 1}))
        self.assertEqual(parse_direct_command("Decrease brightness."), ActionRequest("change_brightness", {"direction": -1, "delta": None}))
        self.assertEqual(parse_direct_command("Open Paint."), ActionRequest("open_app", {"name": "paint"}))
        self.assertEqual(parse_direct_command("Launch MS Paint."), ActionRequest("open_app", {"name": "ms paint"}))
        self.assertEqual(parse_direct_command("Close Paint."), ActionRequest("close_app", {"name": "paint"}))
        self.assertEqual(parse_direct_command("Open Brave Browser"), ActionRequest("open_app", {"name": "brave browser"}))
        self.assertIn("brave", config.WIN_APPS)
        self.assertEqual(parse_direct_command("Open File Explorer."), ActionRequest("open_app", {"name": "explorer"}))
        self.assertEqual(parse_direct_command("Show me my files."), ActionRequest("open_app", {"name": "explorer"}))
        self.assertIsNotNone(check_ambiguous_command("increase"))
        self.assertIsNotNone(check_ambiguous_command("open"))
        self.assertIsNone(parse_direct_command("Explain how a MOSFET works"))

        self.assertTrue(parse_confirmation("yes please"))
        self.assertTrue(parse_confirmation("Yes, please!"))
        self.assertTrue(parse_confirmation("okay"))
        self.assertTrue(parse_confirmation("yes do it"))
        self.assertTrue(parse_confirmation("yup"))
        self.assertFalse(parse_confirmation("cancel"))
        self.assertFalse(parse_confirmation("No, cancel."))
        self.assertIsNone(parse_confirmation("what is the weather"))

    def test_llm_action_parser_rejects_raw_shell_and_invalid_schema(self) -> None:
        valid = json.dumps({"action": "open_app", "params": {"name": "calculator"}})
        self.assertEqual(parse_llm_action(valid), ActionRequest("open_app", {"name": "calculator"}))
        fenced = f"```json\n{valid}\n```"
        self.assertEqual(parse_llm_action(fenced), ActionRequest("open_app", {"name": "calculator"}))
        # Natural-language / example JSON responses must NEVER execute!
        self.assertIsNone(parse_llm_action(f"Sure, here is an example:\n{fenced}"))
        self.assertIsNone(parse_llm_action(fenced, user_prompt="Show me a JSON example for opening calc"))
        self.assertIsNone(parse_llm_action(json.dumps({"action": "open_app", "params": {"name": "calc"}, "extra": 1})))
        self.assertIsNone(parse_llm_action("powershell -Command Remove-Item C:\\"))
        self.assertIsNone(parse_llm_action(json.dumps({"action": "exec_shell", "params": {"cmd": "dir"}})))
        self.assertIsNone(parse_llm_action(json.dumps({"action": "open_app", "params": {"bad": ["nested"]}})))

    def _run_spoken_phrase(self, assistant: Assistant, text: str) -> None:
        source = FakeAudioSource([_pcm_block(1200)])
        stream = FakeStream(phrases=[("phrase", text)])
        assistant._source_factory = lambda: source
        assistant.recognizer = FakeRecognizer(
            loaded=True, stream_factory=lambda _rate: stream)
        assistant.toggle_listening()
        _pump_until(lambda: assistant.states.state is AssistantState.LISTENING)
        assistant.toggle_listening()

    def _make_fake_power(self, calls: list[str]) -> PowerController:
        class _FakePowerBackend:
            def get_capabilities(self):
                return PowerCapabilities(
                    sleep_supported=True,
                    hibernate_supported=True,
                    hibernate_file_present=True,
                    hibernate_enabled_policy=True,
                )

            def shutdown(self, delay_s: int = 15):
                calls.append(f"shutdown:{delay_s}")

            def restart(self, delay_s: int = 15):
                calls.append(f"restart:{delay_s}")

            def sleep(self):
                calls.append("sleep")

            def hibernate(self):
                calls.append("hibernate")

            def lock(self):
                calls.append("lock")

            def abort_shutdown(self):
                calls.append("abort")

        return PowerController(backend=_FakePowerBackend(), shutdown_delay_s=15)

    def test_lock_screen_requires_confirmation_before_locking(self) -> None:
        calls: list[str] = []
        controller = WindowsController(power=self._make_fake_power(calls))
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 20), \
                patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.01):
            assistant = Assistant(states, windows_controller=controller)
            assistant.reply.connect(replies.append)
            self._run_spoken_phrase(assistant, "lock my screen, please")
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertIn("yes or no", replies[0].lower())
            self.assertEqual(calls, [])
            assistant.shutdown()

    def _always_speech_eos(self) -> EndOfSpeechDetector:
        return EndOfSpeechDetector(
            threshold=0.5, min_speech_ms=0, end_silence_s=0.3,
            no_speech_timeout_s=5.0, prob_fn=lambda _b: 0.95,
        )

    def test_assistant_confirmation_flow_approve_and_cancel(self) -> None:
        calls: list[str] = []
        controller = WindowsController(power=self._make_fake_power(calls))
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 20), \
                patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.01):
            assistant = Assistant(
                states,
                windows_controller=controller,
                eos_factory=self._always_speech_eos,
            )
            assistant.reply.connect(replies.append)

            # First say "restart pc" -> must ask for confirmation, NOT execute.
            self._run_spoken_phrase(assistant, "restart pc")
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertIn("yes or no", replies[0].lower())
            self.assertEqual(calls, [])

            # Automatically enters confirmation listening with "no" -> cancels cleanly.
            assistant._source_factory = lambda: FakeAudioSource([_pcm_block(1200)])
            assistant.recognizer = FakeRecognizer(
                loaded=True, stream_factory=lambda _r: FakeStream(phrases=[("phrase", "no")]))
            self.assertTrue(_pump_until(
                lambda: assistant._confirm_listen_token is not None and states.state is AssistantState.LISTENING,
                timeout=1.0,
            ))
            assistant.stop()
            self.assertTrue(_pump_until(lambda: len(replies) == 2))
            self.assertEqual(replies[1], "Restart cancelled.")
            self.assertEqual(calls, [])
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE))

            # Ask again, then say "yes" -> executes once via Win32 backend.
            self._run_spoken_phrase(assistant, "restart pc")
            self.assertTrue(_pump_until(lambda: len(replies) == 3))

            assistant._source_factory = lambda: FakeAudioSource([_pcm_block(1200)])
            assistant.recognizer = FakeRecognizer(
                loaded=True, stream_factory=lambda _r: FakeStream(phrases=[("phrase", "yes")]))
            self.assertTrue(_pump_until(
                lambda: assistant._confirm_listen_token is not None and states.state is AssistantState.LISTENING,
                timeout=1.0,
            ))
            assistant.stop()
            self.assertTrue(_pump_until(lambda: len(calls) == 1, timeout=2.0))
            self.assertEqual(calls, ["restart:15"])
            assistant.shutdown()

    def test_confirmation_survives_slow_transcription_after_user_starts(self) -> None:
        calls: list[str] = []
        controller = WindowsController(power=self._make_fake_power(calls))
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 20), \
                patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.01), \
                patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 0.3):
            assistant = Assistant(
                states,
                windows_controller=controller,
                eos_factory=self._always_speech_eos,
            )
            assistant.reply.connect(replies.append)

            self._run_spoken_phrase(assistant, "restart my pc")
            self.assertTrue(_pump_until(lambda: len(replies) == 1))

            # Wait for auto confirmation listening, then test "yes" captured BEFORE expiry.
            assistant._source_factory = lambda: FakeAudioSource([_pcm_block(1200)])
            assistant.recognizer = FakeRecognizer(
                loaded=True, stream_factory=lambda _r: FakeStream(phrases=[("phrase", "yes")]))
            self.assertTrue(_pump_until(
                lambda: assistant._confirm_listen_token is not None and states.state is AssistantState.LISTENING,
                timeout=1.0,
            ))
            pending = assistant._power_confirm.pending
            assistant._listen_started_at = pending.question_finished_at + 0.01
            assistant._confirm_timeout.stop()
            assistant.stop()
            self.assertTrue(_pump_until(lambda: len(calls) == 1, timeout=2.0))
            self.assertEqual(calls, ["restart:15"])
            assistant.shutdown()

    def test_assistant_routes_structured_llm_action(self) -> None:
        launched: list[list[str]] = []
        controller = WindowsController(
            apps=AppManager(
                launcher=lambda argv: launched.append(argv),
                which_fn=lambda exe: r"C:\Windows\System32\calc.exe" if exe == "calc.exe" else None,
            )
        )
        ollama = _FakeOllama(json.dumps({"action": "open_app", "params": {"name": "calculator"}}))
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 20):
            assistant = Assistant(states, ollama_client=ollama, windows_controller=controller)
            assistant.reply.connect(replies.append)

            self.assertTrue(assistant.ask_ai("Please bring up something to add numbers"))
            self.assertTrue(_pump_until(lambda: len(replies) == 1 and states.state is AssistantState.IDLE))
            self.assertEqual(launched, [[r"C:\Windows\System32\calc.exe"]])
            self.assertIn("Calculator", replies[0])
            assistant.shutdown()

    def test_assistant_live_nonblocking_action_and_error(self) -> None:
        vol_backend = _FakeVolumeBackend(fail=WindowsControlError("No speaker"))
        controller = WindowsController(volume=VolumeController(backend=vol_backend))
        states = StateManager()
        errors: list[str] = []
        assistant = Assistant(states, windows_controller=controller)
        assistant.error.connect(errors.append)
        self.assertTrue(assistant.run_action(ActionRequest("get_volume")))
        self.assertTrue(_pump_until(lambda: len(errors) == 1 and states.state is AssistantState.ERROR))
        self.assertIn("No speaker", errors[0])
        assistant.shutdown()

    def test_controller_emits_structured_non_sensitive_action_log(self) -> None:
        controller = WindowsController(
            volume=VolumeController(backend=_FakeVolumeBackend(level=45))
        )
        with self.assertLogs("jarvis.actions", level="INFO") as cm:
            res = controller.execute(
                ActionRequest("set_volume", {"percent": 60, "api_token": "secret-123"}),
                original_command="Set my volume to 60 percent",
                transcription="Set my volume to 60 percent",
            )
        self.assertTrue(res.ok)
        self.assertTrue(res.verified)
        self.assertEqual(res.status, ActionStatus.SUCCESS)
        raw = cm.output[0].split("ACTION ", 1)[1]
        entry = json.loads(raw)
        for field in (
            "timestamp", "original_command", "transcription", "parsed_action",
            "validated_params", "execution_method", "status", "verified",
            "failure_reason", "duration_ms",
        ):
            self.assertIn(field, entry)
        self.assertEqual(entry["validated_params"]["api_token"], "[REDACTED]")
        self.assertNotIn("secret-123", raw)


if __name__ == "__main__":
    unittest.main()
