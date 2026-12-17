import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import dashboard
import pages
import usage


class CodexStatsTest(unittest.TestCase):
    @patch.object(dashboard, "CODEX_STATS", True)
    def test_tapping_tokens_shows_full_count(self):
        deck = dashboard.Dashboard.__new__(dashboard.Dashboard)
        deck.page = 2
        deck.pressed_at = {}
        deck.intro_buttons = set()
        deck.intro_on = False
        deck.codex_log = usage.CodexUsage(today_tokens=1234567)
        with patch.object(deck, "render"):
            for action in ("press", "release"):
                deck.on_event(dashboard.InputEvent(5, "button", action, 0))
        self.assertIn("1,234,567", deck.wt_msg[1][0])

    def test_rate_only_update_and_local_day_boundary(self):
        now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        events = []
        for hours, total, used in [(169, 100, 1), (13, 200, 2), (1, 300, 3), (0, 300, 4)]:
            events.append(json.dumps({
                "timestamp": (now - timedelta(hours=hours)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": total},
                        "last_token_usage": {"total_tokens": 100, "input_tokens": 90,
                                             "cached_input_tokens": 80, "output_tokens": 10},
                    },
                    "rate_limits": {"primary": {"used_percent": used, "window_minutes": 10080}},
                },
            }))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.jsonl"
            path.write_text("\n".join(events), encoding="utf-8")
            with patch.object(usage, "CODEX_GLOB", str(path)):
                log = usage.codex_usage(now)
        self.assertEqual((log.today_tokens, log.week_tokens), (100, 200))
        self.assertEqual((log.today_input, log.today_cached, log.today_output), (90, 80, 10))
        self.assertEqual(log.primary.used_percent, 4)

    def test_projected_exhaustion_and_stale_window(self):
        now = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
        limit = pages.Limit(0.5, now + timedelta(days=5), timedelta(days=7))
        model = pages.LLM("CODEX", "#10a37f", week=limit)
        log = usage.CodexUsage(today_tokens=1000)
        tiles = pages.page_codex([model], log, now)
        self.assertEqual(tiles[0].title, "50%")
        self.assertEqual(tiles[3].title, (now + timedelta(days=2)).astimezone().strftime("%H:%M"))
        self.assertIn((now + timedelta(days=2)).astimezone().strftime("%m/%d"), tiles[3].sub)
        expired = pages.page_codex([model], log, limit.reset)
        self.assertEqual(expired[0].title, "—")
        self.assertEqual(expired[3].title, "—")
        self.assertEqual(expired[5].title, "1.0K")
