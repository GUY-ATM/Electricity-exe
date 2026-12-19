# -*- coding: utf-8 -*-
"""核心业务测试：配置校正、音量解析与绝对调节、按键消息解析、媒体键通道。"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import adb, config, input_hooks


class ConfigTest(unittest.TestCase):
    def test_invalid_binding_falls_back_to_default(self):
        config.cfg = {"prev_button": "left", "next_button": "bad"}
        config.load_config()
        self.assertEqual(config.cfg["prev_button"], "x1")
        self.assertEqual(config.cfg["next_button"], "x2")

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            old_path = config.CONFIG_PATH
            config.CONFIG_PATH = os.path.join(d, "config.json")
            try:
                config.cfg = dict(config.DEFAULT_CONFIG)
                config.cfg["device"] = "192.168.1.5:5555"
                config.cfg["next_button"] = "middle"
                config.save_config()
                config.cfg = dict(config.DEFAULT_CONFIG)
                config.load_config()
                self.assertEqual(config.cfg["device"], "192.168.1.5:5555")
                self.assertEqual(config.cfg["next_button"], "middle")
            finally:
                config.CONFIG_PATH = old_path


class ConfigIdentityTest(unittest.TestCase):
    """load_config 必须原地更新 cfg，否则各模块持有旧字典导致设置读不到也存不下。"""

    def test_load_updates_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            old_path = config.CONFIG_PATH
            config.CONFIG_PATH = os.path.join(d, "config.json")
            try:
                with open(config.CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump({"theme": "light", "prev_button": "vk:112"}, f)

                ref = config.cfg
                ref["theme"] = "dark"
                config.load_config()

                self.assertIs(config.cfg, ref)
                self.assertEqual(config.cfg["theme"], "light")
                self.assertEqual(config.cfg["prev_button"], "vk:112")

                from app import input_hooks as hooks
                from app.ui import main_window
                self.assertIs(main_window.cfg, config.cfg)
                self.assertIs(hooks.cfg, config.cfg)

                # 界面侧修改后保存，文件内容必须同步变化
                main_window.cfg["theme"] = "light"
                config.save_config()
                with open(config.CONFIG_PATH, encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["theme"], "light")
            finally:
                config.CONFIG_PATH = old_path
                config.cfg = dict(config.DEFAULT_CONFIG)


class VolumeTest(unittest.TestCase):
    def setUp(self):
        self.state = {"v": 70, "max": 150}

    def fake_run_adb(self, args, timeout=8):
        if "--get" in args:
            return True, f"[V] volume is {self.state['v']} in range [0..{self.state['max']}]"
        if "set-volume" in args:
            v = max(0, min(self.state["max"], int(args[-1])))
            self.state["v"] = v
            return True, "ok"
        for part in args[-1].split(";"):
            op = part.split()[-1]
            if op == "RAISE":
                self.state["v"] = min(self.state["max"], self.state["v"] + 10)
            elif op == "LOWER":
                self.state["v"] = max(0, self.state["v"] - 10)
        return True, "ok"

    def test_parse(self):
        import re
        m = re.search(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]",
                      "volume is 70 in range [0..150]")
        self.assertEqual((int(m.group(1)), int(m.group(3))), (70, 150))

    def test_absolute_convergence(self):
        adb.run_adb = self.fake_run_adb
        for target, expect in ((100, 100), (30, 30), (0, 0), (150, 150), (70, 70)):
            ok, msg = adb.set_volume_absolute(target)
            self.assertTrue(ok, msg)
            self.assertEqual(self.state["v"], expect)

    def test_clamp_out_of_range(self):
        adb.run_adb = self.fake_run_adb
        adb.set_volume_absolute(999)
        self.assertEqual(self.state["v"], 150)
        adb.set_volume_absolute(-20)
        self.assertEqual(self.state["v"], 0)

    def test_exact_index_set(self):
        """set-volume 通道可精确到单个档位，不再跳 10。"""
        adb.run_adb = self.fake_run_adb
        self.state["v"] = 75
        ok, msg = adb.set_volume_absolute(76)
        self.assertTrue(ok, msg)
        self.assertEqual(self.state["v"], 76)

    def test_percent_roundtrip(self):
        self.assertEqual(adb.volume_percent(75, 150), 50)
        self.assertEqual(adb.volume_percent(73, 150), 49)
        self.assertEqual(adb.volume_index(50, 150), 75)
        self.assertEqual(adb.volume_index(33, 150), 50)
        self.assertEqual(adb.volume_percent(0, 0), 0)
        self.assertEqual(adb.volume_index(50, 0), 0)


class ChannelTest(unittest.TestCase):
    def test_channels(self):
        calls = []

        def fake(args, timeout=8):
            calls.append(" ".join(args))
            return True, ""

        orig = adb.run_adb
        adb.run_adb = fake
        try:
            adb.send_keyevent("87")
            adb.send_keyevent("24") if "24" in adb.MEDIA_ACTIONS else None
            adb.send_keyevent("164")
        finally:
            adb.run_adb = orig
        self.assertIn("dispatch next", calls[0])
        self.assertIn("adj-volume 3 MUTE", calls[1])


class KeyboardBindingTest(unittest.TestCase):
    def test_make_and_parse(self):
        self.assertEqual(config.make_key_binding(112), "vk:112")
        self.assertEqual(config.make_key_binding(65, config.MOD_CTRL | config.MOD_SHIFT),
                         "vk:65+ctrl+shift")
        self.assertEqual(config.parse_key_binding("vk:65+ctrl+shift"),
                         (65, config.MOD_CTRL | config.MOD_SHIFT))
        self.assertEqual(config.parse_key_binding("vk:65+SHIFT"), (65, config.MOD_SHIFT))

    def test_parse_invalid(self):
        for bad in ("x1", "vk:", "vk:abc", "vk:0", "vk:300", "vk:65+win", ""):
            self.assertIsNone(config.parse_key_binding(bad), bad)

    def test_display(self):
        self.assertEqual(config.binding_display("x1"), "后退键(侧键)")
        self.assertEqual(config.binding_display("vk:112"), "F1")
        self.assertEqual(config.binding_display("vk:65+ctrl"), "Ctrl+A")
        self.assertEqual(config.binding_display("vk:112+ctrl+alt"), "Ctrl+Alt+F1")

    def test_validity(self):
        self.assertTrue(config.is_valid_binding("middle"))
        self.assertTrue(config.is_valid_binding("vk:112"))
        self.assertFalse(config.is_valid_binding("left"))
        self.assertFalse(config.is_valid_binding("vk:bad"))

    def test_load_keeps_keyboard_binding(self):
        with tempfile.TemporaryDirectory() as d:
            old_path = config.CONFIG_PATH
            config.CONFIG_PATH = os.path.join(d, "config.json")
            try:
                with open(config.CONFIG_PATH, "w", encoding="utf-8") as f:
                    f.write('{"prev_button": "vk:113+alt", "next_button": "x2"}')
                config.load_config()
                self.assertEqual(config.cfg["prev_button"], "vk:113+alt")
                self.assertEqual(config.cfg["next_button"], "x2")
            finally:
                config.CONFIG_PATH = old_path
                config.cfg = dict(config.DEFAULT_CONFIG)

    def test_match_key_binding(self):
        old = dict(input_hooks.cfg)
        try:
            input_hooks.cfg["prev_button"] = "vk:113"
            input_hooks.cfg["next_button"] = "vk:112+ctrl"
            self.assertEqual(input_hooks._match_key_binding(113, 0), ("88", "上一曲"))
            self.assertEqual(input_hooks._match_key_binding(112, config.MOD_CTRL),
                             ("87", "下一曲"))
            self.assertIsNone(input_hooks._match_key_binding(112, 0))
            self.assertIsNone(input_hooks._match_key_binding(114, 0))
        finally:
            input_hooks.cfg.clear()
            input_hooks.cfg.update(old)


class MouseMessageTest(unittest.TestCase):
    def _xbutton(self, xbutton):
        import ctypes
        s = input_hooks.MSLLHOOKSTRUCT()
        s.mouseData = xbutton << 16
        return ctypes.cast(ctypes.pointer(s), ctypes.c_void_p).value

    def test_xbutton_messages(self):
        for msg in (input_hooks.WM_XBUTTONDOWN, input_hooks.WM_NCXBUTTONDOWN):
            self.assertEqual(input_hooks._resolve_button(msg, self._xbutton(1)), "x1")
            self.assertEqual(input_hooks._resolve_button(msg, self._xbutton(2)), "x2")

    def test_plain_buttons(self):
        self.assertEqual(
            input_hooks._resolve_button(input_hooks.WM_MBUTTONDOWN, 0), "middle")
        self.assertEqual(
            input_hooks._resolve_button(input_hooks.WM_RBUTTONDOWN, 0), "right")
        self.assertIsNone(input_hooks._resolve_button(0x0200, 0))  # WM_MOUSEMOVE


class TrayWheelTest(unittest.TestCase):
    """托盘图标滚轮调音量：增量累计与命中测试。"""

    def test_wheel_steps_single_notch(self):
        self.assertEqual(input_hooks.wheel_steps(0, 120), (1, 0))
        self.assertEqual(input_hooks.wheel_steps(0, -120), (-1, 0))
        # 两格一次事件（部分鼠标加速后会出现 240）
        self.assertEqual(input_hooks.wheel_steps(0, 240), (2, 0))

    def test_wheel_steps_accumulates_small_deltas(self):
        accum, steps = 0, 0
        for _ in range(8):  # 触摸板常见的小增量 15
            s, accum = input_hooks.wheel_steps(accum, 15)
            steps += s
        self.assertEqual(steps, 1)
        self.assertEqual(accum, 0)

    def test_wheel_steps_mixed_direction(self):
        steps, accum = input_hooks.wheel_steps(60, -100)
        self.assertEqual((steps, accum), (0, -40))
        steps, accum = input_hooks.wheel_steps(accum, 160)
        self.assertEqual((steps, accum), (1, 0))

    def test_hit_test(self):
        pt = input_hooks.POINT()
        old = input_hooks.TRAY_RECT["rect"]
        try:
            input_hooks.TRAY_RECT["rect"] = None
            pt.x, pt.y = 10, 10
            self.assertFalse(input_hooks.in_tray(pt))

            input_hooks.TRAY_RECT["rect"] = (1534, 1140, 40, 60)
            pt.x, pt.y = 1550, 1170
            self.assertTrue(input_hooks.in_tray(pt))
            pt.x, pt.y = 1533, 1170  # 2px 容差内
            self.assertTrue(input_hooks.in_tray(pt))
            pt.x, pt.y = 1500, 1170
            self.assertFalse(input_hooks.in_tray(pt))
            pt.x, pt.y = 1550, 1100
            self.assertFalse(input_hooks.in_tray(pt))
            pt.x, pt.y = 1578, 1205  # 右下边界外（含 2px 容差）
            self.assertFalse(input_hooks.in_tray(pt))
        finally:
            input_hooks.TRAY_RECT["rect"] = old


class BleReconnectTest(unittest.TestCase):
    def test_scans_and_connects_only_previously_connected_device(self):
        from threading import Event
        from unittest.mock import Mock, patch
        from app import worker

        devices = [{"name": "XiaoE Other", "address": "CC:DD"},
                   {"name": "XiaoE", "address": "aa:bb"}]
        with patch.dict(worker.cfg, {"ble_device": "AA:BB"}), \
                patch.object(worker.ble, "scan", return_value=devices) as scan, \
                patch.object(worker.ble, "connect", return_value=(True, "")) as connect, \
                patch.object(worker.ble, "is_connected", return_value=True):
            self.assertEqual(worker._ble_reconnect(Mock(), Event()), (True, "XiaoE", "aa:bb"))
            scan.assert_called_once()
            connect.assert_called_once_with("aa:bb", timeout=25.0)
            connect.reset_mock()
            scan.return_value = devices[:1]
            self.assertFalse(worker._ble_reconnect(Mock(), Event())[0])
            connect.assert_not_called()

    def test_disabling_during_scan_prevents_connection(self):
        from threading import Event
        from unittest.mock import Mock, patch
        from app import worker

        cancelled = Event()

        def scan(**kwargs):
            cancelled.set()
            return [{"name": "XiaoE", "address": "AA:BB"}]

        with patch.dict(worker.cfg, {"ble_device": "AA:BB"}), \
                patch.object(worker.ble, "scan", side_effect=scan), \
                patch.object(worker.ble, "connect") as connect:
            self.assertFalse(worker._ble_reconnect(Mock(), cancelled)[0])
            connect.assert_not_called()

    def test_reconnect_schedules_retry_and_respects_switch_and_manual_disconnect(self):
        from unittest.mock import Mock, patch
        from app.ui import main_window as ui

        class Controller:
            poll = ui.MainWindow.poll
            handle_result = ui.MainWindow.handle_result
            _try_ble_reconnect = ui.MainWindow._try_ble_reconnect
            set_ble_auto_reconnect = ui.MainWindow.set_ble_auto_reconnect
            ble_disconnect = ui.MainWindow.ble_disconnect
            BLE_RECONNECT_INITIAL_MS = ui.MainWindow.BLE_RECONNECT_INITIAL_MS
            BLE_RECONNECT_RETRY_MS = ui.MainWindow.BLE_RECONNECT_RETRY_MS

            def set_ble_connected(self, ok, status):
                ui.BLE_CONNECTED["ok"] = ok
                self._ble_busy = False

        ctl = Controller()
        ctl.cfg = {"ble_auto_reconnect": True}
        ctl.set_option = ctl.cfg.__setitem__
        ctl._ble_busy = ctl._ble_manual_disconnect = False
        ctl._ble_reconnect_cancel = None
        ctl._ble_reconnect_timer = Mock()
        ctl._schedule_ble_reconnect = Mock()
        ctl.devicePage = ctl.log = Mock()
        ctl._ble_state_ver = ctl._tick = 0
        with patch.dict(ui.BLE_CONNECTED, {"ok": True}), \
                patch.object(ui.ble, "is_connected", return_value=False), \
                patch.object(ui.ble, "state_version", return_value=0), \
                patch.object(ui, "cmd_q") as queue:
            ctl.poll()
            ctl._schedule_ble_reconnect.assert_called_once_with(6500)
            ctl._try_ble_reconnect()
            token = ctl._ble_reconnect_cancel
            queue.put.assert_called_once_with(("ble_reconnect", token))
            ctl.handle_result("BLE重连", False, "no device")
            ctl._schedule_ble_reconnect.assert_called_with(10000)
            ctl._try_ble_reconnect()
            token = ctl._ble_reconnect_cancel
            ctl.set_ble_auto_reconnect(False)
            self.assertTrue(token.is_set())
            ctl._schedule_ble_reconnect.reset_mock()
            ctl.handle_result("BLE重连", False, "cancelled")
            ctl._schedule_ble_reconnect.assert_not_called()
            ctl.set_ble_auto_reconnect(True)
            ui.BLE_CONNECTED["ok"] = True
            ctl.ble_disconnect()
            ctl.poll()
            ctl.handle_result("BLE断开", True, "")
            ctl.poll()
            ctl._schedule_ble_reconnect.assert_not_called()


class QishuiTest(unittest.TestCase):
    def test_fast_frame_discard(self):
        import threading
        from unittest.mock import patch, Mock
        from app import qishui as q
        images = [Mock(shape=(2400, 1080, 3)) for _ in range(3)]
        stop = threading.Event()
        with patch.dict(q.cfg, qishui_speed=9), patch.object(q, 'screen_cache', None), \
                patch.object(q, '_frame', threading.local()), \
                patch.object(q, 'screenshot', side_effect=images):
            frames = q.FramePipeline()
            try:
                self.assertIs(frames.take(stop), images[0])
                frames.pending.result(timeout=2)
                frames.discard()
                q.cfg['qishui_speed'] = 5
                self.assertIs(frames.take(stop), images[2])
                self.assertIsNone(frames.pending)
                stop.set()
                self.assertIsNone(frames.take(stop))
            finally:
                frames.close()

    def test_speed_profiles(self):
        from app import qishui as q
        from unittest.mock import patch
        with patch.dict(q.cfg):
            for level, expected in [(1, (1200, 720)), (5, (100, 720)),
                                    (7, (0, 720)), (9, (0, 608)),
                                    (None, (100, 720)), (10, (100, 720))]:
                q.cfg['qishui_speed'] = level
                self.assertEqual(q.speed_profile(), expected)

    """神秘小零食（汽水音乐自动看广告）：识别、区域过滤与点击链路。"""

    def setUp(self):
        from app import qishui
        self.qishui = qishui
        self._calls = []
        self._old_adb_raw = qishui.adb_raw
        qishui.screen_cache = None
        qishui.last_click = {"target": None, "x": -1, "y": -1, "ts": 0.0}
        qishui.click_seq = 0
        qishui.set_screen_size(1080, 2400)
        qishui._emit = lambda evt: self._calls.append(evt)

        def fake_adb_raw(args, binary=False, timeout=20):
            self._calls.append(("adb", list(args)))
            if args[:1] == ["shell"] and args[1:3] == ["input", "tap"]:
                return 0, "", ""
            if args[:1] == ["shell"] and args[1:3] == ["input", "keyevent"]:
                return 0, "", ""
            return 0, (b"" if binary else ""), ""

        qishui.adb_raw = fake_adb_raw
        qishui.adb = lambda args, binary=False, timeout=20: (b"" if binary else "")

    def tearDown(self):
        self.qishui.adb_raw = self._old_adb_raw
        self.qishui._emit = None

    def _taps(self):
        return [c[1] for c in self._calls if isinstance(c, tuple)
                and c[0] == "adb" and c[1][:3] == ["shell", "input", "tap"]]

    def test_normalize_and_fuzzy_match(self):
        q = self.qishui
        self.assertEqual(q.normalize_text("领取成功 ×"), "领取成功")
        self.assertTrue(q.text_match("领取成功，关闭，按钮", "领取成功"))
        self.assertTrue(q.text_match("领収奖励", "领取奖励"))
        self.assertFalse(q.text_match("广告", "关闭广告"))
        self.assertFalse(q.text_match("", "领取奖励"))

    def test_reward_click_prefers_claim_over_close(self):
        q = self.qishui
        nodes = [
            ("领取成功", 940, 140, 880, 100, 1040, 180),   # 右上角关闭胶囊
            ("领取奖励", 540, 1300, 440, 1250, 640, 1350),
        ]
        self.assertEqual(q.match_and_click(nodes, "ocr", None), "领取奖励")
        self.assertEqual(self._taps(), [["shell", "input", "tap", "540", "1300"]])

    def test_close_and_live_enter_guard(self):
        q = self.qishui
        nodes = [
            ("4s后进入直播间", 540, 2200, 100, 2160, 900, 2240),
            ("取消", 960, 2200, 920, 2160, 1000, 2240),
        ]
        self.assertEqual(q.match_and_click(nodes, "ocr", None), "取消")
        self.assertEqual(self._taps(), [["shell", "input", "tap", "960", "2200"]])

    def test_out_of_roi_is_ignored(self):
        q = self.qishui
        nodes = [("领取奖励", 540, 200, 440, 150, 640, 250)]  # 在顶部，不在领奖区域
        self.assertIsNone(q.match_and_click(nodes, "ocr", None))
        self.assertEqual(self._taps(), [])

    def test_skip_can_be_disabled(self):
        q = self.qishui
        nodes = [("跳过", 980, 120, 900, 60, 1060, 180)]
        old = q.ENABLE_SKIP
        try:
            q.ENABLE_SKIP = False
            self.assertIsNone(q.match_and_click(nodes, "ocr", None))
            q.ENABLE_SKIP = True
            self.assertEqual(q.match_and_click(nodes, "ocr", None), "跳过")
        finally:
            q.ENABLE_SKIP = old

    def test_duplicate_click_suppressed_within_window(self):
        q = self.qishui
        nodes = [("领取奖励", 540, 1300, 440, 1250, 640, 1350)]
        self.assertEqual(q.match_and_click(nodes, "ocr", None), "领取奖励")
        # 3 秒内同坐标只允许点一次：第二次调用 do_click 返回 False，不会下发 tap
        self.assertFalse(q.do_click(540, 1300, "领取奖励", "领取奖励", "ocr"))
        self.assertEqual(len(self._taps()), 1)

    def test_device_serial_is_passed_when_configured(self):
        # 必须改 qishui 模块持有的那个 cfg 字典本体（config.cfg 可能已被别的测试替换过）
        q = self.qishui
        old = q.cfg.get("device", "")
        q.cfg["device"] = "192.168.1.5:5555"
        try:
            base, dev = q._adb_base()
            self.assertEqual(dev, "192.168.1.5:5555")
        finally:
            q.cfg["device"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
