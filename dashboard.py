"""D200 LLM 한도 + 에이전트 스튜디오 현황 대시보드 (페이지 넘김).

페이지: 1 요약 / 2 Codex 통계 또는 한도 그리드 / 3 스튜디오(Herdr)
하단 줄: [◀ 이전][갱신 · 길게 누르면 밝기][다음 ▶] + 오른쪽 넓은 칸 시계

실행: .venv/bin/python dashboard.py
"""

from __future__ import annotations

from pathlib import Path
import signal
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from clock import render_clock, render_message, render_worktree_summary
from d200 import SMALL_BACKGROUND, Button, InputEvent
from drivers import open_deck
from machines import MACHINES, WINDOWS_PC, MachineStat, machine_stats
from pages import (LLM, Limit, codex_token_rows, color_for, nav, nav_device, nav_worktrees, page_codex,
                   page_device, page_grid, page_machines, page_studio, page_summary, page_windows_pc, page_worktrees, pct)
from aquarium import Aquarium

from config import AGENT_SOURCE, CFG
from hook_agents import codex_chat_url
from platform_compat import open_target
from i18n import t
import hook_agents
import platform_compat
import parcels
import parcels_import
import web_credits
import updater
import weather
import intro
from sfx import ambient, play
from fireplace import Fireplace
from scenes import Beach, Rain
from mole import MOLE_HOSTS, dryrun_info, empty_trash, mole_status, refresh_dryrun, run_clean, run_purge, trash_info
from worktrees import Worktree, ask_tower, open_in_herdr, remove_worktree, worktrees
from remote_agy import HOST as AGY_HOST
from remote_agy import agy_quota
import remote_agy
from remote_herdr import (TOWER_SPACE, StudioState, TowerMeta, Workspace, alert_keys, alert_keys_for_terms, apply_ack,
                          focus, studio_state, tower_meta, tower_split, unzoom_pane, zoom_pane)
from usage import CodexUsage, claude_usage, codex_live, codex_usage

REFRESH_SEC = 30
BRIGHTNESS_STEPS = [20, 50, 80, 100]
LONG_PRESS = 0.8
W5, WEEK = timedelta(hours=5), timedelta(days=7)
HOME_PAGE = 0
CLOCK_PAGES = (1, 2, 4)  # 시계 칸을 길게 누르면 업데이트
HOME_WEATHER = CFG.get("home_weather")
CODEX_STATS = CFG.get("codex_stats", False)
PARCELS_ON = bool((CFG.get("parcels") or {}).get("enabled"))  # 택배(해외 직구) 도착 예상 페이지
# 웹으로만 보이는 크레딧 (한도 표에서 LLM 다음 열): 이름, 색
WEB_CREDITS = [(k, n, c) for k, n, c in (("flow", "FLOW", "#4285f4"), ("higgsfield", "HIGGS", "#c6f432"))
               if (CFG.get(k) or {}).get("enabled")]
PARCEL_PAGE = 8
SCENE_PICKER_PAGE = 10
AQUA_PAGE = 20  # 선택한 장면 재생 · 자동 화면보호기

# 홈의 물리 버튼 번호를 페이지 번호로 쓴다. 비어 있는 칸은 화살표로도 건너뛴다.
HOME_ITEMS = {
    1: ("요약", "한도·작업", "chart", "#7aa2f7"),
    2: ("Codex", t("사용 통계", "Usage"), "codex", "#73daca") if CODEX_STATS else ("한도", "LLM 상세", "hourglass", "#bb9af7"),
    3: ("작업 현황", "에이전트", "robot", "#9ece6a"),
    4: (t("내 PC", "This PC") if WINDOWS_PC else "머신", "CPU·디스크", "computer", "#73daca"),
    SCENE_PICKER_PAGE: ("어항", "물멍 · 불멍 · 비 · 바다", "fish", "#7dcfff"),
}
if PARCELS_ON:
    HOME_ITEMS[PARCEL_PAGE] = ("택배", "도착 예상", "parcel", "#ff9e64")
PAGE_ORDER = sorted(HOME_ITEMS)
PAGES = PAGE_ORDER[-1]
AQUA_FPS = 5
WT_PAGE = 16  # 워크트리: 작업 현황 넓은 칸에서 들어가는 하위 페이지 (넘김 순서 밖)
DEV_PAGE = 17  # 기기 상세: 머신 페이지에서 컴퓨터를 눌러 들어가는 하위 페이지
WT_POLL_SEC = 60
ARM_SEC = 10  # 길게 한 번 누른 뒤 확인 대기 시간
MACHINE_POLL_SEC = 60
PC_POLL_SEC = 5
STUDIO_POLL_SEC = 5
REPEAT_WINDOW = 30  # 같은 칸 반복 누름으로 보는 시간(초)
# Windows · 훅 방식: 깜빡이는 세션의 Windows Terminal 탭을 맨 앞에서 보고 있으면 확인한 것으로 친다 (config "seen_ack": false 로 끔)
SEEN_ACK = platform_compat.IS_WINDOWS and AGENT_SOURCE == "hooks" and CFG.get("seen_ack", True)
SEEN_POLL_SEC = 2


def signature(s: StudioState) -> tuple:
    """화면에 영향을 주는 스튜디오 상태 요약 (바뀌었을 때만 다시 그리기)."""
    return (s.online, tuple((
        w.name, w.working, w.attention, w.done, w.idle,
        tuple(w.attention_terms), tuple(w.done_terms), tuple(w.working_terms),
        tuple(sorted(w.agents.items())), tuple(sorted(w.alert_tokens.items())),
        tuple((m.term, m.app, m.status, m.top, m.alert_token, m.tab, m.pane) for m in w.members),
    ) for w in s.workspaces))


def _agy_label(name: str) -> str:
    lower = name.lower()
    if "gemini" in lower:
        return "GEM"
    if any(part in lower for part in ("claude", "gpt", "3p")):
        return "3P"
    return "".join(c for c in name if c.isascii() and c.isalnum())[:4].upper() or "GRP"


def collect_llms(pool: ThreadPoolExecutor, codex_log: CodexUsage | None = None) -> list[LLM]:
    """Claude(statusline 스냅샷), Codex(실시간), agy(config 의 agy.host) 한도를 모은다."""
    f_codex = pool.submit(codex_live)
    f_agy = pool.submit(agy_quota)
    cu = claude_usage()
    xu = f_codex.result() or codex_log or codex_usage()
    ag = f_agy.result()

    def lim(used, reset, win):
        return Limit(None if used is None else 1 - used / 100, reset, win)

    claude = LLM("CLAUDE", "#d97757",
                 five=lim(cu.five_hour.used_percent, cu.five_hour.resets_at, W5),
                 week=lim(cu.seven_day.used_percent, cu.seven_day.resets_at, WEEK))
    # 주간 단독 계정과 5시간·주간을 모두 제공하는 계정은 primary의 기간이 다르다.
    five, week = (xu.primary, xu.secondary) if xu.primary_window_min == 300 else (xu.secondary, xu.primary)
    codex = LLM("CODEX", "#10a37f", week=lim(week.used_percent, week.resets_at, WEEK))
    if five.used_percent is not None:
        codex.five = lim(five.used_percent, five.resets_at, W5)
    out = [claude]
    if Path(f"{Path.home()}/.codex").exists():  # Codex 를 한 번도 안 쓴 맥이면 칸을 빼고 앞으로 당긴다
        out.append(codex)
    if not AGY_HOST:  # agy 주소를 설정하지 않았으면 표시 안 함
        return out
    agy = LLM("AGY", "#7aa2f7", login=ag is None and remote_agy.login_needed)
    groups: dict[str, dict[str, remote_agy.Bucket | None]] = {}
    for b in ag or []:
        group = groups.setdefault(b.group, {"5h": None, "weekly": None})
        previous = group.get(b.window)
        if previous is None or b.remaining < previous.remaining:
            group[b.window] = b

    weekly = [group["weekly"] for group in groups.values() if group["weekly"] is not None]
    five = min((b for b in ag or [] if b.window == "5h"), key=lambda b: b.remaining, default=None)
    week = weekly[0] if weekly else None
    if len(weekly) >= 2:
        week = max(weekly, key=lambda b: (b.remaining, "gemini" in b.group.lower()))
        five = groups[week.group]["5h"] or five
        other = min((b for b in weekly if b is not week), key=lambda b: b.remaining)
        other_label = _agy_label(other.group)
        rows = [("5H", five.remaining if five else None),
                (_agy_label(week.group), week.remaining), (other_label, other.remaining)]
        agy.bars = [(label, remaining, color_for(remaining), pct(remaining)) for label, remaining in rows]
        agy.week_note = f"{other_label} {pct(other.remaining)}"

    if five:
        agy.five = Limit(five.remaining, five.reset, W5)
    if week:
        agy.week = Limit(week.remaining, week.reset, WEEK)
    return out + [agy]


class LoggingPool(ThreadPoolExecutor):
    """백그라운드 작업에서 난 예외를 로그에 남긴다 (조용히 묻히지 않게)."""

    def submit(self, fn, /, *args, **kwargs):
        fut = super().submit(fn, *args, **kwargs)

        def done(f):
            if f.exception():
                print(f"{datetime.now():%H:%M:%S} task error in {getattr(fn, '__name__', fn)}: {f.exception()!r}",
                      flush=True)

        fut.add_done_callback(done)
        return fut


class Dashboard:
    def __init__(self) -> None:
        # 장치가 없어도 시작하고, 케이블을 뽑았다 꽂으면(다른 컴퓨터로 옮겼다 돌아와도) 이어서 그린다
        self.deck = open_deck(reconnect=True)
        self.deck.on_event = self.on_event
        self.deck.on_connect = self.on_reconnect
        self.pool = LoggingPool(max_workers=8)
        self.page = 1
        self.brightness_idx = 2
        self.llms: list[LLM] = []
        self.codex_log: CodexUsage | None = None
        self.studio = StudioState(False, [])
        self._studio_poll: Future | None = None
        self.pressed_at: dict[int, float] = {}
        self.fetch_now = threading.Event()
        self.stop = threading.Event()
        self.render_lock = threading.Lock()
        self.rendered_minute = ""
        self.blink_on = False
        self.machines: list[MachineStat] = []
        self.machines_at = 0.0
        self.pc_targets: dict[int, str] = {}
        self.pc_poll: Future | None = None
        self._studio_lock = threading.RLock()
        self.raw_studio = StudioState(False, [])  # Herdr 원본 상태
        self.acked: set[tuple[str, str]] = set()  # 눌러서 확인한 알림 (터미널, 상태)
        self.seen_busy = False  # ack_seen 이 도는 중 (겹쳐 돌지 않게)
        self.last_focus: tuple[str, int, float] = ("", 0, 0.0)  # (스페이스 이름, 누른 횟수, 시각)
        self.row_names: list[str] = []  # 3페이지 가운데 줄 스튜디오 순서
        self.row_lock_until = 0.0
        self.tower_meta = TowerMeta({}, {})
        self.zoomed_pane: str | None = None  # 대시보드가 확대해 둔 총괄 pane
        self.aquarium = Aquarium(int(CFG.get("aquarium_fish", 14)))  # 물고기 수 (config)
        self.fireplace = Fireplace()
        self.rain = Rain()
        self.beach = Beach()
        # 멍때리기 화면: aqua(물멍) | fire(불멍). 화면보호기는 config "screensaver_scene" (aqua·fire·번갈아 alternate)
        self.saver_cfg = CFG.get("screensaver_scene", "aqua")
        self.scene_kind = self.saver_cfg if self.saver_cfg in ("aqua", "fire", "rain", "beach") else "aqua"
        self.aqua_thread: threading.Thread | None = None
        self.aqua_entered = 0.0
        self.intro_on = False  # 시작 인트로 재생 중
        self.intro_skip = False
        self.weather: weather.Conditions | None = None
        self.weather_poll: Future | None = None
        self.weather_due = 0.0
        self.weather_failed = False
        self.parcels: list = []  # 택배 목록 (parcels.Parcel)
        self.parcels_at = 0.0
        self.parcels_import_at = time.time()  # 켜자마자 가져오지는 않음 (3시간 뒤부터)
        self.credits_at = 0.0
        self.parcel_sel: int | None = None  # 고른 택배 (넓은 칸에 이동 기록)
        self.parcel_off = 0  # 9개 넘으면 넘겨 보기
        self.intro_buttons: set[int] = set()  # 인트로를 건너뛴 버튼은 뗄 때 무시
        self.saver_from: int | None = None  # 화면보호기로 들어오기 전 페이지 (None 이면 직접 들어옴)
        self.last_input = time.time()
        self.saver_sec = float(CFG.get("screensaver_min", 10)) * 60  # 0 이면 화면보호기 끔
        self.wts: list[Worktree] | None = []
        self.wts_at = 0.0
        self.wt_armed: tuple[str, str, float] | None = None  # (경로, remove|ask, 만료 시각)
        self.wt_msg: tuple[str, list[str], str, float] | None = None  # (제목, 줄들, 색, 만료 시각)
        self.device_idx = 0  # 기기 상세 페이지에서 보고 있는 컴퓨터 (MACHINES 순서)
        self.mole: dict = {}  # 이름 → MoleStatus
        self.trash: dict = {}  # 이름 → (항목 수, GB)
        self.mole_at = 0.0
        self.dev_armed: tuple[str, str, float] | None = None  # (기기 이름, purge|trash, 만료)

    @property
    def brightness(self) -> int:
        return BRIGHTNESS_STEPS[self.brightness_idx]

    def on_reconnect(self) -> None:
        """장치가 (다시) 연결됨: 누르던 칸 기록을 버리고 지금 화면을 새로 그린다."""
        self.pressed_at.clear()
        self.intro_buttons.clear()
        self.last_input = time.time()  # 꽂자마자 화면보호기로 가지 않게
        self.pool.submit(self.render)

    # ---- 입력 ----
    def on_event(self, ev: InputEvent) -> None:
        if ev.kind != "button":
            return
        if ev.action == "press":
            self.pressed_at[ev.index] = time.time()
            if self.intro_on:  # 인트로: 아무 칸 = 건너뛰기
                self.intro_skip = True
                self.intro_buttons.add(ev.index)
                return
            if ev.index >= 13 and self.page in CLOCK_PAGES and updater.status()["behind"]:
                # 새 버전: 넓은 칸을 계속 누르고 있으면 업데이트 (떼면 취소)
                pressed_at = self.pressed_at[ev.index]
                threading.Timer(updater.HOLD_SEC, self.update_if_held, (ev.index, pressed_at)).start()
            return
        if ev.action != "release":
            return
        held = time.time() - self.pressed_at.pop(ev.index, time.time())
        self.last_input = time.time()
        if ev.index in self.intro_buttons:
            self.intro_buttons.discard(ev.index)
            return
        if self.page == AQUA_PAGE:  # 어항: 짧게 = 먹이, 길게 = 나가기
            if held >= LONG_PRESS:
                self.leave_aquarium()
            else:
                self.scene().feed(ev.index if ev.index < 13 else 13)
            return
        if self.page == DEV_PAGE and ev.index in (10, 12):  # 기기 상세 → 뒤로(머신) / 다음 기기
            if ev.index == 10:
                self.page = 4
            else:
                self.open_device((self.device_idx + 1) % len(MACHINES))
                return
            self.render()
        elif self.page == DEV_PAGE and ev.index < 10:
            self.on_device_press(ev.index, held)
        elif self.page == 4 and ev.index < 10:
            if WINDOWS_PC:
                target = self.pc_targets.get(ev.index)
                if target and not open_target(target):
                    self.toast("Windows", [t("열 수 없어요", "Could not open")], "#f7768e", 3)
            elif ev.index % 5 < min(4, len(MACHINES)):
                self.open_device(ev.index % 5)
        elif self.page == WT_PAGE and ev.index in (10, 12):  # 워크트리 → 뒤로(작업 현황) / 다음(머신)
            self.go_page(3 if ev.index == 10 else 4)
        elif self.page == 2 and CODEX_STATS and ev.index < 10:
            if ev.index < 5:
                self.fetch_now.set()
            elif self.codex_log:
                label, count, _ = codex_token_rows(self.codex_log)[ev.index - 5]
                self.toast(label, [f"{count:,} " + t("토큰", "tokens"), t("이 PC의 Codex 기록", "Local Codex logs")], "#7dcfff", 5)
        elif self.page in (1, 2) and held >= LONG_PRESS and self.login_llm(ev.index):
            # 로그인이 풀린 LLM 칸 길게: 터미널을 열어 사용자가 직접 로그인
            if remote_agy.via_collector:  # 수집기는 그 컴퓨터의 평소 로그인을 쓴다: SSH 로그인으로는 안 풀림
                self.toast("AGY", ["agy 컴퓨터에서", "agy 로그인"], "#7aa2f7", 6)
            else:
                ok = remote_agy.open_login()
                self.toast("AGY", ["터미널에서 로그인", "끝나면 agy 종료"] if ok else ["터미널을 못 열었어요"], "#7aa2f7", 6)
        elif ev.index in (10, 12):
            if self.page == HOME_PAGE:
                self.go_page(PAGE_ORDER[-1] if ev.index == 10 else PAGE_ORDER[0])
            else:
                step = -1 if ev.index == 10 else 1
                self.go_page(PAGE_ORDER[(PAGE_ORDER.index(self.page) + step) % len(PAGE_ORDER)])
        elif self.page == 3 and ev.index >= 13:  # 작업 현황의 넓은 칸 = 워크트리 버튼
            self.page = WT_PAGE
            self.render()
            self.pool.submit(self.refresh_worktrees)
        elif self.page == WT_PAGE and ev.index < 10:
            self.on_worktree_press(ev.index, held)
        elif self.page == 3 and ev.index < 10:
            self.on_studio_press(ev.index)
        elif self.page == 1 and ev.index == 8 and (self.studio.attention or self.studio.done):  # 요약 스튜디오 칸: 알림 있는 곳으로
            alerts = [w for w in self.studio.workspaces if w.attention] or [w for w in self.studio.workspaces if w.done]
            self.focus_ws(alerts[0])
        elif self.page == SCENE_PICKER_PAGE and ev.index < 10:
            kind = {0: "aqua", 1: "fire", 3: "rain", 4: "beach"}.get(ev.index % 5)
            if kind:
                self.enter_aquarium(saver=False, kind=kind)
            else:
                self.go_page(HOME_PAGE)
        elif self.page == HOME_PAGE and ev.index < 10:
            if ev.index + 1 in HOME_ITEMS:
                self.go_page(ev.index + 1)
        elif self.page == HOME_PAGE and ev.index >= 13:
            self.poll_weather(force=True)
        elif self.page in CLOCK_PAGES and ev.index >= 13:  # 시계 넓은 칸 짧게: 업데이트 안내
            st = updater.status()
            if st["behind"] and held < updater.HOLD_SEC:
                self.toast(f"새 버전 {st['behind']}개", [st["subject"][:22], "넓은 칸을 2초 누르고 있으면", "업데이트 후 다시 켜져요"],
                           "#9ece6a", 6)
            elif not st["behind"]:
                self.toast("최신 버전", ["업데이트 확인 중…" if not st["checked"] else "새 버전이 없어요"], "#7aa2f7", 3)
                self.pool.submit(updater.check, True)
        elif self.page == PARCEL_PAGE and (ev.index < 10 or ev.index >= 13):
            self.on_parcel_press(ev.index, held)
        elif ev.index == 11:
            if held >= LONG_PRESS:  # 길게: 밝기 순환
                self.brightness_idx = (self.brightness_idx + 1) % len(BRIGHTNESS_STEPS)
                self.deck.set_brightness(self.brightness)
                self.render()
            else:  # 짧게: 홈(바로가기)으로 + 즉시 갱신 (멍때리기 고르기 화면에서도 홈으로)
                if self.page != HOME_PAGE:
                    self.go_page(HOME_PAGE)
                else:
                    self.poll_weather(force=True)
                self.fetch_now.set()

    # ---- 인트로 · 홈 ----
    def go_page(self, page: int) -> None:
        self.page = page
        self.render()
        if page == 4 and WINDOWS_PC:
            self.poll_pc()
        if page == WT_PAGE:
            self.pool.submit(self.refresh_worktrees)

    def login_llm(self, idx: int) -> bool:
        """요약(1페이지)·한도(2페이지)에서 idx 칸이 '로그인 필요' 상태인 LLM 칸인지."""
        if idx >= 10:
            return False
        col = idx % 5
        if self.page == 1 and col >= 3:
            return False
        return col < len(self.llms) and self.llms[col].login

    def poll_weather(self, force: bool = False) -> None:
        if not HOME_WEATHER or (not force and time.monotonic() < self.weather_due):
            return
        if self.weather_poll is not None and not self.weather_poll.done():
            return

        def refresh() -> None:
            try:
                self.weather = weather.fetch(HOME_WEATHER)
                self.weather_failed = False
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.weather_failed = True
                print(f"{datetime.now():%H:%M:%S} weather: {exc}", flush=True)
            self.weather_due = time.monotonic() + (60 if self.weather_failed else 600)
            if self.page == HOME_PAGE:
                self.render()

        self.weather_poll = self.pool.submit(refresh)

    def render_home(self) -> None:
        if not self.deck.connected.is_set():
            return
        navs = nav(self.page, PAGES, self.brightness, ("홈", f"길게: 밝기 {self.brightness}"))
        if self.page == SCENE_PICKER_PAGE:
            body = {i: Button(bg="#101118") for i in range(10)}
            for col, (title, sub, icon, color) in ((0, ("물멍", "어항 · 물소리", "fish", "#7dcfff")),
                                                   (1, ("불멍", "벽난로 · 장작", "fire", "#ff7a3c")),
                                                   (3, ("비멍", "비 오는 창가", "rain", "#7aa2f7")),
                                                   (4, ("바다", "노을 · 파도", "wave", "#ff9e9e"))):
                body[col] = Button(image=intro.shortcut_tile(title, sub, icon, color))
                body[col + 5] = Button(image=intro.shortcut_tile(title, sub, icon, color))
            small = render_message("멍때리기", ["물멍 · 불멍 · 비멍 · 바다 중에 골라요", "가운데 칸: 돌아가기"], "#7dcfff")
        else:
            body = {i: Button(bg="#16161e") for i in range(10)}
            for page, item in HOME_ITEMS.items():
                body[page - 1] = Button(image=intro.shortcut_tile(*item))
            small = weather.render(HOME_WEATHER["name"], self.weather, self.weather_failed) if HOME_WEATHER else render_clock()
            navs[11] = Button(header="홈", title="갱신", sub=f"길게: 밝기 {self.brightness}", bg="#1f2233", accent="#565f89")
        try:
            self.deck.set_buttons({**body, **navs}, small_png=small)
            self.rendered_minute = datetime.now().strftime("%H:%M")
        except Exception as e:
            print(f"{datetime.now():%H:%M:%S} home render error: {e}", flush=True)

    def play_intro(self) -> None:
        """켜질 때 약 3초 인트로 → 홈. 아무 칸이나 누르면 건너뜀."""
        if not self.deck.connected.is_set():
            self.page = HOME_PAGE
            return
        self.intro_on, self.intro_skip = True, False
        sub = intro.version_text()
        play("intro")
        t0 = time.time()
        try:
            while not self.intro_skip and time.time() - t0 < intro.INTRO_SEC:
                f0 = time.time()
                tiles, wide = intro.intro_frame(time.time() - t0, sub)
                with self.render_lock:
                    self.deck.set_buttons({i: Button(image=p) for i, p in tiles.items()}, small_png=wide)
                time.sleep(max(0.0, 1 / intro.FPS - (time.time() - f0)))
        except Exception as e:
            print(f"intro error: {e}", flush=True)
        self.intro_on = False
        self.page = HOME_PAGE
        self.render()

    # ---- 택배 ----
    def refresh_parcels(self, force: bool = False) -> None:
        self.parcels = parcels.grouped(parcels.refresh(force))
        self.parcels_at = time.time()
        if self.page == PARCEL_PAGE:
            self.render()

    def refresh_credits(self) -> None:
        for key, _, _ in WEB_CREDITS:
            try:
                web_credits.run(key)
            except BaseException as e:  # 로그인 만료 등: 로그만 남기고 마지막 값 유지
                print(f"{datetime.now():%H:%M:%S} {key} credits: {e}", flush=True)
        if self.page == 2:
            self.render()

    def import_parcels(self) -> None:
        try:
            parcels_import.run()
        except BaseException as e:  # 로그인 만료 등: 로그만 남기고 계속
            print(f"{datetime.now():%H:%M:%S} parcels import: {e}", flush=True)
        self.refresh_parcels()

    def on_parcel_press(self, idx: int, held: float) -> None:
        shown = self.parcels[self.parcel_off:self.parcel_off + 9]
        if idx == 9 or idx >= 13:  # 요약 칸·넓은 칸: 9개씩 넘겨 보기 (한 쪽뿐이면 새로 조회)
            if len(self.parcels) > 9:
                self.parcel_off = (self.parcel_off + 9) % len(self.parcels)
                self.parcel_sel = None
                self.render()
            else:
                self.pool.submit(self.refresh_parcels, True)
            return
        if idx >= len(shown):
            return
        k = self.parcel_off + idx
        if held >= LONG_PRESS:  # 길게: 맥 브라우저에서 배송 조회 페이지 열기
            parcels.open_tracking(self.parcels[k])
            self.toast("배송 조회", [self.parcels[k].title[:16], "브라우저에서 열었어요"], "#ff9e64", 4)
            return
        self.parcel_sel = None if self.parcel_sel == k else k  # 짧게: 넓은 칸에 이동 기록
        self.render()

    def render_parcels(self) -> tuple[dict, bytes]:
        shown = self.parcels[self.parcel_off:self.parcel_off + 9]
        blink = int(time.time()) % 2 == 0
        body = {}
        for i in range(9):
            if i < len(shown):
                p = shown[i]
                body[i] = Button(image=parcels.parcel_tile(p.title, p.stage, parcels.when_text(p), blink,
                                                           self.parcel_sel == self.parcel_off + i))
            else:
                body[i] = Button(bg="#16161e")
        coming = [p for p in self.parcels if p.stage < parcels.STAGE["도착"]]
        today = sum(1 for p in coming if p.days_left() == 0)
        week = sum(1 for p in coming if (p.days_left() or 0) <= 7)
        body[9] = Button(image=parcels.summary_tile(len(coming), today, week))
        sel = self.parcel_sel
        small = parcels.wide_detail(self.parcels[sel]) if sel is not None and sel < len(self.parcels) \
            else parcels.wide_summary(self.parcels)
        return body, small

    # ---- 워크트리(하위 페이지) ----
    def refresh_worktrees(self) -> None:
        self.wts = worktrees()
        self.wts_at = time.time()
        if self.page == WT_PAGE:
            self.render()

    def armed_now(self) -> tuple[str | None, str | None]:
        if self.wt_armed and time.time() < self.wt_armed[2]:
            return self.wt_armed[0], self.wt_armed[1]
        return None, None

    def poll_pc(self) -> None:
        # CPU 표본을 모으는 1초 동안에도 버튼 입력과 화면 갱신은 계속한다.
        if self.pc_poll is not None and not self.pc_poll.done():
            return

        def refresh() -> None:
            self.machines = machine_stats()
            if self.page == 4:
                self.render()

        self.pc_poll = self.pool.submit(refresh)

    # ---- 기기 상세(하위 페이지) ----
    def refresh_mole(self) -> None:
        got = []
        for name, host in MOLE_HOSTS.items():
            st = mole_status(host)
            if st:
                self.mole[name] = st
                got.append(f"{name}={st.health}")
                refresh_dryrun(host)  # 정리 가능 용량: 6시간마다 백그라운드 측정 (상세 페이지를 안 열어도)
        self.mole_at = time.time()
        print(f"{datetime.now():%H:%M:%S} mole: {' '.join(got) or 'no response'}", flush=True)
        if self.page in (4, DEV_PAGE):
            self.render()

    def refresh_device(self) -> None:
        name = MACHINES[self.device_idx][0]
        host = MOLE_HOSTS.get(name)
        if host:
            st = mole_status(host)
            if st:
                self.mole[name] = st
            info = trash_info(host)
            if info:
                self.trash[name] = info
            refresh_dryrun(host)  # 6시간 넘었으면 백그라운드 측정
        if self.page == DEV_PAGE:
            self.render()

    def open_device(self, idx: int) -> None:
        self.device_idx, self.page, self.dev_armed = idx, DEV_PAGE, None
        self.render()
        self.pool.submit(self.refresh_device)

    def on_device_press(self, idx: int, held: float) -> None:
        name = MACHINES[self.device_idx][0]
        host = MOLE_HOSTS.get(name)
        if idx not in (7, 8, 9) or not host:
            return
        action = {7: "clean", 8: "purge", 9: "trash"}[idx]
        if held < LONG_PRESS:  # 짧게: 설명만
            dry, tr = dryrun_info(host), self.trash.get(name)
            if action == "clean":
                size = f"{dry['clean_gb']:.1f}GB" if dry.get("clean_gb") is not None else "측정 전"
                self.toast("캐시·로그 정리", [f"{name} · {size}", "앱 캐시·로그·임시 파일 (mo clean)", "길게 2번 눌러 실행"], "#ff9e64")
            elif action == "purge":
                size = f"{dry['purge_gb']:.1f}GB · {dry.get('purge_items', 0)}개" if dry.get("purge_gb") is not None else "측정 전"
                self.toast("빌드 산출물 정리", [f"{name} · {size}", "node_modules·.venv·dist 등", "길게 2번 눌러 실행"], "#ff9e64")
            else:
                size = (f"{tr[1]:.1f}GB · {tr[0]}개" if tr[0] >= 0 else f"{tr[1]:.1f}GB") if tr else "-"
                self.toast("휴지통 비우기", [f"{name} · {size}", "영구 삭제됩니다", "길게 2번 눌러 실행"], "#ff9e64")
            return
        armed = self.dev_armed if self.dev_armed and time.time() < self.dev_armed[2] else None
        if not armed or armed[:2] != (name, action):  # 길게 첫 번째: 확인 대기
            self.dev_armed = (name, action, time.time() + ARM_SEC)
            what = {"clean": "캐시·로그 정리 (mo clean)", "purge": "빌드 산출물 정리 (mo purge)",
                    "trash": "휴지통 영구 비우기"}[action]
            self.toast("확인 필요", [name, what, f"{ARM_SEC}초 안에 길게 한 번 더"], "#f7768e", ARM_SEC)
            return
        self.dev_armed = None  # 길게 두 번째: 실행
        doing = {"clean": "캐시 정리 중 (몇 분 걸릴 수 있어요)", "purge": "산출물 정리 중 (몇 분 걸릴 수 있어요)",
                 "trash": "휴지통 비우는 중"}[action]
        self.toast("실행 중…", [name, doing], "#e0af68", 900)

        def run() -> None:
            ok, msg = {"clean": run_clean, "purge": run_purge, "trash": empty_trash}[action](host)
            self.toast("완료" if ok else "실패", [name, msg], "#9ece6a" if ok else "#f7768e", 15)
            self.refresh_device()

        self.pool.submit(run)

    def update_if_held(self, idx: int, pressed: float) -> None:
        if self.pressed_at.get(idx) != pressed:  # 이미 뗐으면 취소
            return
        self.toast("업데이트 중…", ["새 버전을 받는 중", "잠시 뒤 다시 켜져요"], "#e0af68", 120)
        ok, msg = updater.update()
        if ok:
            self.toast("업데이트 완료", [msg, "다시 켜는 중…"], "#9ece6a", 30)
            updater.restart_soon()
        else:
            self.toast("업데이트 못 함", [msg, "터미널에서 git pull 해 주세요"], "#f7768e", 15)

    def toast(self, title: str, lines: list[str], color: str = "#bb9af7", sec: float = 8) -> None:
        self.wt_msg = (title, lines, color, time.time() + sec)
        self.render()

    def on_worktree_press(self, idx: int, held: float) -> None:
        items = self.wts or []
        if idx >= len(items):
            return
        w = items[idx]
        if held >= LONG_PRESS:  # 길게: Herdr 에서 열기 (짧게 = 정리, 한 번 더 누르면 실행)
            self.wt_armed = None
            tower = next((x for x in self.raw_studio.workspaces if x.name == TOWER_SPACE), None)
            self.pool.submit(open_in_herdr, w, tower.space_id if tower else None)
            return
        action = "remove" if w.can_remove else "ask"
        path, armed_action = self.armed_now()
        if path != w.path:  # 첫 번째: 확인 대기
            self.wt_armed = (w.path, action, time.time() + ARM_SEC)
            what = "워크트리 삭제 (브랜치는 유지)" if action == "remove" else "리드 에이전트에게 정리 요청 전송"
            self.toast("확인 필요", [f"{w.repo}/{w.name}", what, f"{ARM_SEC}초 안에 한 번 더 누르면 실행"], "#f7768e", ARM_SEC)
            return
        self.wt_armed = None  # 두 번째: 실행
        self.toast("실행 중…", [f"{w.repo}/{w.name}"], "#e0af68", 30)

        def run() -> None:
            ok, out = remove_worktree(w) if armed_action == "remove" else ask_tower(w)
            done = "삭제 완료" if armed_action == "remove" else "정리 요청함"
            self.toast(done if ok else "실패", [f"{w.repo}/{w.name}", out[:40]] if (not ok or armed_action != "remove")
                       else [f"{w.repo}/{w.name}"],
                       "#9ece6a" if ok else "#f7768e")
            self.refresh_worktrees()

        self.pool.submit(run)

    # ---- 어항 (7페이지 · 화면보호기) ----
    # 멍때리기 장면: 이름 → (장면, 배경음, 짧게 누르면)
    SCENES = {"aqua": ("aquarium", "amb_water", "먹이"), "fire": ("fireplace", "amb_fire", "장작"),
              "rain": ("rain", "amb_rain", "번개"), "beach": ("beach", "amb_waves", "큰 파도")}

    def scene(self):
        return getattr(self, self.SCENES.get(self.scene_kind, self.SCENES["aqua"])[0])

    def enter_aquarium(self, saver: bool, kind: str | None = None) -> None:
        if kind:
            self.scene_kind = kind
        elif saver and self.saver_cfg == "alternate":  # 화면보호기: 장면을 차례로 바꿔 가며
            order = list(self.SCENES)
            self.scene_kind = order[(order.index(self.scene_kind) + 1) % len(order)] if self.scene_kind in order else "aqua"
        elif saver and self.saver_cfg in self.SCENES:
            self.scene_kind = self.saver_cfg
        ambient.start(self.SCENES.get(self.scene_kind, self.SCENES["aqua"])[1])
        self.saver_from = self.page if saver else None
        self.page = AQUA_PAGE
        self.aqua_entered = time.time()
        if not (self.aqua_thread and self.aqua_thread.is_alive()):
            self.aqua_thread = threading.Thread(target=self.aqua_loop, daemon=True)
            self.aqua_thread.start()

    def leave_aquarium(self, to: int | None = None) -> None:
        """나가기: 화면보호기로 들어왔으면 원래 페이지로, 직접 들어왔으면 멍때리기 고르기 화면으로."""
        if to is not None:
            self.page = to
        elif self.saver_from is not None:
            self.page = self.saver_from
        else:
            self.page = SCENE_PICKER_PAGE
        self.saver_from = None
        self.render()

    def aqua_loop(self) -> None:
        """어항 페이지에 있는 동안 초당 AQUA_FPS 번 화면을 다시 보낸다."""
        while self.page == AQUA_PAGE and not self.stop.is_set():
            t0 = time.time()
            self.scene().step(1 / AQUA_FPS)
            self.render()
            time.sleep(max(0.0, 1 / AQUA_FPS - (time.time() - t0)))
        ambient.stop()  # 페이지를 떠나면 배경음도 끝

    # ---- 작업 현황(3페이지) ----
    def raw_tower(self) -> Workspace | None:
        return next((w for w in self.raw_studio.workspaces if w.name == TOWER_SPACE), None)

    def studio_row(self) -> list[Workspace]:
        """가운데 줄 5칸: 결정 > 완료 > 작업 중 > 창 순서. 최근 누른 뒤 30초 동안은 위치 고정."""
        others = [w for w in self.studio.workspaces if w.name != TOWER_SPACE]
        size = 5 if any(w.name == TOWER_SPACE for w in self.studio.workspaces) else 10
        if time.time() < self.row_lock_until and self.row_names:
            by_name = {w.name: w for w in others}
            row = [by_name[n] for n in self.row_names if n in by_name]
            return row + [w for w in others if w.name not in self.row_names][: size - len(row)]
        order = {w.name: i for i, w in enumerate(others)}
        row = sorted(others, key=lambda w: (-w.attention, -w.done, -w.working, order[w.name]))[:size]
        self.row_names = [w.name for w in row]
        return row

    def on_studio_press(self, idx: int) -> None:
        tower = next((w for w in self.studio.workspaces if w.name == TOWER_SPACE), None)
        if not tower:  # 리드 스페이스 없음(훅 방식): 10칸 모두 프로젝트
            row = self.studio_row()
            if idx < len(row):
                self.focus_ws(row[idx])
            return
        if idx < 4:  # 리드 탭 pane: 그 에이전트로 이동 + 알림 확인
            if not tower:
                return
            panes, _ = tower_split(tower)
            if idx < len(panes):
                m = panes[idx]
                with self._studio_lock:
                    self.acked |= alert_keys_for_terms(self.raw_studio, [m.term])
                    self.set_studio(self.raw_studio)
                self.render()
                # 처음 누름: 이동 + 확대 / 같은 pane 다시 누름: 원래 배치로
                if self.zoomed_pane and self.zoomed_pane == m.pane:
                    self.pool.submit(unzoom_pane, m.pane)
                    self.zoomed_pane = None
                else:
                    self.pool.submit(zoom_pane, m.term, m.pane, self.zoomed_pane)
                    self.zoomed_pane = m.pane
        elif idx == 4:  # 기타 총괄 탭들
            raw = self.raw_tower()
            if raw:
                self.focus_ws(tower_split(raw)[1])
        else:
            row = self.studio_row()
            if idx - 5 < len(row):
                self.focus_ws(row[idx - 5])

    def focus_ws(self, ws) -> None:
        """처음 누르면 우선 대상으로, 같은 칸을 30초 안에 다시 누르면 다음 탭으로."""
        name, count, at = self.last_focus
        step = count + 1 if name == ws.name and time.time() - at < REPEAT_WINDOW else 0
        self.last_focus = (ws.name, step, time.time())
        self.row_lock_until = time.time() + REPEAT_WINDOW  # 반복 누름 동안 칸 위치 고정
        if self.raw_studio.source == "hooks" and ws.done_terms and not ws.attention_terms:
            # 한 프로젝트의 완료가 여러 개면 이번에 연 채팅만 확인 처리한다.
            term = ws.done_terms[0]
            url = codex_chat_url(term)
            if url:
                if open_target(url):
                    with self._studio_lock:
                        self.acked.update(alert_keys_for_terms(self.studio, [term]))
                        self.set_studio(self.raw_studio)
                    self.render()
                return
        # 원본 상태 기준으로 이 스페이스 알림을 확인 처리 → 깜빡임 즉시 끄기
        with self._studio_lock:
            raw = next((w for w in self.raw_studio.workspaces if w.name == ws.name), ws)
            self.acked |= alert_keys(raw)
            self.set_studio(self.raw_studio)
        self.render()
        self.pool.submit(focus, raw, step)

    def set_studio(self, raw: StudioState) -> None:
        """원본 상태 저장 + 이미 사라진 알림의 확인 기록 정리 + 확인한 알림 제외한 화면용 상태."""
        with self._studio_lock:
            self.raw_studio = raw
            current = set().union(*(alert_keys(w) for w in raw.workspaces)) if raw.workspaces else set()
            self.acked &= current
            self.studio = apply_ack(raw, self.acked)

    def ack_seen(self) -> None:
        """(백그라운드) 깜빡이는 세션의 탭을 맨 앞에서 보고 있으면 덱에서 누른 것처럼 확인 처리한다."""
        try:
            with self._studio_lock:
                raw = self.raw_studio
            terms = hook_agents.seen_terms()
            with self._studio_lock:
                if self.raw_studio is not raw:
                    return
                new = alert_keys_for_terms(raw, terms) - self.acked
                if not new:
                    return
                self.acked |= new
                self.set_studio(raw)
            self.render()
        finally:
            with self._studio_lock:
                self.seen_busy = False

    # ---- 화면 ----
    def clock_status(self) -> list[tuple[str, str]]:
        """시계 하단 칩: 스튜디오 작업/확인 수 + 지금 여유 있는 LLM."""
        chips: list[tuple[str, str]] = []
        if self.studio.online:
            chips.append((f"작업 {self.studio.working}", "#7aa2f7"))
            chips.append((f"결정 {self.studio.attention}", "#e0af68" if self.studio.attention else "#565f89"))
            chips.append((f"완료 {self.studio.done}", "#9ece6a" if self.studio.done else "#565f89"))
        else:
            chips.append(("스튜디오 OFF", "#f7768e"))
        up = updater.status()["behind"]
        if up:
            chips.insert(0, (f"새 버전 {up}", "#9ece6a"))
        today = sum(1 for p in self.parcels if p.stage < parcels.STAGE["도착"] and p.days_left() == 0)
        if today:
            chips.append((f"택배 오늘 {today}", "#ff9e64"))
        ranked = sorted((m for m in self.llms if m.binding()), key=lambda m: m.binding().remaining, reverse=True)
        if ranked:
            chips.append((f"추천 {ranked[0].name}", "#9ece6a"))
        return chips

    def render(self) -> None:
        if not self.deck.connected.is_set():
            return
        if self.intro_on:
            return
        if self.page in (HOME_PAGE, SCENE_PICKER_PAGE):
            with self.render_lock:
                self.render_home()
            return
        with self.render_lock:
            now = datetime.now(timezone.utc)
            if self.page == AQUA_PAGE:
                hint = f"짧게 눌러 {self.SCENES.get(self.scene_kind, self.SCENES['aqua'])[2]} · 길게 눌러 나가기" \
                    if time.time() - self.aqua_entered < 4 else None
                tiles, wide = self.scene().tiles(hint)
                try:
                    self.deck.set_buttons({i: Button(image=p) for i, p in tiles.items()}, small_png=wide)
                except Exception as e:
                    print(f"{datetime.now():%H:%M:%S} aqua render error: {e}", flush=True)
                return
            if self.page == PARCEL_PAGE:
                body, small = self.render_parcels()
                try:
                    self.deck.set_buttons({**body, **nav(self.page, PAGES, self.brightness, ("택배", "길게: 조회"))},
                                          small_png=small)
                except Exception as e:
                    print(f"{datetime.now():%H:%M:%S} parcel render error: {e}", flush=True)
                return
            if self.page == 1:
                body = page_summary(self.llms, self.studio, now, self.blink_on)
            elif self.page == 2 and CODEX_STATS:
                body = page_codex(self.llms, self.codex_log, now)
            elif self.page == 2:
                body = page_grid(self.llms, now, [(n, c, d) for k, n, c in WEB_CREDITS if (d := web_credits.load(k))])
            elif self.page == 3:
                body = page_studio(self.studio, self.blink_on, self.studio_row(), self.tower_meta)
            elif self.page == 4 and WINDOWS_PC:
                body, self.pc_targets = page_windows_pc(self.machines[0] if self.machines else None)
            elif self.page == 4:
                dry = {n: dryrun_info(h) for n, h in MOLE_HOSTS.items()}
                body = page_machines(self.machines, now, self.mole, dry)
            elif self.page == DEV_PAGE:
                name, host = MACHINES[self.device_idx][0], MOLE_HOSTS.get(MACHINES[self.device_idx][0])
                m = next((x for x in self.machines if x.name == name), None)
                armed = self.dev_armed[1] if self.dev_armed and self.dev_armed[0] == name and time.time() < self.dev_armed[2] else None
                body = page_device(m, self.mole.get(name), dryrun_info(host) if host else {}, self.trash.get(name), armed) \
                    if m else {}
            else:
                body = page_worktrees(self.wts, *self.armed_now())
            try:
                if self.page == 3:
                    small = render_worktree_summary(self.wts)
                elif self.page == DEV_PAGE:
                    if self.wt_msg and time.time() < self.wt_msg[3]:
                        small = render_message(*self.wt_msg[:3])
                    else:
                        name = MACHINES[self.device_idx][0]
                        lines = ["아래 오른쪽 두 칸: 길게 2번 = 실행", "짧게 = 설명"] if name in MOLE_HOSTS else ["Mole 이 설치되지 않은 기기"]
                        small = render_message(name, lines)
                elif self.page == WT_PAGE:
                    if self.wt_msg and time.time() < self.wt_msg[3]:
                        small = render_message(*self.wt_msg[:3])
                    else:
                        small = render_message("워크트리", ["누르기 2번: 정리 가능 → 삭제",
                                                         "누르기 2번: 그 외 → 총괄에 정리 요청",
                                                         "길게: Herdr 에서 열기"])
                elif self.wt_msg and time.time() < self.wt_msg[3]:  # 알림(업데이트 등)이 있으면 잠깐 대신 표시
                    small = render_message(*self.wt_msg[:3])
                else:
                    small = render_clock(status=self.clock_status())
                if self.page == WT_PAGE:
                    navs = nav_worktrees(self.brightness)
                elif self.page == DEV_PAGE:
                    navs = nav_device(self.brightness)
                else:
                    navs = nav(self.page, PAGES, self.brightness)
                self.deck.set_buttons({**body, **navs}, small_png=small)
                self.rendered_minute = datetime.now().strftime("%H:%M")
            except Exception as e:
                print(f"{datetime.now():%H:%M:%S} render error: {e}", flush=True)

    def poll_studio(self, start: bool) -> bool:
        """Consume a finished poll on the UI thread. At most one collector runs at a time."""
        changed = False
        future = self._studio_poll
        if future is not None and future.done():
            self._studio_poll = None
            if not future.cancelled() and future.exception() is None:
                state = future.result()
                changed = signature(state) != signature(self.raw_studio)
                self.set_studio(state)
        if start and self._studio_poll is None:
            self._studio_poll = self.pool.submit(studio_state)
        return changed

    def fetch(self) -> None:
        try:
            if not WINDOWS_PC and (time.time() - self.machines_at >= MACHINE_POLL_SEC or self.page == 4):
                self.machines = machine_stats(self.pool)
                self.machines_at = time.time()
            if time.time() - self.wts_at >= WT_POLL_SEC:
                self.pool.submit(self.refresh_worktrees)
            self.poll_weather()
            if PARCELS_ON and parcels_import.PROFILE.exists() and time.time() - self.parcels_import_at > 3 * 3600:
                self.parcels_import_at = time.time()  # 3시간마다 알리 주문 다시 가져오기 (전용 프로필로 화면 없이)
                self.pool.submit(self.import_parcels)
            if not CODEX_STATS and WEB_CREDITS and time.time() - self.credits_at > web_credits.POLL_SEC:
                self.credits_at = time.time()  # 30분마다 Flow·Higgsfield 크레딧 (전용 프로필로 화면 없이)
                self.pool.submit(self.refresh_credits)
            if PARCELS_ON and (time.time() - self.parcels_at > parcels.POLL_SEC or
                               (self.page == PARCEL_PAGE and time.time() - self.parcels_at > 300)):
                self.parcels_at = time.time()
                self.pool.submit(self.refresh_parcels)
            if self.page == DEV_PAGE:
                self.machines = machine_stats(self.pool)
                self.pool.submit(self.refresh_device)
            elif not WINDOWS_PC and MOLE_HOSTS and time.time() - self.mole_at >= MACHINE_POLL_SEC:
                self.pool.submit(self.refresh_mole)
            self.poll_studio(start=True)
            f_meta = self.pool.submit(tower_meta)  # 60초 캐시
            codex_log = codex_usage() if CODEX_STATS else None
            self.llms = collect_llms(self.pool, codex_log)
            self.codex_log = codex_log
            self.poll_studio(start=False)
            self.tower_meta = f_meta.result()
        except Exception as e:  # 수집 실패해도 데몬은 계속
            print(f"{datetime.now():%H:%M:%S} fetch error: {e}", flush=True)

    def run(self) -> None:
        self.deck.start()
        self.deck.set_brightness(self.brightness)
        self.deck.set_small_window(mode=SMALL_BACKGROUND)  # 넓은 칸 = 커스텀 시계 이미지
        print(t("D200 대시보드 시작 (Ctrl+C 로 종료)", "D200 dashboard started (Ctrl+C to quit)"), flush=True)
        updater.start_background()
        self.poll_weather()
        self.play_intro()
        while not self.stop.is_set() and not self.deck.disconnected.is_set():
            self.fetch()
            self.render()
            # 1초 단위: 끊김 감지, 결정 필요 칸 깜빡임, 스튜디오 5초 폴링, 분 바뀌면 시계 갱신
            for sec in range(REFRESH_SEC):
                if self.fetch_now.wait(1) or self.stop.is_set() or self.deck.disconnected.is_set():
                    break
                dirty = self.poll_studio(start=sec % STUDIO_POLL_SEC == STUDIO_POLL_SEC - 1)
                if WINDOWS_PC and self.page == 4 and sec % PC_POLL_SEC == 0:
                    self.poll_pc()
                # 깜빡이는 칸이 있을 때만: 그 세션 탭을 보고 있으면 확인 처리 (백그라운드, 화면 갱신을 막지 않게)
                if SEEN_ACK and sec % SEEN_POLL_SEC == 0:
                    with self._studio_lock:
                        if not self.seen_busy and (self.studio.attention or self.studio.done):
                            self.seen_busy = True
                            self.pool.submit(self.ack_seen)
                if (self.studio.attention or self.studio.done) and self.page in (1, 3):
                    self.blink_on, dirty = not self.blink_on, True
                elif self.blink_on:
                    self.blink_on, dirty = False, True
                # 화면보호기: 오래 입력이 없으면 어항, 알림이 생기면 빠져나오기
                alert = self.studio.attention or self.studio.done
                if self.page == AQUA_PAGE:
                    if alert and self.saver_from is not None:
                        self.leave_aquarium(3)
                    continue
                if self.saver_sec and not alert and time.time() - self.last_input > self.saver_sec:
                    self.enter_aquarium(saver=True)
                    continue
                # 워크트리: 확인 대기·결과 메시지가 만료되면 원래 화면으로
                if self.wt_armed and time.time() >= self.wt_armed[2]:
                    self.wt_armed, dirty = None, dirty or self.page == WT_PAGE
                if self.dev_armed and time.time() >= self.dev_armed[2]:
                    self.dev_armed, dirty = None, dirty or self.page == DEV_PAGE
                if self.wt_msg and time.time() >= self.wt_msg[3]:
                    self.wt_msg, dirty = None, dirty or self.page in (WT_PAGE, DEV_PAGE, 2, 4)
                if dirty or datetime.now().strftime("%H:%M") != self.rendered_minute:
                    self.render()
            self.fetch_now.clear()
        self.deck.close()
        if self.deck.disconnected.is_set():  # reconnect=False 로 바꿨을 때만
            print(f"{datetime.now():%H:%M:%S} device disconnected, exiting", flush=True)
            raise SystemExit(1)  # launchd KeepAlive 가 재시작


def main() -> None:
    import platform_compat

    platform_compat.ensure_normal_priority()  # Windows 작업 스케줄러가 낮춰 띄워도 keepalive 가 밀리지 않게
    try:
        dash = Dashboard()
    except RuntimeError as e:  # 장치 미연결: launchd 가 잠시 후 다시 시도
        print(f"{datetime.now():%H:%M:%S} {e}", flush=True)
        raise SystemExit(1)

    def _quit(*_):
        dash.stop.set()
        dash.fetch_now.set()

    signal.signal(signal.SIGINT, _quit)
    signal.signal(signal.SIGTERM, _quit)
    dash.run()


if __name__ == "__main__":
    main()
