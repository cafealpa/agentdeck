"""platform_compat · 훅 상태 수집이 지금 OS(특히 Windows)에서 제대로 도는지 확인한다."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import platform_compat as pc


class TabStateRegressionTests(unittest.TestCase):
    def test_empty_id_and_damaged_index_line(self):
        import hook_agents
        from hooks import agent_hook

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CODEX_HOME=tmp):
            index = Path(tmp, "session_index.jsonl")
            index.write_text('{"id":"thread","thread_name":"kept"}\n"thread"\n{"id":"thread"\n', encoding="utf-8")
            for lookup in (agent_hook._codex_title, hook_agents._codex_title):
                self.assertEqual(lookup("thread"), "kept")
                with mock.patch("builtins.open") as opened:
                    self.assertEqual(lookup(""), "")
                opened.assert_not_called()

    def test_reader_queue_is_private_to_each_helper_process(self):
        import io

        helper = pc._ForegroundTab()
        procs = [mock.Mock(stdin=io.StringIO(), stdout=io.StringIO("ok\n")) for _ in range(2)]
        with mock.patch.object(pc.subprocess, "Popen", side_effect=procs):
            helper._start()
            previous = helper._q
            old_timer = mock.Mock()
            helper._idle_timer = old_timer
            helper.close()
            old_timer.cancel.assert_called_once()
            self.assertEqual(previous.get(timeout=2), "ok")
            self.assertIsNone(previous.get(timeout=2))
            self.assertTrue(procs[0].stdin.closed and procs[0].stdout.closed)
            helper._start()
            try:
                previous.put("late answer")
                self.assertIsNot(previous, helper._q)
                self.assertEqual(helper._q.get(timeout=2), "ok")
            finally:
                helper.close()

    def test_query_timeout_survives_process_cleanup_timeout(self):
        import queue

        helper = pc._ForegroundTab()
        proc = helper._proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = subprocess.TimeoutExpired("powershell", 5)
        helper._q = queue.Queue()
        self.assertIsNone(helper.query(timeout=0))
        self.assertIsNone(helper._proc)
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_not_called()

    def test_delayed_seen_does_not_ack_replacement_alert(self):
        import threading
        from dashboard import Dashboard
        import hook_agents
        from remote_herdr import StudioState, Workspace

        deck = Dashboard.__new__(Dashboard)
        deck._studio_lock = threading.RLock()
        deck.acked = set()
        deck.seen_busy = True
        deck.render = mock.Mock()
        ws = Workspace("work")
        ws.add("term", "codex", "attention")
        deck.set_studio(StudioState(True, [ws]))

        def scanned():
            next_ws = Workspace("work")
            next_ws.add("term", "codex", "done")
            deck.set_studio(StudioState(True, [next_ws]))
            return ["term"]

        with mock.patch.object(hook_agents, "seen_terms", side_effect=scanned):
            deck.ack_seen()
        self.assertFalse(deck.seen_busy)
        self.assertEqual(deck.studio.done, 1)
        self.assertEqual(deck.acked, set())


class FontTest(unittest.TestCase):
    def test_fonts_exist_and_load(self):
        from PIL import ImageFont

        for kind in ("kr", "rounded"):
            for w in pc.WEIGHTS:
                path, index = pc.font_file(kind, w)
                self.assertTrue(os.path.exists(path), f"{kind}/{w}: {path}")
                ImageFont.truetype(path, 20, index=index)
        f = pc.truetype("kr", 24, "bold")
        self.assertGreater(f.getlength("한글"), 0)

    def test_emoji_font_renders_color(self):
        from PIL import Image, ImageDraw, ImageFont

        path, _ = pc.font_file("emoji")
        self.assertTrue(os.path.exists(path), path)
        img = Image.new("RGBA", (220, 220))
        ImageDraw.Draw(img).text((110, 110), "🐟", font=ImageFont.truetype(path, 160), embedded_color=True, anchor="mm")
        self.assertIsNotNone(img.getbbox(), "emoji drew nothing")

    @unittest.skipUnless(pc.IS_MAC, "macOS only")
    def test_mac_fonts_unchanged(self):
        self.assertEqual(pc.font_file("kr", "bold"), ("/System/Library/Fonts/AppleSDGothicNeo.ttc", 6))
        self.assertEqual(pc.font_file("rounded")[0], "/System/Library/Fonts/SFNSRounded.ttf")


class SystemTest(unittest.TestCase):
    def test_ui_language(self):
        code = pc.ui_language()
        self.assertTrue(code is None or (isinstance(code, str) and code))

    def test_python_cmd_runs(self):
        r = subprocess.run(pc.python_cmd() + ["-c", "print(1+1)"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "2")
        if pc.IS_MAC:
            self.assertEqual(pc.python_cmd(), ["python3"])

    def test_ensure_normal_priority(self):
        """작업 스케줄러처럼 '보통보다 낮음'으로 뜬 프로세스는 '보통'으로 올리고, 이미 보통이면 건드리지 않는다."""
        if not pc.IS_WINDOWS:
            self.assertFalse(pc.ensure_normal_priority())  # macOS · Linux 는 아무 일도 하지 않는다
            return
        code = ("import ctypes, sys; sys.path.insert(0, sys.argv[1]); import platform_compat as pc; "
                "k = ctypes.windll.kernel32; k.GetCurrentProcess.restype = ctypes.c_void_p; "
                "k.GetPriorityClass.argtypes = [ctypes.c_void_p]; cls = lambda: k.GetPriorityClass(k.GetCurrentProcess()); "
                "a = cls(); r = pc.ensure_normal_priority(); print(a, r, cls(), pc.ensure_normal_priority())")
        for flag, before in ((subprocess.BELOW_NORMAL_PRIORITY_CLASS, 0x4000), (subprocess.IDLE_PRIORITY_CLASS, 0x40)):
            r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=30,
                               creationflags=flag)
            self.assertEqual(r.stdout.split(), [str(before), "True", str(0x20), "False"], r.stderr)
        r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=30,
                           creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        self.assertEqual(r.stdout.split(), [str(0x20), "False", str(0x20), "False"], r.stderr)  # 보통이면 그대로

    def test_pid_alive(self):
        self.assertTrue(pc.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        time.sleep(0.2)
        self.assertFalse(pc.pid_alive(p.pid))

    def test_local_machine_stats(self):
        d = pc.local_machine_stats()
        if pc.IS_MAC:
            self.assertIsNone(d)  # macOS 는 machines.py 의 원래 bash 스크립트
            return
        self.assertGreaterEqual(d["cpu"], 0)
        self.assertLessEqual(d["cpu"], 100)
        self.assertGreater(d["mem"], 0)
        self.assertGreater(d["disk_total_kb"], d["disk_avail_kb"])
        self.assertLess(d["boot"], time.time())
        import machines

        st = machines._probe("This PC", None)
        self.assertTrue(st.online)
        self.assertGreater(st.mem_gb, 0)


class HookScanTest(unittest.TestCase):
    """대시보드가 세션 상태를 읽을 때 살아 있는 세션 프로세스를 건드리지 않아야 한다.
    (Windows 에서 os.kill(pid, 0) 은 그 프로세스를 강제 종료한다)"""

    def test_scan_keeps_live_session_and_removes_dead(self):
        home = tempfile.mkdtemp()
        agents = Path(home) / ".cache" / "d200" / "agents"
        agents.mkdir(parents=True)
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.kill)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        now = time.time()
        for name, pid in (("live", live.pid), ("dead", dead.pid)):
            (agents / f"{name}.json").write_text(json.dumps(
                {"id": name, "pid": pid, "project": "p", "agent": "claude-code", "status": "working",
                 "updated": now, "started": now}))
        env = {"HOME": home, "USERPROFILE": home}
        with mock.patch.dict(os.environ, env):
            import hook_agents

            items = hook_agents._scan(None)
        self.assertEqual([d["id"] for d in items], ["live"])
        self.assertIsNone(live.poll(), "scan killed a live session process")
        self.assertFalse((agents / "dead.json").exists())


@unittest.skipUnless(pc.IS_WINDOWS, "Windows only")
class WindowsHookTest(unittest.TestCase):
    def test_done_button_opens_latest_unread_codex_chat(self):
        import dashboard
        import hook_agents

        older = "00000000-0000-4000-8000-000000000001"
        newer = "00000000-0000-4000-8000-000000000002"
        records = [dict(id="codex-" + tid, session=tid, project="demo", platform="win32",
                        app="chatgpt", agent="codex", status="done", updated=i)
                   for i, tid in enumerate((older, newer), 1)]
        deck = dashboard.Dashboard.__new__(dashboard.Dashboard)
        deck._studio_lock = dashboard.threading.RLock()
        deck.acked = set()
        deck.last_focus = ("", 0, 0)
        deck.row_lock_until = 0
        deck.row_names = []
        deck.render = mock.Mock()
        with mock.patch.object(hook_agents, "_scan", return_value=records), \
                mock.patch.object(hook_agents, "_sessions", {}), mock.patch.object(dashboard, "open_target") as launch:
            deck.set_studio(hook_agents.state([None]))
            launch.return_value = False
            deck.on_studio_press(0)
            self.assertEqual(deck.studio.done, 2)
            launch.return_value = True
            deck.on_studio_press(0)
            launch.assert_called_with("codex://threads/" + newer)
            self.assertEqual(deck.studio.done, 1)
            deck.on_studio_press(0)
            launch.assert_called_with("codex://threads/" + older)
            self.assertEqual(deck.studio.done, 0)

            records[1].update(turn_id="next-turn", updated=3)
            refreshed = hook_agents.state([None])
            self.assertNotEqual(dashboard.signature(deck.raw_studio), dashboard.signature(refreshed))
            deck.set_studio(refreshed)
            self.assertEqual(deck.studio.done, 1)
            deck.on_studio_press(0)
            launch.assert_called_with("codex://threads/" + newer)

    def test_lineage_skips_shells(self):
        """python → cmd → python(훅) 처럼 셸을 거쳐도 셸이 아닌 조상을 에이전트로 고른다."""
        script = Path(tempfile.mkdtemp()) / "lineage.py"
        script.write_text("import sys, json; sys.path.insert(0, r'%s'); import agent_hook; "
                          "print(json.dumps(agent_hook._win_lineage()))" % (ROOT / "hooks"), encoding="utf-8")
        # cmd /s /c ""exe" "file"" : 공백이 든 경로(C:\Users\User Name)도 그대로 넘긴다
        r = subprocess.run(f'cmd /s /c ""{sys.executable}" "{script}""', capture_output=True, text=True, timeout=30)
        pid, name, _app_pid, _app = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertNotIn(name, ("cmd.exe", "python.exe", "conhost.exe"))
        self.assertTrue(pc.pid_alive(pid))

    def test_lineage_finds_unknown_windowed_app(self):
        """목록에 없는 앱: 에이전트 위쪽에서 보이는 창을 가진 첫 조상을 앱으로 (창 없는 같은 이름 보조 프로세스는 건너뜀).
        탐색기 등 시스템 프로세스에 닿으면 멈춘다. 아는 앱은 지금처럼 이름으로 찾고 창은 살피지 않는다."""
        sys.path.insert(0, str(ROOT / "hooks"))
        import agent_hook

        procs = {
            # Codex 데스크톱 앱: codex.exe → ChatGPT.exe(창 없음) → ChatGPT.exe(창) → sihost
            9: (10, "codex-computer-use.exe"),
            10: (11, "codex.exe"), 11: (12, "chatgpt.exe"), 12: (13, "chatgpt.exe"), 13: (14, "sihost.exe"),
            14: (0, "svchost.exe"),
            # 탐색기에서 띄운 셸: 탐색기 창으로 가면 안 된다
            20: (21, "claude.exe"), 21: (22, "pwsh.exe"), 22: (0, "explorer.exe"),
            # Windows Terminal (아는 앱)
            30: (31, "claude.exe"), 31: (32, "pwsh.exe"), 32: (22, "windowsterminal.exe"),
            # 부모가 없는 백그라운드 codex.exe (터미널 Codex 의 작업 프로세스)
            40: (0, "codex.exe"),
        }
        wins = {12, 22, 32}
        cases = {9: (10, "codex.exe", 12, "chatgpt"), 10: (10, "codex.exe", 12, "chatgpt"),
                 20: (20, "claude.exe", 0, ""),
                 30: (30, "claude.exe", 32, "terminal"), 40: (40, "codex.exe", 0, "")}
        for start, want in cases.items():
            asked = []
            with mock.patch.object(agent_hook, "_win_procs", return_value=procs), \
                    mock.patch.object(agent_hook.os, "getppid", return_value=start):
                got = agent_hook._win_lineage(window_pids=lambda: asked.append(1) or wins)
            self.assertEqual(got, want, start)
            if start == 30:
                self.assertEqual(asked, [], "known app must not enumerate windows")

    def test_lineage_skips_codex_computer_use_notify(self):
        """Codex 앱 업데이트가 notify 앞에 codex-computer-use.exe 를 끼워 넣어도(훅은 그 자식) 에이전트는 codex.exe.
        computer-use 는 곧 끝나서, 그걸 에이전트로 적으면 대시보드가 끝난 세션으로 보고 기록을 지운다."""
        sys.path.insert(0, str(ROOT / "hooks"))
        import agent_hook

        procs = {
            5: (6, "codex-computer-use.exe"), 6: (10, "codex.exe"),
            10: (11, "codex.exe"), 11: (12, "chatgpt.exe"), 12: (13, "chatgpt.exe"), 13: (14, "sihost.exe"),
            14: (0, "svchost.exe"),
            # 터미널 Codex: codex.exe → pwsh → Windows Terminal
            7: (8, "codex-computer-use.exe"), 8: (9, "codex.exe"), 9: (32, "pwsh.exe"), 32: (0, "windowsterminal.exe"),
        }
        for start, want in {5: (6, "codex.exe", 12, "chatgpt"), 7: (8, "codex.exe", 32, "terminal")}.items():
            with mock.patch.object(agent_hook, "_win_procs", return_value=procs), \
                    mock.patch.object(agent_hook.os, "getppid", return_value=start):
                self.assertEqual(agent_hook._win_lineage(window_pids=lambda: {12, 32}), want, start)

    def test_focus_unknown_app_raises_its_window(self):
        """모르는 앱(예: Codex 앱 chatgpt)의 세션: 탭 찾기 없이 그 앱 창을 앞으로."""
        import hook_agents

        d = {"platform": "win32", "agent": "codex", "title": "2026년 CTF 대회 조사", "pid": 10,
             "app": "chatgpt", "app_pid": 12, "_ssh": None}
        with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                mock.patch.object(pc, "select_terminal_tab") as sel, \
                mock.patch.object(pc, "activate_pid", return_value=True) as act:
            self.assertTrue(hook_agents.focus_session("local:a"))
        sel.assert_not_called()
        act.assert_called_once_with(12)

    def test_focus_finds_app_at_press_time_when_record_has_none(self):
        """기록에 앱이 비어 있으면 누를 때 에이전트 pid 에서 다시 찾는다. 못 찾으면 지금처럼 탭 제목으로."""
        import hook_agents

        d = {"platform": "win32", "agent": "codex", "title": "2026년 CTF 대회 조사", "pid": 10,
             "app": "", "app_pid": 0, "_ssh": None}
        with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                mock.patch.object(hook_agents, "_window_app", return_value=(12, "chatgpt")) as wa, \
                mock.patch.object(pc, "select_terminal_tab") as sel, \
                mock.patch.object(pc, "activate_pid", return_value=True) as act:
            self.assertTrue(hook_agents.focus_session("local:a"))
        wa.assert_called_once_with(10)
        sel.assert_not_called()
        act.assert_called_once_with(12)
        with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                mock.patch.object(hook_agents, "_window_app", return_value=(0, "")), \
                mock.patch.object(pc, "activate_hwnd", return_value=True), \
                mock.patch.object(pc, "select_terminal_tab", return_value=(77, "42.1")) as sel:
            self.assertTrue(hook_agents.focus_session("local:a"))
        sel.assert_called_once_with(0, ["2026년 CTF 대회 조사"], tab_id="")  # 터미널 Codex: 원래대로

    def test_tab_found_by_claude_session_name(self):
        """탭 이름이 대화 제목이 아니라 Claude Code 세션 이름(myproject-6e)일 때도 그 탭으로 (누르기 · 본 것 확인)."""
        import hook_agents

        root = Path(tempfile.mkdtemp())
        (root / "sessions").mkdir()
        (root / "sessions" / "11.json").write_text(json.dumps({"pid": 11, "name": "myproject-6e"}))
        (root / "sessions" / "12.json").write_text(json.dumps({"pid": 99, "name": "남의 기록"}))  # pid 가 다르면 무시
        d = {"platform": "win32", "agent": "claude-code", "title": "세션 이름 질문", "pid": 11,
             "app": "terminal", "app_pid": 500, "_ssh": None}
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root)}):
            self.assertEqual(hook_agents.session_titles(d), ["세션 이름 질문", "myproject-6e"])
            self.assertEqual(hook_agents.session_titles({**d, "pid": 12}), ["세션 이름 질문"])
            self.assertEqual(hook_agents.session_titles({**d, "agent": "codex"}), ["세션 이름 질문"])
            with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                    mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                    mock.patch.object(pc, "activate_hwnd", return_value=True), \
                    mock.patch.object(pc, "select_terminal_tab", return_value=(77, "42.1.4.7")) as sel:
                self.assertTrue(hook_agents.focus_session("local:a"))
                sel.assert_called_once_with(500, ["세션 이름 질문", "myproject-6e"], tab_id="")
            with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                    mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                    mock.patch.object(pc, "IS_WINDOWS", True), \
                    mock.patch.object(pc, "foreground_terminal_tab_info", return_value=("42.9", "myproject-6e")):
                self.assertEqual(hook_agents.seen_terms(), ["local:a"])

    def test_window_app_uses_hook_rule(self):
        """대시보드의 _window_app 은 훅 파일의 규칙을 그대로 쓴다 (실제 프로세스: 이 테스트 프로세스)."""
        import hook_agents

        app_pid, app = hook_agents._window_app(os.getpid())
        self.assertIsInstance(app_pid, int)
        self.assertIsInstance(app, str)
        self.assertEqual(hook_agents._window_app(0x7FFFFFF0), (0, ""))  # 없는 프로세스

    def test_hook_writes_windows_record(self):
        home = tempfile.mkdtemp()
        env = {**os.environ, "HOME": home, "USERPROFILE": home}
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "t1", "cwd": str(ROOT)})
        subprocess.run(pc.python_cmd() + [str(ROOT / "hooks" / "agent_hook.py"), "claude"], input=payload,
                       text=True, env=env, timeout=30)
        rec = json.loads((Path(home) / ".cache" / "d200" / "agents" / "claude-code-t1.json").read_text())
        self.assertEqual(rec["platform"], "win32")
        self.assertEqual(rec["status"], "working")
        sys.path.insert(0, str(ROOT / "hooks"))
        import agent_hook

        self.assertEqual(rec["project"], agent_hook._project(str(ROOT)))  # git worktree 면 원래 저장소 이름
        self.assertTrue(pc.pid_alive(rec["pid"]), "recorded pid must outlive the hook (not the shell)")

    def test_hook_records_ai_title_for_tab_matching(self):
        """transcript 의 마지막 ai-title 을 기록한다 (Windows Terminal 탭 이름과 같다)."""
        home = Path(tempfile.mkdtemp())
        transcript = home / "t.jsonl"
        lines = [{"type": "ai-title", "aiTitle": "옛 제목"}, {"type": "user", "message": "x" * 1000},
                 {"type": "ai-title", "aiTitle": "D200H 포팅"}, {"type": "assistant"}]
        transcript.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines), encoding="utf-8")
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
        payload = json.dumps({"hook_event_name": "Stop", "session_id": "t2", "cwd": str(ROOT),
                              "transcript_path": str(transcript)})
        subprocess.run(pc.python_cmd() + [str(ROOT / "hooks" / "agent_hook.py"), "claude"], input=payload,
                       text=True, env=env, timeout=30, encoding="utf-8")
        rec = json.loads((home / ".cache" / "d200" / "agents" / "claude-code-t2.json").read_text())
        self.assertEqual(rec["title"], "D200H 포팅")
        self.assertEqual(rec["status"], "done")

    def test_hook_records_codex_thread_name(self):
        """Codex: notify 의 thread-id 로 session_index.jsonl 의 thread_name 을 찾아 기록한다."""
        home = Path(tempfile.mkdtemp())
        codex_home = home / ".codex"
        codex_home.mkdir()
        (codex_home / "session_index.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"id": "th-1", "thread_name": "옛 이름"}, {"id": "th-2", "thread_name": "다른 대화"},
            {"id": "th-1", "thread_name": "demo 구현 및 검증 진행"}]), encoding="utf-8")
        day = codex_home / "sessions" / "2026" / "11" / "21"
        day.mkdir(parents=True)
        (day / "rollout-2026-11-21T23-19-50-th-1.jsonl").write_text("{}")  # th-1 만 기록이 있는 진짜 대화
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(codex_home)}
        agents = home / ".cache" / "d200" / "agents"
        for tid in ("th-1", "th-aux"):  # th-aux: 기록 없는 내부 보조 대화
            payload = json.dumps({"type": "agent-turn-complete", "thread-id": tid, "cwd": str(ROOT)})
            subprocess.run(pc.python_cmd() + [str(ROOT / "hooks" / "agent_hook.py"), "codex", payload],
                           env=env, timeout=30)
        rec = json.loads((agents / "codex-th-1.json").read_text())
        self.assertEqual(rec["title"], "demo 구현 및 검증 진행")
        self.assertEqual(rec["status"], "done")
        self.assertFalse((agents / "codex-th-aux.json").exists(), "aux thread without rollout must be skipped")

    def test_codex_subagent_thread_is_not_an_alert(self):
        """Codex 하위 에이전트 대화(rollout 첫 줄에 parent_thread_id): 알림 없이(top=False), 누르면 띄운 대화의 탭."""
        import hook_agents

        home = Path(tempfile.mkdtemp())
        codex_home = home / ".codex"
        day = codex_home / "sessions" / "2026" / "11" / "29"
        day.mkdir(parents=True)
        (codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": "th-main", "thread_name": "메인 대화"}, ensure_ascii=False), encoding="utf-8")
        meta = {"type": "session_meta", "payload": {"id": "th-sub", "parent_thread_id": "th-main",
                                                    "base_instructions": {"text": "x" * 20000}}}
        (day / "rollout-2026-11-29T01-29-27-th-sub.jsonl").write_text(json.dumps(meta) + "\n{}\n")
        (day / "rollout-2026-11-29T01-23-07-th-main.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "th-main"}}) + "\n")
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(codex_home)}
        agents = home / ".cache" / "d200" / "agents"
        for tid in ("th-main", "th-sub"):
            payload = json.dumps({"type": "agent-turn-complete", "thread-id": tid, "cwd": str(ROOT)})
            subprocess.run(pc.python_cmd() + [str(ROOT / "hooks" / "agent_hook.py"), "codex", payload],
                           env=env, timeout=30)
        main = json.loads((agents / "codex-th-main.json").read_text())
        sub = json.loads((agents / "codex-th-sub.json").read_text())
        self.assertTrue(main["top"])
        self.assertNotIn("parent", main)
        self.assertEqual((sub["top"], sub["parent"]), (False, "th-main"))
        self.assertNotIn("title", sub)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            self.assertEqual(hook_agents.session_titles(sub), ["메인 대화"])

    def test_codex_title_resolved_at_press_time(self):
        """새 대화는 알림보다 제목이 늦게 기록된다 → 누를 때 dashboard 가 다시 찾는다."""
        import hook_agents

        codex_home = Path(tempfile.mkdtemp())
        (codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": "th-9", "thread_name": "Calculate 1+1"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            self.assertEqual(hook_agents._codex_title("th-9"), "Calculate 1+1")
            self.assertEqual(hook_agents._codex_title("nope"), "")

    def test_tab_matches(self):
        self.assertTrue(pc.tab_matches("◐ jakeparkcolde-agentdeck D200H 포팅", "jakeparkcolde-agentdeck D200H 포팅"))
        self.assertTrue(pc.tab_matches("demo 구현 및 검증 진행 | demo", "demo 구현 및 검증 진행"))  # Codex
        self.assertFalse(pc.tab_matches("demo 구현", "demo"))  # 앞부분만 같으면 다른 탭
        self.assertFalse(pc.tab_matches("PowerShell", ""))

    def test_seen_terms_picks_sessions_of_foreground_tab(self):
        """맨 앞 Windows Terminal 탭에서 도는 세션만 '본 것' 으로 고른다."""
        import hook_agents

        sessions = {
            "local:claude-code-a": {"platform": "win32", "agent": "claude-code", "title": "D200H 포팅", "_ssh": None},
            "local:claude-code-b": {"platform": "win32", "agent": "claude-code", "title": "다른 작업", "_ssh": None},
            "studio:claude-code-c": {"platform": "win32", "agent": "claude-code", "title": "D200H 포팅", "_ssh": "studio"},
        }
        with mock.patch.dict(hook_agents._sessions, sessions, clear=True), \
                mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                mock.patch.object(pc, "IS_WINDOWS", True), \
                mock.patch.object(pc, "foreground_terminal_tab_info", return_value=("42.1.4.7", "✳ D200H 포팅")):
            self.assertEqual(hook_agents.seen_terms(), ["local:claude-code-a"])
        with mock.patch.dict(hook_agents._sessions, sessions, clear=True), \
                mock.patch.object(pc, "IS_WINDOWS", True), \
                mock.patch.object(pc, "foreground_terminal_tab_info", return_value=None):  # 맨 앞이 터미널이 아님
            self.assertEqual(hook_agents.seen_terms(), [])

    def test_seen_terms_follows_renamed_tab(self):
        """이름으로 한 번 찾은 탭은 탭번호를 기억해서, 탭 이름이 바뀐 뒤에도 같은 탭으로 본다."""
        import hook_agents

        sessions = {"local:a": {"platform": "win32", "agent": "claude-code", "title": "D200H 포팅", "pid": 11, "_ssh": None}}
        fg = mock.Mock(return_value=("42.1.4.7", "✳ D200H 포팅"))
        with mock.patch.dict(hook_agents._sessions, sessions, clear=True), \
                mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                mock.patch.object(pc, "IS_WINDOWS", True), \
                mock.patch.object(pc, "foreground_terminal_tab_info", fg):
            self.assertEqual(hook_agents.seen_terms(), ["local:a"])  # 이름으로 찾고 기억
            fg.return_value = ("42.1.4.7", "내가 바꾼 이름")
            self.assertEqual(hook_agents.seen_terms(), ["local:a"])  # 이름이 달라도 같은 탭
            fg.return_value = ("42.1.4.9", "내가 바꾼 이름")
            self.assertEqual(hook_agents.seen_terms(), [])  # 다른 탭
            # 같은 세션을 다른 탭에서 resume (새 pid): 옛 탭번호는 쓰지 않는다
            hook_agents._sessions["local:a"] = {**sessions["local:a"], "pid": 12}
            fg.return_value = ("42.1.4.7", "내가 바꾼 이름")
            self.assertEqual(hook_agents.seen_terms(), [])

    def test_focus_uses_and_learns_tab_id(self):
        """칸을 누르면 기억한 탭번호를 넘기고, 고른 탭의 번호를 새로 기억한다. 끝난 세션의 번호는 버린다."""
        import hook_agents

        d = {"platform": "win32", "agent": "claude-code", "title": "D200H 포팅", "pid": 11,
             "app": "terminal", "app_pid": 500, "_ssh": None}
        with mock.patch.dict(hook_agents._sessions, {"local:a": d}, clear=True), \
                mock.patch.dict(hook_agents._tab_ids, {}, clear=True), \
                mock.patch.object(pc, "activate_hwnd", return_value=True), \
                mock.patch.object(pc, "select_terminal_tab", return_value=(77, "42.1.4.7")) as sel:
            self.assertTrue(hook_agents.focus_session("local:a"))
            sel.assert_called_with(500, ["D200H 포팅"], tab_id="")  # 처음: 이름으로
            self.assertEqual(hook_agents._tab_ids, {"local:a@11": "42.1.4.7"})
            self.assertTrue(hook_agents.focus_session("local:a"))
            sel.assert_called_with(500, ["D200H 포팅"], tab_id="42.1.4.7")  # 다음: 기억한 탭부터
            hook_agents._sessions.clear()
            hook_agents._prune_tab_ids()
            self.assertEqual(hook_agents._tab_ids, {})

    def test_foreground_tab_helper_is_reused(self):
        """맨 앞 탭 읽기: PowerShell 을 한 번 띄워 계속 쓴다 (두 번째부터 빠르다)."""
        first = pc.foreground_terminal_tab(timeout=20)
        proc = pc._fg_tab._proc
        t0 = time.perf_counter()
        second = pc.foreground_terminal_tab()
        self.assertIs(pc._fg_tab._proc, proc, "helper process must be reused")
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual(type(first), type(second))

    def test_foreground_tab_helper_closes_when_idle(self):
        """한동안 묻지 않으면 PowerShell 도우미를 끄고(메모리), 다시 물으면 새로 띄운다."""
        helper = pc._ForegroundTab(idle_sec=1)
        self.addCleanup(helper.close)
        first = helper.query(timeout=20)
        self.assertTrue(helper.running)
        pid = helper._proc.pid
        time.sleep(3)
        self.assertFalse(helper.running, "helper should be closed after idle")
        self.assertFalse(pc.pid_alive(pid), "helper process should be gone")
        second = helper.query(timeout=20)  # 다시 물으면 새로 띄운다
        self.assertTrue(helper.running)
        self.assertEqual(type(first), type(second))

    def test_select_tab_uses_running_helper(self):
        """탭 고르기도 떠 있는 도우미로: 누를 때마다 PowerShell 을 새로 띄우지 않는다 (예전엔 한 번에 1초 넘게)."""
        self.assertEqual(pc.select_terminal_tab(0, "no such tab zzz-agentdeck", dry_run=True), (0, ""))
        proc = pc._fg_tab._proc
        with mock.patch.object(pc.subprocess, "run") as one_shot:  # (시간은 재지 않음: 보통 40ms 지만 부하 때 흔들린다)
            self.assertEqual(pc.select_terminal_tab(0, ["없는 탭 zzz", "no such zzz-2"], dry_run=True), (0, ""))
        one_shot.assert_not_called()
        self.assertIs(pc._fg_tab._proc, proc, "helper process must be reused")
        # 맨 앞 탭 읽기도 같은 도우미로 계속 된다
        self.assertIn(type(pc.foreground_terminal_tab()), (str, type(None)))

    def test_select_tab_falls_back_when_helper_fails(self):
        """도우미가 답하지 못하면(멈춤·죽음) 예전처럼 PowerShell 을 한 번 띄워 고른다."""
        helper = mock.Mock()
        helper.select.return_value = None
        done = subprocess.CompletedProcess([], 0, stdout="777 42.1.2\n", stderr="")
        with mock.patch.object(pc, "_fg_tab", helper), \
                mock.patch.object(pc.subprocess, "run", return_value=done) as one_shot:
            self.assertEqual(pc.select_terminal_tab(5, ["제목", "myproject-6e"], tab_id="42.1"), (777, "42.1.2"))
        helper.select.assert_called_once_with(["제목", "myproject-6e"], "42.1", 5, False)
        env = one_shot.call_args.kwargs["env"]
        self.assertEqual(env["AGENTDECK_TAB_TITLE"], "제목\nmyproject-6e")
        self.assertEqual((env["AGENTDECK_TAB_ID"], env["AGENTDECK_APP_PID"]), ("42.1", "5"))

    def test_helper_select_parses_answers(self):
        """도우미 답: "S:<창> <탭번호>" = 찾음, "S:-" = 없음, 그 밖(답 없음) = None. 보내는 줄은 base64 JSON."""
        import base64

        helper = pc._ForegroundTab()
        sent = []

        def ask(answer):
            def f(line, timeout):
                sent.append(line)
                return answer
            return f

        with mock.patch.object(helper, "_ask", ask("S:197268 42.1.4.7")):
            self.assertEqual(helper.select(["✳ 한글 제목"], "", 0, True), (197268, "42.1.4.7"))
        req = json.loads(base64.b64decode(sent[0][2:]).decode("utf-8"))
        self.assertEqual(req, {"titles": ["✳ 한글 제목"], "tab_id": "", "app_pid": 0, "dry": True})
        with mock.patch.object(helper, "_ask", ask("S:-")):
            self.assertEqual(helper.select(["x"], "", 0, True), (0, ""))
        with mock.patch.object(helper, "_ask", ask(None)):
            self.assertIsNone(helper.select(["x"], "", 0, True))
        with mock.patch.object(helper, "_ask", ask("T:42.1|old answer")):  # 다른 종류의 답
            self.assertIsNone(helper.select(["x"], "", 0, True))

    def test_select_tab_no_match_returns_zero(self):
        self.assertEqual(pc.select_terminal_tab(0, "no such tab zzz-agentdeck"), (0, ""))
        self.assertEqual(pc.select_terminal_tab(0, "", tab_id="42.0.0.0", dry_run=True), (0, ""))
        self.assertEqual(pc.select_terminal_tab(0, ["no such zzz-1", "no such zzz-2"], dry_run=True), (0, ""))
        self.assertEqual(pc.select_terminal_tab(0, ["", " "]), (0, ""))  # 후보가 비면 PowerShell 을 띄우지 않는다


if __name__ == "__main__":
    unittest.main()
