import unittest
from unittest import mock

import dashboard
from d200 import InputEvent


class SceneNavigationTest(unittest.TestCase):
    def setUp(self):
        self.dash = dashboard.Dashboard.__new__(dashboard.Dashboard)
        self.dash.pressed_at = {}
        self.dash.intro_buttons = set()
        self.dash.intro_on = False
        self.dash.poll_pc = mock.Mock()
        self.dash.poll_weather = mock.Mock()
        self.dash.fetch_now = mock.Mock()
        self.dash.render = mock.Mock()
        self.dash.enter_aquarium = mock.Mock()

    def tap(self, index):
        for action in ("press", "release"):
            self.dash.on_event(InputEvent(index, "button", action, 0))

    def test_manual_routes_show_picker_before_playing(self):
        self.assertEqual(dashboard.SCENE_PICKER_PAGE, 10)
        for page, key in ((dashboard.HOME_PAGE, 9), (1, 10), (dashboard.PAGE_ORDER[-2], 12)):
            with self.subTest(page=page, key=key):
                self.dash.page = page
                self.tap(key)
                self.assertEqual(self.dash.page, dashboard.SCENE_PICKER_PAGE)
                self.dash.enter_aquarium.assert_not_called()

    def test_empty_slots_and_weather_button(self):
        self.dash.page = dashboard.HOME_PAGE
        for key in (4, 5, 6, 8):
            self.tap(key)
            self.assertEqual(self.dash.page, dashboard.HOME_PAGE)
        with mock.patch.object(dashboard.updater, "status", return_value={"behind": 1}), \
                mock.patch.object(dashboard.threading, "Timer") as timer:
            self.tap(13)
            timer.assert_not_called()
        self.dash.poll_weather.assert_called_once_with(force=True)

    def test_picker_plays_only_the_selected_scene(self):
        for index, kind in ((0, "aqua"), (6, "fire"), (3, "rain"), (9, "beach")):
            with self.subTest(kind=kind):
                self.dash.page = dashboard.SCENE_PICKER_PAGE
                self.tap(index)
                self.dash.enter_aquarium.assert_called_once_with(saver=False, kind=kind)
                self.dash.enter_aquarium.reset_mock()

    def test_home_button_and_picker_arrows_leave_without_playing(self):
        for key, page in ((11, dashboard.HOME_PAGE), (10, dashboard.PAGE_ORDER[-2]), (12, 1)):
            self.dash.page = dashboard.SCENE_PICKER_PAGE
            self.tap(key)
            self.assertEqual(self.dash.page, page)
        self.dash.enter_aquarium.assert_not_called()

    def test_leaving_a_scene_returns_to_picker_or_pre_screensaver_page(self):
        for origin, expected in ((None, dashboard.SCENE_PICKER_PAGE), (dashboard.HOME_PAGE, dashboard.HOME_PAGE),
                                 (3, 3)):
            self.dash.page = dashboard.AQUA_PAGE
            self.dash.saver_from = origin
            self.dash.leave_aquarium()
            self.assertEqual(self.dash.page, expected)
