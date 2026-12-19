# -*- coding: utf-8 -*-
"""应用页面：连接、播放、音量、日志、设置。仅负责界面表现，业务通过控制器调用。"""

import os
import time

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QFont, QTextCursor
from PyQt5.QtWidgets import (QFileDialog, QHBoxLayout, QStackedWidget,
                             QVBoxLayout, QWidget)

from qfluentwidgets import (BodyLabel, CaptionLabel, FluentIcon, LineEdit,
                            PrimaryPushButton, PushButton, ScrollArea,
                            SettingCard, SettingCardGroup, SwitchButton,
                            SwitchSettingCard, TextEdit, TitleLabel)

from ..adb import volume_index, volume_percent
from ..bus import log_q
from ..config import BINDING_GUIDE, binding_display, resource_path, cfg, save_config
from .. import qishui
from .widgets import (CardsHost, DeviceCard, DeviceShowcase, Dot, OptionCard,
                      PanelHost, SectionCard, WheelSlider, hint, slide_fade_in)

# 兼容旧版 qfluentwidgets：个别图标（如 BLUETOOTH）在新版本才加入，
# 缺失时回退到语义相近、确定存在的图标，避免运行时 AttributeError。
_ICON_BLUETOOTH = getattr(FluentIcon, "BLUETOOTH", FluentIcon.CONNECT)
# 神秘小零食页的咖啡杯图标；旧版 qfluentwidgets 没有 CAFE 时回退到 MUSIC
_ICON_CAFE = getattr(FluentIcon, "CAFE", FluentIcon.MUSIC)

CAPTURE_HINT = (f"{BINDING_GUIDE}左键用于界面操作，不参与绑定；"
                "录制的键盘按键会被程序独占，建议使用 F1~F12 或 Ctrl/Alt 组合键。")

# ESP32 卡片在"没连上"时的说明。连上后会换成"已连接 xxx，下次跳过扫描"，
# 断开/掉线再换回来 —— 两个状态共用一个常量，免得两处文案各写一遍。
BLE_HINT_DEFAULT = ("选择 ESP32S3 时会自动连接：先试上次的屏幕，连不上就扫描附近的 XiaoE。"
                    "如果连接失败，可点「连接」重试。")


def money_font_size(label, size=36):
    """设置大号数字字体。

    注意：QFont.setWeight 在 Qt5 只接受 QFont::Weight 枚举（0~87），
    传入 600 这类数值会被当成非法权重，导致数字渲染成方块。
    """
    f = QFont("Segoe UI")
    f.setPointSize(size)
    f.setWeight(QFont.DemiBold)
    label.setFont(f)


class BasePage(ScrollArea):
    """所有页面共用的骨架：页头标题 + 可滚动内容，并统一负责切页入场动画。"""

    PAGE_MS = 240          # 默认入场时长（子类自己另有节奏时会用它自己的）
    PAGE_LIFT = 10         # 内容整体上浮的距离（px），再多就显得晃
    ENTER_GAP = 0.45       # 两次入场动画之间的最小间隔，防止快速连点时叠帧

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setObjectName(title.replace(" ", "_"))
        self.view = QWidget()
        self.vBoxLayout = QVBoxLayout(self.view)
        self.vBoxLayout.setContentsMargins(28, 24, 28, 24)
        self.vBoxLayout.setSpacing(16)
        self.setWidget(self.view)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.enableTransparentBackground()

        self.titleLabel = TitleLabel(title, self)
        self.vBoxLayout.addWidget(self.titleLabel)
        self._last_enter = 0.0

    # ---- 切页入场动画 -------------------------------------------------
    def showEvent(self, event):
        """每次切到本页（左侧导航点击、从托盘唤回）播一次入场动画。

        用时间戳节流而不是"只播第一次"：来回点同一页时不该每次都重播，
        但隔一会儿再回来又该有反馈。
        """
        super().showEvent(event)
        now = time.time()
        if now - self._last_enter < self.ENTER_GAP:
            return
        self._last_enter = now
        self.play_enter()

    def play_enter(self):
        """默认入场：标题轻微落下、内容整体上浮。

        连接设备页要按当前子页面放不同的效果，所以自己覆盖了这个方法。
        """
        slide_fade_in(self.titleLabel, dy=-6, duration=180)
        slide_fade_in(self.view, dy=self.PAGE_LIFT, duration=self.PAGE_MS,
                      from_opacity=0.35)


# ---------------------------------------------------------------------------
# 连接设备
# ---------------------------------------------------------------------------
# 连接状态用颜色当唯一真相：绿=已连、黄=进行中、灰=未连。卡片上的小圆点与
# 状态文字都从这里派生，避免"面板写着已连接、卡片写着未连接"这种两套状态。
COLOR_CONNECTED = "#2e8b57"
COLOR_BUSY = "#c8a400"
COLOR_IDLE = "#8a8a8a"

PHONE_TIP = ("USB / WiFi：切歌、绝对音量、静音、播放进度全部由手机执行，功能最完整；"
             "需在手机上开启「开发者选项 → USB 调试」。")
ESP_TIP = ("蓝牙：无线免数据线，切歌与音量经屏幕转发，还能读到手机真实音量档位；"
           "屏幕上电并在附近即可，点一次就会自动找到它。")


def _state_text(color, ok):
    """面板状态色 → 卡片上的短状态词。"""
    if ok:
        return "已连接"
    return "连接中…" if color == COLOR_BUSY else "未连接"


class DevicePage(BasePage):
    """连接页：先选设备，再看设置。

    没连上任何设备时页面只做一件事 —— 把两台可选设备（手机 / ESP32 屏幕）
    连图带说明摆出来，用户点哪台就进哪台的连接设置；设置面板左上角有
    「更换设备」可以退回来重选。两路互相独立，可以只连一台，也可以都连
    （切歌优先走蓝牙，音量优先读手机）。
    """

    PICKER, PHONE, ESP = 0, 1, 2

    # 入场动画参数：面板横向滑入（px）、卡片上浮（px）、标题下落（px）
    SLIDE_X = 26
    BACK_X = 18            # 退回选择页的滑入距离更小：窄窗口下卡片贴边，位移大会被裁
    LIFT_Y = 18
    ENTER_MS = 260
    STAGGER_MS = 55        # 第二张卡片晚一点起，视线先落在手机上

    def __init__(self, ctl, parent=None):
        super().__init__("连接设备", parent)
        self.ctl = ctl

        self.stack = QStackedWidget(self.view)
        self.stack.addWidget(self._build_picker())
        self.stack.addWidget(self._build_phone_panel())
        self.stack.addWidget(self._build_esp_panel())
        self.vBoxLayout.addWidget(self.stack, 1)

        # 构造阶段不播动画：此时窗口还没显示，播了也看不到
        self.show_panel(None, animate=False)

    # ---- 入场动画 -----------------------------------------------------
    def play_enter(self):
        """按当前子页面选择入场效果（导航切回本页时也走这里）。"""
        self._play_enter(self.stack.currentIndex())

    def _play_enter(self, index, back=False):
        """选择页：标题落下 + 两张卡片错峰上浮；设置面板：横向滑入。

        back=True 表示从设置面板退回选择页，此时整页从左侧滑回来（和"先进
        去"的右侧滑入方向相反），用户能看出这是一次回退而不是重新进入。
        """
        if index == self.PICKER:
            if back:
                slide_fade_in(self.titleLabel, dx=-self.BACK_X,
                              duration=self.ENTER_MS)
                slide_fade_in(self.stack.widget(self.PICKER), dx=-self.BACK_X,
                              duration=self.ENTER_MS)
                return
            slide_fade_in(self.titleLabel, dy=-8, duration=200)
            slide_fade_in(self.phoneCard, dy=self.LIFT_Y, duration=self.ENTER_MS)
            slide_fade_in(self.espCard, dy=self.LIFT_Y, duration=self.ENTER_MS,
                          delay=self.STAGGER_MS, from_opacity=0.2)
            return
        page = self.stack.widget(index)
        slide_fade_in(page, dx=self.SLIDE_X, duration=self.ENTER_MS)

    # ---- 页面骨架 -----------------------------------------------------
    def _build_picker(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # 只留两张图：不加说明段落、底部不留 stretch，卡片跟着窗口长高，
        # 视线落在设备上（说明移进设置的提示行与卡片 tooltip）。
        # 上限与居中交给 CardsHost —— 全屏时不会把设备放成一面墙。
        self.phoneCard = DeviceCard(
            "手机", PHONE_TIP,
            resource_path(os.path.join("assets", "device_phone.png")),
            accent_light="#2b7cd3", accent_dark="#6cb6ff", parent=page)
        self.phoneCard.clicked.connect(lambda: self.show_panel("phone"))
        self.espCard = DeviceCard(
            "ESP32S3 桌面摆件", ESP_TIP,
            resource_path(os.path.join("assets", "device_esp32.png")),
            accent_light="#d97316", accent_dark="#ffa94d", parent=page)
        self.espCard.clicked.connect(self._open_esp_panel)
        self.cardsHost = CardsHost([self.phoneCard, self.espCard], page)
        v.addWidget(self.cardsHost, 1)
        return page

    def _panel_shell(self, title, icon, showcase):
        """设置面板外壳：左上角「更换设备」+ 左侧设备主视觉 + 右侧设置卡。

        左边那张图不参与交互，只负责"我在调哪台设备"的确认感；右边照旧是
        原来的设置内容。窄窗口下左图收窄、右卡自适应，不会把输入框挤没。
        """
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)

        top = QHBoxLayout()
        backBtn = PushButton(FluentIcon.LEFT_ARROW, "更换设备", page)
        backBtn.clicked.connect(lambda: self.show_panel(None))
        top.addWidget(backBtn)
        top.addStretch(1)
        v.addLayout(top)

        # 设置卡吃掉剩余宽度，但封顶 760：全屏时输入框不会被拉成一整条，
        # 整块内容由 PanelHost 居中
        showcase.setFixedHeight(showcase.HEIGHT)
        card = SectionCard(title, icon, page)
        card.setMinimumWidth(360)
        # 和左图卡等高：不全屏时两卡底边齐平；全屏时也不会被拉伸成一块空板
        card.setFixedHeight(showcase.HEIGHT)
        v.addWidget(PanelHost(showcase, card, page), 1)
        return page, card

    def _build_phone_panel(self):
        showcase = DeviceShowcase(
            "手机", "USB / WiFi · 功能最全",
            resource_path(os.path.join("assets", "device_phone.png")),
            accent_light="#2b7cd3", accent_dark="#6cb6ff")
        page, card = self._panel_shell("手机（USB / WiFi）", FluentIcon.CONNECT, showcase)

        statusRow = QHBoxLayout()
        self.dot = Dot(COLOR_IDLE, 12)
        self.statusLabel = BodyLabel("未连接", card)
        statusRow.addWidget(self.dot)
        statusRow.addWidget(self.statusLabel)
        statusRow.addStretch(1)
        card.vBoxLayout.addLayout(statusRow)

        # 按钮单独一行：面板被左图挤窄后，状态 + 三个按钮挤一行会溢出
        btnRow = QHBoxLayout()
        btnRow.setSpacing(8)
        self.connectBtn = PrimaryPushButton(FluentIcon.CONNECT, "连接", card)
        self.connectBtn.clicked.connect(self.ctl.connect)
        self.detectBtn = PushButton(FluentIcon.SYNC, "检测设备", card)
        self.detectBtn.clicked.connect(self.ctl.detect)
        self.disconnectBtn = PushButton(FluentIcon.CANCEL, "断开", card)
        self.disconnectBtn.clicked.connect(self.ctl.disconnect)
        self.disconnectBtn.setEnabled(False)
        btnRow.addWidget(self.detectBtn)
        btnRow.addWidget(self.connectBtn)
        btnRow.addWidget(self.disconnectBtn)
        btnRow.addStretch(1)
        card.vBoxLayout.addLayout(btnRow)

        addrRow = QHBoxLayout()
        addrRow.setSpacing(8)
        addrRow.addWidget(BodyLabel("设备地址", card))
        self.addrEdit = LineEdit(card)
        self.addrEdit.setPlaceholderText("USB 连接请留空；WiFi 填 手机IP:5555")
        self.addrEdit.setText(self.ctl.cfg.get("device", ""))
        self.addrEdit.setClearButtonEnabled(True)
        self.addrEdit.setMinimumWidth(180)
        addrRow.addWidget(self.addrEdit, 1)
        card.vBoxLayout.addLayout(addrRow)
        card.vBoxLayout.addWidget(hint("设备地址会随连接自动保存，下次启动自动带出。", card))

        self.devicesLabel = CaptionLabel("", card)
        self.devicesLabel.setTextColor("#606060", "#a0a0a0")
        self.devicesLabel.setWordWrap(True)
        card.vBoxLayout.addWidget(self.devicesLabel)
        return page

    def _build_esp_panel(self):
        showcase = DeviceShowcase(
            "ESP32S3 桌面摆件", "蓝牙 · 无线免数据线",
            resource_path(os.path.join("assets", "device_esp32.png")),
            accent_light="#d97316", accent_dark="#ffa94d")
        page, card = self._panel_shell("ESP32S3 桌面摆件（蓝牙）", _ICON_BLUETOOTH, showcase)

        bleRow = QHBoxLayout()
        self.bleDot = Dot(COLOR_IDLE, 12)
        self.bleStatusLabel = BodyLabel("未连接", card)
        bleRow.addWidget(self.bleDot)
        bleRow.addWidget(self.bleStatusLabel)
        bleRow.addStretch(1)
        card.vBoxLayout.addLayout(bleRow)

        btnRow = QHBoxLayout()
        btnRow.setSpacing(8)
        self.espConnectBtn = PrimaryPushButton(FluentIcon.CONNECT, "连接", card)
        self.espConnectBtn.clicked.connect(self.ctl.ble_auto_connect)
        self.espDisconnectBtn = PushButton(FluentIcon.CANCEL, "断开", card)
        self.espDisconnectBtn.clicked.connect(self.ctl.ble_disconnect)
        self.espDisconnectBtn.setEnabled(False)
        btnRow.addWidget(self.espConnectBtn)
        btnRow.addWidget(self.espDisconnectBtn)
        btnRow.addStretch(1)
        card.vBoxLayout.addLayout(btnRow)

        self.bleHintLabel = hint(BLE_HINT_DEFAULT, card)
        card.vBoxLayout.addWidget(self.bleHintLabel)
        return page

    # ---- 切换 ---------------------------------------------------------
    def _open_esp_panel(self):
        self.show_panel("esp")
        self.ctl.ble_auto_connect()

    def show_panel(self, key, animate=True):
        """切到选择页 / 手机设置 / ESP32 设置。key 为 None 时回到选择页。

        animate=True 时播转场：进设置从右侧滑入，退回选择页从左侧滑入，
        方向与"进去 / 出来"的层级感一致。
        """
        index = {"phone": self.PHONE, "esp": self.ESP}.get(key, self.PICKER)
        prev = self.stack.currentIndex()
        self.stack.setCurrentIndex(index)
        # 面板里已经有卡片标题（手机 / ESP32S3…），页头那个"连接设备"只留给
        # 选择页：省下的 ~58px 正好让 440px 的设备卡在最小窗口 880×620 里
        # 不触发滚动条。
        self.titleLabel.setVisible(key is None)
        self.verticalScrollBar().setValue(0)

        if animate and index != prev:
            self._play_enter(index, back=(index == self.PICKER))

    # ---- 手机 ---------------------------------------------------------
    def set_status(self, text, color):
        self.statusLabel.setText(text)
        self.dot.setColor(color)
        ok = color == COLOR_CONNECTED
        self.phoneCard.set_state(_state_text(color, ok), color, ok)

    # ---- ESP32 --------------------------------------------------------
    def set_ble_status(self, text, color):
        self.bleStatusLabel.setText(text)
        self.bleDot.setColor(color)
        ok = color == COLOR_CONNECTED
        self.espCard.set_state(_state_text(color, ok), color, ok)

    def set_ble_busy(self, busy):
        """连接过程中锁住按钮：整段最多要 20 秒（扫描 + 连接），
        不禁用的话用户会连点，后台就会排起一串互相打架的连接任务。"""
        self.espConnectBtn.setEnabled(not busy)
        if busy:
            self.espDisconnectBtn.setEnabled(False)

    def set_ble_available(self, ok):
        self.espDisconnectBtn.setEnabled(ok)
        self.espConnectBtn.setEnabled(not ok)

    def set_ble_hint(self, text):
        self.bleHintLabel.setText(text)


# ---------------------------------------------------------------------------
# 播放控制
# ---------------------------------------------------------------------------
class PlaybackPage(BasePage):
    def __init__(self, ctl, parent=None):
        super().__init__("播放控制", parent)
        self.ctl = ctl

        card = SectionCard("播放控制", FluentIcon.MUSIC)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.prevBtn = PushButton(FluentIcon.SKIP_BACK, "上一曲", card)
        self.prevBtn.clicked.connect(lambda: self.ctl.send_key("88", "上一曲"))
        self.playBtn = PrimaryPushButton(FluentIcon.PLAY, "播放 / 暂停", card)
        self.playBtn.clicked.connect(lambda: self.ctl.send_key("85", "播放/暂停"))
        self.nextBtn = PushButton(FluentIcon.SKIP_FORWARD, "下一曲", card)
        self.nextBtn.clicked.connect(lambda: self.ctl.send_key("87", "下一曲"))
        for b in (self.prevBtn, self.playBtn, self.nextBtn):
            b.setMinimumWidth(130)
            row.addWidget(b)
        row.addStretch(1)
        card.vBoxLayout.addLayout(row)
        card.vBoxLayout.addWidget(hint("也可以直接用鼠标侧键，无需窗口处于前台。", card))
        self.vBoxLayout.addWidget(card)

        bindCard = SectionCard("切歌按键绑定", FluentIcon.SPEED_HIGH)
        self.bindLabel = BodyLabel("", bindCard)
        bindCard.vBoxLayout.addWidget(self.bindLabel)

        bindRow = QHBoxLayout()
        bindRow.setSpacing(12)
        self.bindPrevBtn = PushButton(FluentIcon.SKIP_BACK, "设置上一曲", bindCard)
        self.bindPrevBtn.clicked.connect(lambda: self.ctl.request_capture("prev"))
        self.bindNextBtn = PushButton(FluentIcon.SKIP_FORWARD, "设置下一曲", bindCard)
        self.bindNextBtn.clicked.connect(lambda: self.ctl.request_capture("next"))
        self.cancelCaptureBtn = PushButton(FluentIcon.CANCEL, "取消", bindCard)
        self.cancelCaptureBtn.clicked.connect(self.ctl.cancel_capture)
        self.cancelCaptureBtn.setEnabled(False)
        for b in (self.bindPrevBtn, self.bindNextBtn, self.cancelCaptureBtn):
            bindRow.addWidget(b)
        bindRow.addStretch(1)
        bindCard.vBoxLayout.addLayout(bindRow)
        self.captureHint = hint(CAPTURE_HINT, bindCard)
        bindCard.vBoxLayout.addWidget(self.captureHint)
        self.vBoxLayout.addWidget(bindCard)

        mediaCard = SectionCard("鼠标媒体键（推荐）", FluentIcon.HEADPHONE)
        mediaCard.vBoxLayout.addWidget(hint(
            "若鼠标驱动把侧键设置为「上一曲 / 下一曲」，程序会直接接收系统媒体键，"
            "无需额外绑定；此通道与自行录制的鼠标/键盘按键可同时生效：", mediaCard))
        for name, value in (("下一曲", "按侧键 → 手机下一曲"),
                            ("上一曲", "按侧键 → 手机上一曲"),
                            ("播放 / 暂停", "按侧键 → 手机播放/暂停"),
                            ("停止", "按侧键 → 手机停止")):
            kv = QHBoxLayout()
            kv.setSpacing(16)
            key = BodyLabel(name, mediaCard)
            key.setFixedWidth(90)
            kv.addWidget(key)
            kv.addWidget(BodyLabel(value, mediaCard))
            kv.addStretch(1)
            mediaCard.vBoxLayout.addLayout(kv)
        self.vBoxLayout.addWidget(mediaCard)
        self.vBoxLayout.addStretch(1)

        self.update_bindings()

    def update_bindings(self):
        cfg = self.ctl.cfg
        prev = binding_display(cfg.get("prev_button"))
        nxt = binding_display(cfg.get("next_button"))
        self.bindLabel.setText(f"当前：上一曲 = {prev}    下一曲 = {nxt}")

    def set_capturing(self, which):
        active = which is not None
        self.cancelCaptureBtn.setEnabled(active)
        # 录制热键只需要"有一路能用"：只连屏幕时也能改键
        can = self.ctl.is_any_connected()
        self.bindPrevBtn.setEnabled(not active and can)
        self.bindNextBtn.setEnabled(not active and can)
        if active:
            name = "上一曲" if which == "prev" else "下一曲"
            self.captureHint.setText(
                f"正在等待按键… 请按下要用于「{name}」的鼠标按键或键盘按键"
                f"（可先按住 Ctrl / Alt / Shift；Esc 或「取消」退出）。")
        else:
            self.captureHint.setText(CAPTURE_HINT)

    def set_available(self, ok):
        for b in (self.prevBtn, self.playBtn, self.nextBtn):
            b.setEnabled(ok)
        if not self.cancelCaptureBtn.isEnabled():
            self.bindPrevBtn.setEnabled(ok)
            self.bindNextBtn.setEnabled(ok)


# ---------------------------------------------------------------------------
# 音量
# ---------------------------------------------------------------------------
class VolumePage(BasePage):
    def __init__(self, ctl, parent=None):
        super().__init__("音量", parent)
        self.ctl = ctl
        self._syncing = False
        self._pending = None
        self._last_input = 0.0  # 上一次拖动/滚轮的时间，用于避免旧读数把数值拽回去
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._flush)
        self.muted = False

        card = SectionCard("音乐音量", FluentIcon.MIX_VOLUMES)

        numRow = QHBoxLayout()
        numRow.setSpacing(6)
        self.valueLabel = TitleLabel("--", card)
        money_font_size(self.valueLabel, 36)
        self.maxLabel = CaptionLabel("", card)
        self.maxLabel.setTextColor("#606060", "#a0a0a0")
        self.maxLabel.setContentsMargins(0, 0, 0, 8)
        numRow.addWidget(self.valueLabel, 0, Qt.AlignBottom)
        numRow.addWidget(self.maxLabel, 0, Qt.AlignBottom)
        numRow.addStretch(1)
        card.vBoxLayout.addLayout(numRow)

        self.slider = WheelSlider(Qt.Horizontal, 1, card)
        self.slider.setRange(0, 100)
        self.slider.setValue(0)
        self._mx = 0  # 手机音量范围的档位上限，用于百分比与档位换算
        self.slider.setMinimumHeight(36)
        self.slider.valueChanged.connect(self.on_slide)
        self.slider.wheelStepped.connect(self.on_wheel)
        card.vBoxLayout.addWidget(self.slider)

        btnRow = QHBoxLayout()
        btnRow.setSpacing(12)
        self.muteBtn = PushButton(FluentIcon.MUTE, "静音", card)
        self.muteBtn.clicked.connect(self.ctl.toggle_mute)
        self.syncBtn = PushButton(FluentIcon.SYNC, "重新读取", card)
        self.syncBtn.clicked.connect(self.ctl.sync_volume)
        btnRow.addWidget(self.muteBtn)
        btnRow.addWidget(self.syncBtn)
        btnRow.addStretch(1)
        card.vBoxLayout.addLayout(btnRow)

        card.vBoxLayout.addWidget(hint(
            "拖动滑杆，或把鼠标放在滑杆上滚动滚轮，按 1% 一档调节；调节为静默下发，手机不会弹音量条。"
            "程序运行时，也可以把鼠标移到任务栏通知区域的托盘图标上滚动滚轮调节音量"
            "（图标被收进「^」浮层时，先把它从浮层拖到任务栏上固定）。", card))
        self.vBoxLayout.addWidget(card)
        self.vBoxLayout.addStretch(1)

    # --- 滑杆逻辑（滑杆值为百分比，0~100）---
    def on_slide(self, value):
        if self._syncing:
            return
        self._pending = int(value)
        self._last_input = time.time()
        self.valueLabel.setText(f"{self._pending}%")
        if not self._timer.isActive():
            self._timer.start()

    def on_wheel(self, step):
        if self._syncing:
            return
        from ..bus import BLE_CONNECTED, CONNECTED
        # BLE 模式（且没有 adb）：**每格直接发一条相对命令**。
        #
        # 不能走"先挪滑杆、再换算绝对目标"那条路：滑杆是百分比、命令是档位，
        # 一格 1% 换算成档位常常是 0（上限 15 时 1% = 0.15 档），滚十格才动一格。
        # 界面这边先乐观地挪一格（1 档 ≈ 100/vmax %），真实值随后由状态帧纠正。
        if BLE_CONNECTED["ok"] and not CONNECTED["ok"]:
            from ..bus import cmd_q
            cmd_q.put(("volume_step", 1 if step > 0 else -1))
            self._nudge(1 if step > 0 else -1)
            return
        if not self.ctl.is_connected():
            return
        cur = int(self.slider.value())
        self.slider.setValue(max(0, min(100, cur + step)))

    def _nudge(self, direction):
        """BLE 滚轮的乐观更新：按"一格 ≈ 1 档"挪百分比。

        设 `_last_input` 是为了让 `sync()` 在 350ms 内别把数值拽回去 ——
        这段时间里到达的状态帧还是"滚轮之前"的值。
        """
        step_pct = (100.0 / self._mx) if self._mx > 0 else 5.0
        pct = int(round(int(self.slider.value()) + direction * step_pct))
        pct = max(0, min(100, pct))
        self._syncing = True
        try:
            self.slider.setValue(pct)
        finally:
            self._syncing = False
        self._last_input = time.time()
        self.valueLabel.setText(f"{pct}%")

    def _flush(self):
        # 判断用 any_connected：只连屏幕时拖滑杆同样要能下发
        # （worker 内部按 0x04/0x05 换算成相对步数）。
        if self._pending is None or not self.ctl.is_any_connected() or self._mx <= 0:
            return
        target, self._pending = self._pending, None
        self.ctl.set_volume(volume_index(target, self._mx))

    def sync(self, cur, mx):
        self._mx = int(mx)
        # 用户还在滚轮 / 拖滑杆时，稍早那次下发的回读值会把数值拽回去，这里直接忽略
        if time.time() - self._last_input < 0.35:
            return
        pct = volume_percent(cur, mx)
        self._syncing = True
        try:
            self.slider.setRange(0, 100)
            self.slider.setValue(pct)
        finally:
            self._syncing = False
        self.valueLabel.setText(f"{pct}%")
        self.maxLabel.setText(f"档位 {cur}/{mx}")

    def set_available(self, ok):
        self.slider.setEnabled(ok)
        self.muteBtn.setEnabled(ok)
        # 「重新读取」只有 adb 有回读接口。只连屏幕时档位是手机主动推上来的
        # （状态帧），没有"向固件要一次"的通道，按了也只会报未连接。
        from ..bus import CONNECTED
        self.syncBtn.setEnabled(bool(ok and CONNECTED["ok"]))
        if not ok:
            self._pending = None
            self.valueLabel.setText("--")
            self.maxLabel.setText("")


# ---------------------------------------------------------------------------
# 神秘小零食：汽水音乐自动看广告
# ---------------------------------------------------------------------------
# 入口在「运行日志」上面（main_window.py 的导航顺序）；页面本身只管展示与转发
# 操作，真正跑自动化的线程在 app/qishui.py 里，结果经 log_q 轮询回 UI。
QISHUI_COLOR_RUNNING = "#c8a400"
QISHUI_COLOR_IDLE = "#8a8a8a"


class QishuiPage(BasePage):
    def __init__(self, ctl, parent=None):
        super().__init__("神秘小零食", parent)
        self.ctl = ctl
        self._was_running = False
        self._state_handled = True

        card = SectionCard("自动看广告", _ICON_CAFE)

        statusRow = QHBoxLayout()
        statusRow.setSpacing(8)
        self.dot = Dot(QISHUI_COLOR_IDLE, 12)
        self.statusLabel = BodyLabel("未运行", card)
        statusRow.addWidget(self.dot)
        statusRow.addWidget(self.statusLabel)
        statusRow.addStretch(1)
        card.vBoxLayout.addLayout(statusRow)

        btnRow = QHBoxLayout()
        btnRow.setSpacing(12)
        self.startBtn = PrimaryPushButton(FluentIcon.PLAY, "开始运行", card)
        self.startBtn.clicked.connect(self.on_toggle)
        self.stopBtn = PushButton(FluentIcon.PAUSE, "停止", card)
        self.stopBtn.clicked.connect(self.on_stop)
        self.stopBtn.setEnabled(False)
        btnRow.addWidget(self.startBtn)
        btnRow.addWidget(self.stopBtn)
        btnRow.addStretch(1)
        card.vBoxLayout.addLayout(btnRow)

        optRow = QHBoxLayout()
        optRow.setSpacing(24)
        self.muteSwitch = SwitchButton(card)
        self.muteSwitch.setOnText("开")
        self.muteSwitch.setOffText("关")
        self.muteSwitch.setChecked(True)
        self.muteSwitch.setToolTip("运行期间将手机媒体音量静音，停止或退出时自动恢复")
        optRow.addWidget(BodyLabel("静音", card))
        optRow.addWidget(self.muteSwitch)
        self.skipSwitch = SwitchButton(card)
        self.skipSwitch.setOnText("开")
        self.skipSwitch.setOffText("关")
        self.skipSwitch.setChecked(True)
        self.skipSwitch.setToolTip("广告允许跳过时自动点「跳过」；提前跳过可能拿不到奖励，可在此关闭")
        optRow.addWidget(BodyLabel("自动跳过", card))
        optRow.addWidget(self.skipSwitch)
        optRow.addStretch(1)
        card.vBoxLayout.addLayout(optRow)

        speedRow = QHBoxLayout()
        speedRow.addWidget(BodyLabel("识别速度", card))
        speedRow.addWidget(CaptionLabel("慢", card))
        self.speedSlider = WheelSlider(Qt.Horizontal, 1, card)
        self.speedSlider.setAccessibleName("识别速度")
        self.speedSlider.setRange(1, len(qishui.SPEED_PROFILES))
        self.speedSlider.setValue(qishui.speed_level())
        self.speedSlider.wheelStepped.connect(
            lambda step: self.speedSlider.setValue(self.speedSlider.value() + step))
        speedRow.addWidget(self.speedSlider, 1)
        speedRow.addWidget(CaptionLabel("快", card))
        self.speedLabel = CaptionLabel("", card)
        speedRow.addWidget(self.speedLabel)
        card.vBoxLayout.addLayout(speedRow)
        self._show_speed(self.speedSlider.value())
        self.speedSlider.valueChanged.connect(self._change_speed)
        card.vBoxLayout.addWidget(hint(
            "5 档为默认。7–9 档并行取图、缩短点击冷却，不保存调试图。小字漏识别或误点时请降档。", card))

        card.vBoxLayout.addWidget(hint(
            "纯 UI 自动化：adb 截图 + OCR 识别汽水音乐看广告页上的按钮，"
            "只点击界面上真实存在的「领取奖励 / 继续观看 / 领取成功 / 跳过」，"
            "不修改 App、不伪造观看进度、不加速播放。"
            "运行前保持手机亮屏并停在看广告页面；需开启 USB 调试，本机已安装 OCR 依赖。"
            "OCR 引擎首次启动需加载模型，会比后续稍慢。", card))
        self.vBoxLayout.addWidget(card)

        # 实时日志：只保留最近若干行，避免无限增长
        logCard = SectionCard("运行输出", FluentIcon.DOCUMENT)
        self.logEdit = TextEdit(logCard)
        self.logEdit.setReadOnly(True)
        self.logEdit.setMinimumHeight(220)
        self.logEdit.setPlaceholderText("运行时的识别与点击记录会显示在这里。")
        logCard.vBoxLayout.addWidget(self.logEdit)
        self.vBoxLayout.addWidget(logCard, 1)

        # 构造时若后台线程已在跑（极少见），状态灯直接亮起
        self._was_running = qishui.is_running()
        self._set_controls(self._was_running)

    def _show_speed(self, level):
        delay, width = qishui.SPEED_PROFILES[level - 1]
        if level in qishui.DET_LIMITS:
            mode = {7: '快速', 8: '极速', 9: '极限'}[level]
            self.speedLabel.setText(f"{level} 档 · {mode} · 检测长边 {qishui.DET_LIMITS[level]} px")
        else:
            self.speedLabel.setText(f"{level} 档 · 等待 {delay} ms · ≤{width} px")

    def _change_speed(self, level):
        cfg['qishui_speed'] = level
        self._show_speed(level)
        save_config()

    def on_toggle(self):
        if qishui.is_running():
            self.on_stop()
            return
        self._start()

    def _start(self):
        self.logEdit.clear()
        # 清掉上一轮可能残留的状态事件，避免旧提示串到新一轮
        while True:
            try:
                log_q.get_nowait()
            except Exception:
                break
        self._was_running = True
        self._state_handled = False
        self._set_controls(running=True)
        started = qishui.start({"mute": self.muteSwitch.isChecked(),
                                "skip": self.skipSwitch.isChecked()},
                               self._on_event)
        if not started:
            self._set_controls(running=False)

    def on_stop(self):
        if not qishui.is_running():
            self._set_controls(running=False)
            return
        self.statusLabel.setText("正在停止…")
        self.dot.setColor(QISHUI_COLOR_RUNNING)
        qishui.stop()

    def _set_controls(self, running):
        self.startBtn.setEnabled(not running)
        self.stopBtn.setEnabled(running)
        self.startBtn.setText("开始运行")
        self.statusLabel.setText("运行中…" if running else "未运行")
        self.dot.setColor(QISHUI_COLOR_RUNNING if running else QISHUI_COLOR_IDLE)
        self.muteSwitch.setEnabled(not running)
        self.skipSwitch.setEnabled(not running)

    def _on_event(self, evt):
        """后台线程回调：只往总线里放，不碰 Qt 控件。"""
        log_q.put(evt)

    MAX_LOG_LINES = 600   # 只保留最近若干行，长时间运行也不会让文本框无限膨胀

    def append(self, text):
        self.logEdit.append(text)
        doc = self.logEdit.document()
        over = doc.blockCount() - self.MAX_LOG_LINES
        if over > 0:
            cursor = self.logEdit.textCursor()
            cursor.movePosition(QTextCursor.Start)
            cursor.movePosition(QTextCursor.NextBlock, QTextCursor.KeepAnchor, over)
            cursor.removeSelectedText()
        # 自动滚到最新一行
        bar = self.logEdit.verticalScrollBar()
        bar.setValue(bar.maximum())

    def poll(self):
        """由主窗口定时器调用：排空事件队列并刷新界面。"""
        events = []
        while True:
            try:
                events.append(log_q.get_nowait())
            except Exception:
                break
        # 线程可能已经自己结束（无设备 / 被拦截 / 异常），先看线程真实状态；
        # 这样状态事件与兜底只生效一次，不会把「已停止」之类的提示冲掉。
        alive = qishui.is_running()
        if not alive and self._was_running:
            self._was_running = False
            self._state_handled = False
        for evt in events:
            kind = evt[0] if evt else ""
            if kind == "log":
                self.append(self._stamp(evt[1]))
            elif kind == "state":
                self._apply_state(evt[1], evt[2])
                self._state_handled = True
        if not alive and not self._state_handled:
            self._state_handled = True
            self._apply_state(False)

    @staticmethod
    def _stamp(text):
        return f"[{time.strftime('%H:%M:%S')}] {text}"

    def _apply_state(self, running, text=None):
        self._set_controls(running)
        if text:
            self.statusLabel.setText(text)
            # 结束后状态色回到灰
            if not running:
                self.dot.setColor(QISHUI_COLOR_IDLE)


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class LogPage(BasePage):
    def __init__(self, ctl, parent=None):
        super().__init__("运行日志", parent)
        self.ctl = ctl

        card = SectionCard("日志与错误信息", FluentIcon.DOCUMENT)
        self.edit = TextEdit(card)
        self.edit.setReadOnly(True)
        self.edit.setMinimumHeight(360)
        self.edit.setPlaceholderText("运行信息会显示在这里，可直接选中复制。")
        card.vBoxLayout.addWidget(self.edit)

        row = QHBoxLayout()
        row.setSpacing(12)
        self.copyBtn = PrimaryPushButton(FluentIcon.COPY, "复制全部", card)
        self.copyBtn.clicked.connect(self.copy_all)
        self.clearBtn = PushButton(FluentIcon.BROOM, "清空", card)
        self.clearBtn.clicked.connect(self.edit.clear)
        row.addWidget(self.copyBtn)
        row.addWidget(self.clearBtn)
        row.addStretch(1)
        card.vBoxLayout.addLayout(row)
        self.vBoxLayout.addWidget(card)
        self.vBoxLayout.addStretch(1)

    def append(self, text):
        self.edit.append(text)

    def copy_all(self):
        from PyQt5.QtWidgets import QApplication
        QApplication.clipboard().setText(self.edit.toPlainText())
        self.ctl.toast("已复制", "日志内容已复制到剪贴板", success=True)


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------
class SettingsPage(BasePage):
    def __init__(self, ctl, parent=None):
        super().__init__("设置", parent)
        self.ctl = ctl

        group = SettingCardGroup("通用", self.view)
        self.themeCard = OptionCard(
            FluentIcon.BRUSH, "界面主题", "跟随系统 / 浅色 / 深色",
            [("跟随系统", "auto"), ("浅色", "light"), ("深色", "dark")],
            self.ctl.cfg.get("theme", "auto"), group)
        self.themeCard.optionChanged.connect(self.ctl.set_theme)
        group.addSettingCard(self.themeCard)

        self.topCard = SwitchSettingCard(
            FluentIcon.BACKGROUND_FILL, "窗口置顶",
            "小窗口时压在其它程序上面；最大化后自动取消，方便 Alt+Tab 切走",
            parent=group)
        self.topCard.setChecked(bool(self.ctl.cfg.get("topmost", False)))
        self.topCard.checkedChanged.connect(self.ctl.set_topmost)
        group.addSettingCard(self.topCard)
        self.reconnectCard = SwitchSettingCard(
            _ICON_BLUETOOTH, "ESP32 掉线自动重连",
            "意外掉线后自动扫描原设备；手动断开不会重连", parent=group)
        self.reconnectCard.setChecked(bool(self.ctl.cfg.get("ble_auto_reconnect", True)))
        self.reconnectCard.checkedChanged.connect(self.ctl.set_ble_auto_reconnect)
        group.addSettingCard(self.reconnectCard)
        self.vBoxLayout.addWidget(group)

        hookGroup = SettingCardGroup("输入处理", self.view)
        self.swallowBoundCard = SwitchSettingCard(
            FluentIcon.SPEED_MEDIUM, "拦截已绑定的鼠标按键",
            "避免浏览器把侧键当成后退/前进", parent=hookGroup)
        self.swallowBoundCard.setChecked(bool(self.ctl.cfg.get("swallow_bound", False)))
        self.swallowBoundCard.checkedChanged.connect(
            lambda v: self.ctl.set_option("swallow_bound", v))
        hookGroup.addSettingCard(self.swallowBoundCard)

        self.swallowMediaCard = SwitchSettingCard(
            FluentIcon.HEADPHONE, "拦截媒体键",
            "独占媒体键，避免其它音乐软件同时响应", parent=hookGroup)
        self.swallowMediaCard.setChecked(bool(self.ctl.cfg.get("swallow_media_keys", False)))
        self.swallowMediaCard.checkedChanged.connect(
            lambda v: self.ctl.set_option("swallow_media_keys", v))
        hookGroup.addSettingCard(self.swallowMediaCard)
        self.vBoxLayout.addWidget(hookGroup)

        adbGroup = SettingCardGroup("高级", self.view)
        adbCard = SettingCard(FluentIcon.DEVELOPER_TOOLS, "adb 路径",
                              "留空则自动查找 Android SDK 中的 adb.exe", adbGroup)
        self.adbEdit = LineEdit(adbCard)
        self.adbEdit.setPlaceholderText("例如 C:\\platform-tools\\adb.exe")
        self.adbEdit.setText(self.ctl.cfg.get("adb_path", ""))
        self.adbEdit.setMinimumWidth(240)
        browseBtn = PushButton(FluentIcon.FOLDER, "浏览", adbCard)
        browseBtn.clicked.connect(self.browse_adb)
        saveBtn = PushButton(FluentIcon.SAVE, "保存", adbCard)
        saveBtn.clicked.connect(self.save_adb)
        adbCard.hBoxLayout.addWidget(self.adbEdit, 0, Qt.AlignRight)
        adbCard.hBoxLayout.addWidget(browseBtn, 0, Qt.AlignRight)
        adbCard.hBoxLayout.addWidget(saveBtn, 0, Qt.AlignRight)
        adbCard.hBoxLayout.addSpacing(16)
        self.adbCard = adbCard
        adbGroup.addSettingCard(adbCard)
        self.vBoxLayout.addWidget(adbGroup)

        aboutCard = SectionCard("关于", FluentIcon.INFO)
        self.bindNote = BodyLabel("", aboutCard)
        aboutCard.vBoxLayout.addWidget(self.bindNote)
        aboutCard.vBoxLayout.addWidget(hint(
            "手机音乐控制 — PyQt-Fluent-Widgets 界面版本。鼠标/键盘切歌绑定与系统媒体键通道"
            "可同时生效，音量与播放控制均通过 adb 下发。", aboutCard))
        self.vBoxLayout.addWidget(aboutCard)
        self.vBoxLayout.addStretch(1)
        self.update_bindings()

    def update_bindings(self):
        """刷新「切歌按键」说明（绑定变化后由主窗口调用）。"""
        prev = binding_display(self.ctl.cfg.get("prev_button"))
        nxt = binding_display(self.ctl.cfg.get("next_button"))
        self.bindNote.setText(f"切歌按键：上一曲 = {prev}，下一曲 = {nxt}")

    def browse_adb(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 adb.exe", "", "adb (adb.exe);;所有文件 (*)")
        if path:
            self.adbEdit.setText(path)

    def save_adb(self):
        self.ctl.set_option("adb_path", self.adbEdit.text().strip())
        self.ctl.toast("已保存", "adb 路径已更新", success=True)

