# -*- coding: utf-8 -*-
"""主窗口：FluentWindow 导航 + 控制器（连接 UI 与后台业务）。"""

import ctypes
import os
import time
from threading import Event

from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.QtGui import QColor, QIcon

from qfluentwidgets import (FluentIcon, FluentWindow, InfoBar, InfoBarPosition,
                            NavigationItemPosition, Theme, isDarkTheme, setTheme)

from .. import input_hooks
from .. import ble
from ..bus import CONNECTED, BLE_CONNECTED, capture_q, cmd_q, result_q, tray_q
from ..config import (binding_display, cfg, is_valid_binding, resource_path,
                      save_config)
from ..tray import TrayIcon
from .pages import (BLE_HINT_DEFAULT, DevicePage, LogPage, PlaybackPage,
                    QishuiPage, SettingsPage, VolumePage, _ICON_CAFE)

# 直接改 z 序用的常量（SetWindowPos）
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010

# 必须声明参数类型：64 位下窗口句柄是 8 字节，按默认 c_int 传会被截断，
# SetWindowPos 静默失败（返回 0 但窗口层级没变）。
_user32 = ctypes.windll.user32
_user32.SetWindowPos.restype = ctypes.c_bool
_user32.SetWindowPos.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]


class MainWindow(FluentWindow):
    """悬浮小窗形态：可以随意拖动/缩放，但不支持最大化与全屏。

    这不是"随便定的"——界面按 880~1180 宽的悬浮窗排版，拉到 1920 后
    两栏会被拉成一片空板，怎么看都不如小窗。所以直接从窗口层禁掉最大化：
    标题栏按钮隐藏 + 去掉 WindowMaximizeButtonHint + 尺寸上限，
    贴顶 Snap / Win+↑ 也只会在上限尺寸内还原。
    """

    MAX_WIDTH = 1180
    MAX_HEIGHT = 860
    BLE_RECONNECT_INITIAL_MS = 6500
    BLE_RECONNECT_RETRY_MS = 10000

    def __init__(self):
        super().__init__()
        self.cfg = cfg
        self.muted = False
        self._capture = None
        # 录制热键前的真实 adb 状态，录制结束按它恢复（见 request_capture）
        self._capture_restore = (False, "未连接")

        self.setWindowTitle("手机音乐控制")
        icon_file = resource_path("music.png")
        if os.path.exists(icon_file):
            self.setWindowIcon(QIcon(icon_file))
        else:
            self.setWindowIcon(FluentIcon.MUSIC.icon())
        # 关闭 Mica：让窗口背景由 Qt 按当前主题绘制，避免「深色主题 + 浅色系统」时文字不可读
        self.setMicaEffectEnabled(False)
        self.setCustomBackgroundColor(QColor(243, 243, 243), QColor(32, 32, 32))
        self.resize(980, 720)
        self.setMinimumSize(880, 620)
        self._restoring = False
        self._setup_floating()

        self.devicePage = DevicePage(self)
        self.playbackPage = PlaybackPage(self)
        self.volumePage = VolumePage(self)
        self.qishuiPage = QishuiPage(self)
        self.logPage = LogPage(self)
        self.settingsPage = SettingsPage(self)

        self.addSubInterface(self.devicePage, FluentIcon.CONNECT, "连接设备")
        self.addSubInterface(self.playbackPage, FluentIcon.MUSIC, "播放控制")
        self.addSubInterface(self.volumePage, FluentIcon.MIX_VOLUMES, "音量")
        self.addSubInterface(self.qishuiPage, _ICON_CAFE, "神秘小零食")
        self.addSubInterface(self.logPage, FluentIcon.DOCUMENT, "运行日志")
        self.addSubInterface(self.settingsPage, FluentIcon.SETTING, "设置",
                             NavigationItemPosition.BOTTOM)
        self.navigationInterface.setExpandWidth(200)
        self.navigationInterface.setMinimumExpandWidth(700)
        self.navigationInterface.setMenuButtonVisible(False)
        self.navigationInterface.expand(useAni=False)

        # 窗口层级：默认不置顶。设置里的「窗口置顶」只在普通大小下生效，
        # 一旦最大化/全屏就强制取消，否则别的窗口永远盖不上来，用户会觉得
        # 「切不出去」。真正的应用时机在 showEvent（那时才有 HWND）。
        self._topmost_applied = None
        self._topmost_pending = bool(self.cfg.get("topmost", False))
        self._apply_theme(self.cfg.get("theme", "auto"))

        self.tray = TrayIcon(self, self)
        self._tray_hidden = False
        # 状态帧版本号：变了说明手机上报了新一帧（音量/曲目/进度），见 _apply_ble_state
        self._ble_state_ver = 0
        self._ble_state_seen = False
        # 自动发现/连接进行中：挡住连点（后台是单线程，排队只会互相打架）
        self._ble_busy = False
        self._ble_manual_disconnect = False
        self._ble_reconnect_cancel = None
        self._ble_reconnect_timer = QTimer(self)
        self._ble_reconnect_timer.setSingleShot(True)
        self._ble_reconnect_timer.timeout.connect(self._try_ble_reconnect)
        self.log("托盘图标：%s" % ("已在通知区域显示，鼠标悬停可滚轮调音量"
                                if TrayIcon.is_available() else "系统通知区域不可用"))

        self.set_connected(False, "未连接")
        self.set_ble_connected(False, "未连接")
        self.log(f"程序已启动，输入钩子：鼠标={'正常' if input_hooks.mouse_hook_ok else '失败'}，"
                 f"键盘={'正常' if input_hooks.keyboard_hook_ok else '失败'}")

        self.timer = QTimer(self)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.poll)
        self._tick = 0
        self.timer.start()

    # ------------------------------------------------------------------
    # 控制器接口（供各页面调用）
    # ------------------------------------------------------------------
    def is_connected(self):
        return CONNECTED["ok"]

    def is_any_connected(self):
        """adb 或 BLE 任一连接。音量页/滚轮等输入复用判断用。"""
        return CONNECTED["ok"] or BLE_CONNECTED["ok"]

    def toast(self, title, content="", success=True, duration=2500):
        fn = InfoBar.success if success else InfoBar.error
        fn(title=title, content=content, orient=Qt.Horizontal, isClosable=True,
           position=InfoBarPosition.TOP_RIGHT, duration=duration, parent=self)

    def log(self, text):
        self.logPage.append(f"[{time.strftime('%H:%M:%S')}] {text}")

    def connect(self):
        addr = self.devicePage.addrEdit.text().strip()
        self.devicePage.set_status("连接中…", "#c8a400")
        cmd_q.put(("connect", addr))

    def detect(self):
        self.devicePage.devicesLabel.setText("正在检测设备…")
        cmd_q.put(("devices",))

    # ------------------------------------------------------------------
    # BLE（ESP32 直连）
    # ------------------------------------------------------------------
    def ble_auto_connect(self):
        """ESP32 侧只有一个按钮：点一下就把扫描、挑设备、连接全做完。

        `_ble_busy` 是本地闸门：整段最坏要走"直连上次地址 → 扫描 6s →
        连一台"约 20 秒，不禁用按钮的话连点会在后台排起一串互相打架的
        连接任务（蓝牙栈只会越来越乱）。真正的收尾在 set_ble_connected。
        """
        if BLE_CONNECTED["ok"] or self._ble_busy or self._ble_manual_disconnect:
            return
        self._ble_reconnect_timer.stop()
        self._ble_busy = True
        self.devicePage.set_ble_busy(True)
        self.devicePage.set_ble_status("正在发现并连接…", "#c8a400")
        self.log("开始自动发现 ESP32：先试上次的地址，失败则扫描附近设备")
        cmd_q.put(("ble_auto_connect",))

    def set_ble_auto_reconnect(self, enabled):
        self.set_option("ble_auto_reconnect", enabled)
        if not enabled:
            waiting = self._ble_reconnect_timer.isActive()
            self._ble_reconnect_timer.stop()
            if self._ble_reconnect_cancel is not None:
                self._ble_reconnect_cancel.set()
            elif waiting:
                self.devicePage.set_ble_status("连接已断开", "#8a8a8a")

    def _schedule_ble_reconnect(self, delay_ms):
        self.devicePage.set_ble_status("等待自动重连…", "#c8a400")
        self._ble_reconnect_timer.start(delay_ms)

    def _try_ble_reconnect(self):
        if (not self.cfg.get("ble_auto_reconnect", True) or BLE_CONNECTED["ok"]
                or self._ble_busy or self._ble_manual_disconnect):
            return
        self._ble_busy = True
        self._ble_reconnect_cancel = Event()
        self.devicePage.set_ble_busy(True)
        self.devicePage.set_ble_status("正在自动重连…", "#c8a400")
        cmd_q.put(("ble_reconnect", self._ble_reconnect_cancel))

    def ble_disconnect(self):
        self._ble_reconnect_timer.stop()
        self._ble_manual_disconnect = True
        self.devicePage.set_ble_busy(True)
        cmd_q.put(("ble_disconnect",))

    def ble_cmd(self, opcode):
        if not BLE_CONNECTED["ok"]:
            self.toast("ESP32 未连接", "请先在「连接设备」页连接屏幕", success=False)
            return
        cmd_q.put(("ble_cmd", opcode))

    def set_ble_connected(self, ok, status_text):
        """统一维护 BLE 连接状态，独立于 adb。"""
        BLE_CONNECTED["ok"] = ok
        self._ble_busy = False
        self.devicePage.set_ble_busy(False)
        self.devicePage.set_ble_status(status_text, "#2e8b57" if ok else "#8a8a8a")
        self.devicePage.set_ble_available(ok)
        if not ok:
            # 掉线/断开后说明也要跟着退回"点一下就能连"，否则卡片上一直写着
            # "已连接 xxx"，看起来像还连着。
            self.devicePage.set_ble_hint(BLE_HINT_DEFAULT)
        # 只连 ESP32 时「音量」页也要能用：绝对音量由状态帧带上来，
        # 调节走相对步进（0x04/0x05），静音走 0x08 —— 不再依赖 adb。
        self.volumePage.set_available(ok or CONNECTED["ok"])
        # 同理，播放控制页在只连屏幕时也可用（键码由 worker 翻成 opcode）
        self.playbackPage.set_available(ok or CONNECTED["ok"])
        if not ok:
            self._ble_state_seen = False
        # 托盘要跟着变：只连 ESP32 时不能还写着"未连接"
        self.tray.set_links(adb_ok=CONNECTED["ok"], esp_ok=ok)

    def disconnect(self):
        cmd_q.put(("disconnect",))

    def _apply_ble_state(self, st):
        """把手机上报的状态帧用起来（2026-11-21：绝对音量改走 BLE）。

        之前电脑端只写 CMD、从不订阅 STATE，所以"当前音量"除了 adb 别无来源，
        只连屏幕时「音量」页只能显示 "--%"。现在 App 在状态帧里带了
        `vol` / `vmax`（档位 + 上限），ESP 原样转给电脑，这里直接拿来刷界面。

        adb 在线时**不动**滑杆：两路写同一个滑杆会互相拽 —— adb 的回读晚几十
        毫秒，正好把刚拖到的位置拖回去。
        """
        if not st:
            return
        vol = st.get("vol")
        vmax = st.get("vmax")
        if not self._ble_state_seen and isinstance(vol, int) and isinstance(vmax, int):
            self._ble_state_seen = True
            self.log(f"收到手机状态帧：音量 {vol}/{vmax}（此后由状态帧更新）")
        if CONNECTED["ok"]:
            return
        if not isinstance(vol, int) or not isinstance(vmax, int) or vmax <= 0:
            return
        vol = max(0, min(vol, vmax))
        self.volumePage.sync(vol, vmax)
        self.tray.set_volume(vol, vmax)

    def send_key(self, code, label):
        # 两路任一连接即可：BLE 在线时 worker 会把这个键码翻成 0x01~0x06 下发，
        # 所以「播放控制」页的按钮在只连屏幕时同样有用（原来的 ESP32 页
        # 就是为了这件事存在的，现在它并进连接页了）。
        if not self.is_any_connected():
            self.toast("未连接设备", "请先在「连接设备」页连接手机或 ESP32",
                       success=False)
            return
        cmd_q.put(("keyevent", code, label))

    def sync_volume(self):
        if not self.is_connected():
            self.toast("未连接设备", "请先连接手机", success=False)
            return
        self.volumePage._pending = None
        cmd_q.put(("volume_get",))

    def set_volume(self, target):
        cmd_q.put(("volume_set", int(target)))

    def toggle_mute(self):
        # 静音在两路都能做：BLE 是 0x08 绝对静音帧，adb 是按键码 164/163。
        if not self.is_any_connected():
            self.toast("未连接设备", "请先在「连接设备」页连接手机或 ESP32",
                       success=False)
            return
        self.muted = not self.muted
        self.volumePage.muteBtn.setText("取消静音" if self.muted else "静音")
        self.tray.set_muted(self.muted)
        # 明确的"要静音 / 要取消"：BLE 下是 0x08 帧，adb 下是键码，
        # 两边的实际静音状态不会因为某一次丢包就长期错位。
        cmd_q.put(("mute", self.muted))

    def request_capture(self, which):
        # 录制热键只需要"有一路能用"，不必是 adb
        if not self.is_any_connected():
            self.toast("未连接设备", "请先在「连接设备」页连接手机或 ESP32",
                       success=False)
            return
        if not (input_hooks.mouse_hook_ok or input_hooks.keyboard_hook_ok):
            self.toast("输入钩子未安装", "无法捕获按键，请重启程序", success=False)
            return
        self._capture = which
        input_hooks.capture_action["which"] = which
        self.playbackPage.set_capturing(which)
        # 录制期间要冻结控制控件，但**不能假装 adb 连上了**：只连屏幕时
        # 恢复阶段若硬写 set_connected(True)，手机状态会一直是绿的。
        self._capture_restore = (CONNECTED["ok"],
                                 "设备已连接" if CONNECTED["ok"] else "未连接")
        self.set_connected(CONNECTED["ok"], "等待按键…", busy=True)

    def cancel_capture(self):
        self._capture = None
        input_hooks.capture_action["which"] = None
        self.playbackPage.set_capturing(None)
        self.set_connected(*self._capture_restore)

    def set_theme(self, value):
        self._apply_theme(value)
        self.cfg["theme"] = value
        save_config()

    def _apply_theme(self, value):
        setTheme({"auto": Theme.AUTO, "light": Theme.LIGHT, "dark": Theme.DARK}.get(
            value, Theme.AUTO))
        self._sync_title_bar_buttons()

    def _sync_title_bar_buttons(self):
        """按当前主题显式设置标题栏按钮颜色。

        最小化/最大化/关闭按钮由 qframelesswindow 手工绘制，图标与背景色取自
        QSS 的 qproperty-normalColor 等属性。这些属性在窗口首次显示时会被重置为
        默认黑色，导致深色主题下按钮不可见；因此在按钮自身上落一份样式表，
        使其在后续每次样式刷新时都能稳定生效。
        """
        light = not isDarkTheme()
        icon = "black" if light else "white"
        hover_bg = "rgba(0, 0, 0, 26)" if light else "rgba(255, 255, 255, 26)"
        pressed_bg = "rgba(0, 0, 0, 51)" if light else "rgba(255, 255, 255, 51)"

        for btn in (self.titleBar.minBtn, self.titleBar.maxBtn):
            btn.setStyleSheet(f"""
* {{
    qproperty-normalColor: {icon};
    qproperty-hoverColor: {icon};
    qproperty-pressedColor: {icon};
    qproperty-normalBackgroundColor: transparent;
    qproperty-hoverBackgroundColor: {hover_bg};
    qproperty-pressedBackgroundColor: {pressed_bg};
}}""")
            btn.update()

        closeBtn = self.titleBar.closeBtn
        closeBtn.setStyleSheet(f"""
* {{
    qproperty-normalColor: {icon};
    qproperty-normalBackgroundColor: transparent;
    qproperty-hoverColor: white;
    qproperty-hoverBackgroundColor: rgb(232, 17, 35);
    qproperty-pressedColor: white;
    qproperty-pressedBackgroundColor: rgb(241, 112, 122);
}}""")
        closeBtn.update()

    # ---- 窗口形态（悬浮小窗） -----------------------------------------
    def _setup_floating(self):
        """固定成悬浮小窗：不给最大化、不给全屏、尺寸有上限。"""
        self.setMaximumSize(self.MAX_WIDTH, self.MAX_HEIGHT)

        # 去掉系统级最大化能力：任务栏右键「最大化」、Win+↑ 都不会再铺满屏幕
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowMaximizeButtonHint)

        # qfluentwidgets 的标题栏是自绘的，按钮得单独隐藏；
        # 双击标题栏默认会切换最大化，这里一并关掉
        try:
            self.titleBar.maxBtn.hide()
            self.titleBar.setDoubleClickEnabled(False)
        except Exception:
            pass

    # ---- 窗口层级 -----------------------------------------------------
    def _apply_topmost(self, on):
        """切换窗口置顶，但不用 Qt 的 setWindowFlag。

        setWindowFlag 会让 Qt 隐藏窗口再重新显示，最大化状态、焦点、任务栏
        位置都会丢一次，用户从设置里点一下开关，窗口就自己跳回小窗了。
        这里直接改 z 序（SetWindowPos），窗口状态原样保留。失败时才退回
        Qt 的做法。
        """
        on = bool(on)
        if self._topmost_applied is on:
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(HWND_TOPMOST if on else HWND_NOTOPMOST),
                0, 0, 0, 0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
            self._topmost_applied = on
        except Exception:
            self._topmost_applied = on
            self.setWindowFlag(Qt.WindowStaysOnTopHint, on)
            self.show()

    def _sync_topmost(self):
        """按「设置里的开关 + 当前窗口状态」决定是否真的置顶。

        最大化或全屏时永远不置顶：这才是用户能随手 Alt+Tab / 点任务栏
        切到别的程序的前提。还原成普通窗口后再按设置恢复。
        """
        want = bool(self.cfg.get("topmost", False))
        if self.isMaximized() or self.isFullScreen() or self.isMinimized():
            want = False
        self._topmost_pending = want
        self._apply_topmost(want)

    def set_topmost(self, checked):
        self.cfg["topmost"] = bool(checked)
        save_config()
        self._sync_topmost()

    def showEvent(self, event):
        super().showEvent(event)
        if self._topmost_applied is None:
            self._sync_topmost()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            # 就算走了 Snap / Win+↑ / 系统接口，也立刻还原成小窗 —— 这个应用
            # 只在悬浮尺寸下排版，全屏状态没有意义。
            if not self._restoring and (self.isMaximized() or self.isFullScreen()):
                self._restoring = True
                self.showNormal()
                self._restoring = False
                return
            self._sync_topmost()

    def set_option(self, key, value):
        self.cfg[key] = value
        save_config()

    # ------------------------------------------------------------------
    # 状态与后台结果
    # ------------------------------------------------------------------
    def set_connected(self, ok, status_text, busy=False):
        """统一维护连接状态：冻结/解锁所有控制控件。"""
        CONNECTED["ok"] = ok and not busy
        self.devicePage.set_status(status_text, "#2e8b57" if ok else "#8a8a8a")
        self.devicePage.connectBtn.setEnabled(not busy)
        self.devicePage.disconnectBtn.setEnabled(ok and not busy)
        # 只连屏幕时播放页也要能用：按钮走 worker 的键码→opcode 映射
        self.playbackPage.set_available((ok or BLE_CONNECTED["ok"]) and not busy)
        # 只连屏幕（BLE）时音量页同样要可用，见 set_ble_connected
        self.volumePage.set_available((ok or BLE_CONNECTED["ok"]) and not busy)
        # 托盘用 `ok` 而不是 `ok and not busy`：捕获按键（busy）期间链路其实还连着，
        # 图标不该跟着闪一下灰色。ESP32 那一路的状态由 set_ble_connected 维护。
        self.tray.set_links(adb_ok=ok, esp_ok=BLE_CONNECTED["ok"])

    def on_connect_ok(self, ok, msg):
        if ok:
            self.set_connected(True, "设备已连接")
            self.devicePage.show_panel("phone")
            self.devicePage.addrEdit.setText(self.cfg.get("device", ""))
            self.log(f"连接成功：{msg.splitlines()[0] if msg else ''}")
            self.toast("连接成功", "现在可以用侧键切歌、调节音量了")
            cmd_q.put(("volume_get",))
        else:
            self.set_connected(False, "连接失败")
            self.log(f"连接失败：{msg}")
            self.toast("连接失败", "请检查 USB 调试 / 设备地址", success=False)

    def poll(self):
        while True:
            try:
                label, ok, msg = result_q.get_nowait()
            except Exception:
                break
            self.handle_result(label, ok, msg)
        while True:
            try:
                which, btn = capture_q.get_nowait()
            except Exception:
                break
            self.finish_capture(which, btn)
        while True:
            try:
                step = tray_q.get_nowait()
            except Exception:
                break
            self.volumePage.on_wheel(step)
        # 神秘小零食：排空后台线程的日志/状态事件，并刷新运行指示灯
        # （用 getattr 兜底：单元测试里的 Controller 替身没有这个页面）
        qishui_page = getattr(self, "qishuiPage", None)
        if qishui_page is not None:
            qishui_page.poll()
        # BLE 掉线（ESP32 掉电 / 走出范围）：托盘与 ESP 页要跟着变。
        # 少了这一步，"已连接"会一直挂着，热键发出去全部失败，
        # 用户只会觉得"按键没反应"，看不出是链路断了。
        if (BLE_CONNECTED["ok"] and not self._ble_busy and not self._ble_manual_disconnect
                and not ble.is_connected()):
            self.set_ble_connected(False, "连接已断开")
            if self.cfg.get("ble_auto_reconnect", True):
                self.log("ESP32 意外掉线，即将扫描并重新连接")
                self._schedule_ble_reconnect(self.BLE_RECONNECT_INITIAL_MS)
            else:
                self.log("ESP32 意外掉线，自动重连已关闭，可手动连接")
        # 手机上报的新状态帧：绝对音量、播放态都从这一条来
        ver = ble.state_version()
        if ver != self._ble_state_ver:
            self._ble_state_ver = ver
            self._apply_ble_state(ble.state())
        # 托盘图标可能随任务栏位置变化，定期刷新给钩子用的命中矩形
        self._tick += 1
        if self._tick % 5 == 0:  # 约 300ms 一次即可，没必要每帧都查窗口
            input_hooks.set_tray_rect(self.tray.geometry_physical())
            if self.tray.hidden_in_overflow != self._tray_hidden:
                self._tray_hidden = self.tray.hidden_in_overflow
                if self._tray_hidden:
                    self.log("托盘图标目前折叠在任务栏的「^」浮层里：把它从浮层拖到任务栏上固定，"
                             "之后就能把鼠标移到图标上滚动滚轮调节音量。")

    def handle_result(self, label, ok, msg):
        if label == "检测设备":
            if ok:
                self.devicePage.devicesLabel.setText(msg or "未检测到设备")
                self.log("已检测设备：\n" + (msg or ""))
            else:
                self.devicePage.devicesLabel.setText(msg or "检测失败")
                self.log("检测设备失败：" + (msg or ""))
        elif label == "连接设备":
            self.on_connect_ok(ok, msg)
        elif label == "断开设备":
            self.set_connected(False, "未连接")
            self.log("已断开设备，所有控制已冻结")
        elif label == "音量同步":
            if ok:
                try:
                    cur, mx = (int(x) for x in msg.split(","))
                    self.volumePage.sync(cur, mx)
                    self.tray.set_volume(cur, mx)
                    self.log(f"已读取音量：{cur}/{mx}")
                except Exception:
                    self.log(f"音量解析失败：{msg}")
            else:
                self.log("读取音量失败：" + (msg or ""))
                self.toast("读取音量失败", msg or "", success=False)
        elif label == "音量":
            self.log(f"音量调节{'成功' if ok else '失败'}：{msg}")
            if ok:
                # 回读实际值，避免档位换算误差
                try:
                    cur, mx = (int(x) for x in msg.replace("音量", "").strip().split("/"))
                    self.volumePage.sync(cur, mx)
                    self.tray.set_volume(cur, mx)
                except Exception:
                    pass
            else:
                self.toast("音量调节失败", msg or "", success=False)
        elif label == "BLE进度":
            # 自动发现的中途状态（扫描中 / 正在连某一台）。只有状态行在动，
            # 用户就知道程序没卡死 —— 蓝牙扫描本身最长要 6 秒。
            self.devicePage.set_ble_status(msg or "处理中…", "#c8a400")
            self.log(msg or "")
        elif label in ("BLE连接", "BLE重连"):
            reconnect = label == "BLE重连"
            if reconnect:
                cancelled = self._ble_reconnect_cancel.is_set()
                self._ble_reconnect_cancel = None
                if cancelled and ok:
                    self.ble_disconnect()
                    return
                if not ok:
                    self.set_ble_connected(False, "连接已断开")
                    if not cancelled and self.cfg.get("ble_auto_reconnect", True):
                        self.log(f"ESP32 重连未成功：{msg}；10 秒后再试")
                        self._schedule_ble_reconnect(self.BLE_RECONNECT_RETRY_MS)
                    return
            if ok:
                self.set_ble_connected(True, "ESP32 已连接")
                if not reconnect:
                    self.devicePage.show_panel("esp")
                mtu = ble.mtu_size()
                # MTU 直接决定状态帧能不能发下来（固件在 len > MTU-3 时不发），
                # 一直显示"--%"时先看这一行
                self.log("BLE 连接成功，切歌/音量将走 ESP32 通道"
                         + (f"（MTU {mtu}）" if mtu else ""))
                self.devicePage.set_ble_hint(
                    f"已连接 {msg or self.cfg.get('ble_device', '')}。"
                    "下次点「连接」会直接连它、跳过扫描；换了屏幕或主板才会重新扫描。")
                if not reconnect:
                    self.toast("连接成功", "ESP32 已连接，可用热键切歌、托盘滚轮调音量")
            else:
                self.set_ble_connected(False, "连接失败")
                self.log(f"BLE 连接失败：{msg}")
                self.toast("连接失败", msg or "请确认屏幕已上电并在附近", success=False,
                           duration=4000)
        elif label == "BLE断开":
            self._ble_manual_disconnect = False
            self.set_ble_connected(False, "未连接")
            self.log("已断开 ESP32")
        elif label.startswith("BLE "):
            self.log(f"{label}{'成功' if ok else '失败'}：{msg}")
            if not ok:
                self.toast(f"{label}失败", msg or "", success=False)
        else:
            self.log(f"{label}{'成功' if ok else '失败'}：" + (msg or ""))
            if not ok:
                self.toast(f"{label}失败", msg or "", success=False, duration=4000)

    def finish_capture(self, which, binding):
        # 键盘 Esc 取消录制
        if binding == "cancel":
            self.cancel_capture()
            self.log("已取消按键绑定")
            return
        if not is_valid_binding(binding):
            self.cancel_capture()
            self.toast("绑定失败", "无法识别的按键", success=False)
            return
        key = "prev_button" if which == "prev" else "next_button"
        other = "next_button" if which == "prev" else "prev_button"
        if binding == self.cfg.get(other):
            self.cancel_capture()
            name = "上一曲" if which == "prev" else "下一曲"
            other_name = "下一曲" if which == "prev" else "上一曲"
            text = binding_display(binding)
            self.log(f"绑定失败：「{name}」与「{other_name}」不能使用同一个按键（{text}）")
            self.toast("按键重复", f"{text} 已用于「{other_name}」", success=False)
            return

        self.cfg[key] = binding
        save_config()
        self._capture = None
        self.playbackPage.set_capturing(None)
        self.playbackPage.update_bindings()
        self.settingsPage.update_bindings()
        self.set_connected(*self._capture_restore)
        name = "上一曲" if which == "prev" else "下一曲"
        text = binding_display(binding)
        self.log(f"「{name}」已绑定到 {text}")
        self.toast("绑定成功", f"{name} = {text}")

    def closeEvent(self, e):
        self.timer.stop()
        # 退出时通知后台自动化线程停止：它会恢复手机音量再结束
        try:
            from .. import qishui
            qishui.stop()
        except Exception:
            pass
        input_hooks.capture_action["which"] = None
        input_hooks.set_tray_rect(None)
        self.tray.hide()
        input_hooks.stop_hook()
        cmd_q.put(None)
        ble.stop()
        save_config()
        super().closeEvent(e)
