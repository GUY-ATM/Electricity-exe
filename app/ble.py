# -*- coding: utf-8 -*-
"""BLE 媒体控制：电脑直连 ESP32 的 FFF0 媒体中继服务，下发切歌/音量命令并读回状态。

与 adb 通道完全独立：adb 控制的是"电脑连着手机"的场景，这里控制的是
"ESP32 作为 BLE Peripheral 转发器"的场景。

协议（与固件 src/media_relay.h、App MediaGatt.kt / MediaProtocol.kt 一致）：
  服务  FFF0
  命令  FFF1（WRITE，电脑 -> ESP -> 手机）
  状态  FFF4（NOTIFY，手机 -> ESP -> 电脑，纯 JSON 无 opcode）
  帧    CMD = [opcode, seq] 或 [opcode, seq, 载荷...]，seq 固定填 0。
  opcode: 0x01 播放/暂停  0x02 下一曲  0x03 上一曲
          0x04 音量+      0x05 音量-   0x06 停止
          0x08 绝对静音（第三字节 1=静音 0=取消）
          0x10 请求状态（ESP 转发给手机，手机立刻回一帧新鲜状态）

**为什么必须订阅 FFF4**：手机的绝对音量（`vol` / `vmax`）只在这条状态 JSON 里，
ESP 收到后原样转给订阅了的电脑。2026-11-21 之前这里只写 CMD、从不订阅，
于是"当前音量"除了 adb 别无来源 —— 只连屏幕时界面只能显示"--%"。

实现用 bleak（Windows 上走 WinRT 后端），异步运行在独立线程的事件循环里，
与 Qt 主线程、adb worker 线程互不干扰。
"""

import asyncio
import json
import threading

import bleak

# 媒体中继服务的 GATT UUID（16-bit 短 UUID）
SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
CHAR_CMD_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
CHAR_STATE_UUID = "0000fff4-0000-1000-8000-00805f9b34fb"

# 下行命令 opcode（与 App MediaProtocol.OP_* 一致）
OP_PLAY_PAUSE = 0x01
OP_NEXT = 0x02
OP_PREV = 0x03
OP_VOLUME_UP = 0x04
OP_VOLUME_DOWN = 0x05
OP_STOP = 0x06
OP_MUTE = 0x08
OP_REQUEST_STATE = 0x10

# 按固件广播名匹配，允许设备名带后缀。
NAME_FILTER = "XiaoE"

# 给 opcode 起中文名，供日志/界面显示
OP_LABELS = {
    OP_PLAY_PAUSE: "播放/暂停",
    OP_NEXT: "下一曲",
    OP_PREV: "上一曲",
    OP_VOLUME_UP: "音量+",
    OP_VOLUME_DOWN: "音量-",
    OP_STOP: "停止",
    OP_MUTE: "静音",
    OP_REQUEST_STATE: "请求状态",
}


class BleController:
    """封装 bleak 客户端：扫描、连接、写命令。线程安全，供 UI / 钩子调用。"""

    def __init__(self):
        self._loop = None
        self._thread = None
        self._client = None  # bleak.BleakClient
        self._cmd_char = None
        self._state_char = None
        self._lock = threading.Lock()
        self.connected = False
        # 最近一帧状态（手机上报的原始 JSON 字典）与"收到过几帧"的版本号。
        # 版本号是给主线程用的：它每秒查一次，变了才去解析/刷界面，
        # 避免把每 1~3 秒一帧的 JSON 反复塞进 UI 队列。
        self._state = {}
        self._state_ver = 0
        self._state_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self):
        """启动独立事件循环线程。幂等。"""
        with self._lock:
            if self._thread is not None:
                return
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._run_loop, name="ble-loop", daemon=True)
            self._thread.start()

    def stop(self):
        """停止并断开。"""
        if self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._disconnect(), self._loop)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._thread = None
        self._loop = None

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coro, timeout=30.0):
        """在 BLE 线程里跑一个协程并同步等待结果；未启动时直接返回 None。"""
        if self._loop is None or self._thread is None:
            return None
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------
    async def _scan(self, timeout=8.0):
        devices = await bleak.BleakScanner.discover(
            timeout=timeout, return_adv=True)
        out = []
        for dev, adv in devices.values():
            name = adv.local_name or dev.name or ""
            if name.casefold().startswith(NAME_FILTER.casefold()):
                out.append({"name": name, "address": dev.address})
        return out

    def scan(self, timeout=8.0):
        """同步扫描，返回 [{name, address}, ...]（只含广播名以XiaoE开头的设备）。"""
        self.start()
        res = self._run(self._scan(timeout))
        return res if res is not None else []

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    async def _connect(self, address):
        # disconnected_callback：ESP32 掉电/走远时 bleak 会主动回调，
        # 见 _on_disconnected —— 没有它 connected 会永远停在 True，
        # 托盘和界面就会一直显示"已连接"，可热键发出去全是失败。
        client = bleak.BleakClient(address, timeout=15.0,
                                   disconnected_callback=self._on_disconnected)
        await client.connect()
        # 找到 CMD / STATE 两个特征
        cmd_ch = None
        state_ch = None
        for svc in client.services:
            if svc.uuid.lower() == SERVICE_UUID:
                for ch in svc.characteristics:
                    uid = ch.uuid.lower()
                    if uid == CHAR_CMD_UUID:
                        cmd_ch = ch
                    elif uid == CHAR_STATE_UUID:
                        state_ch = ch
        if cmd_ch is None:
            # 没找到目标服务/特征：断开并报错
            await client.disconnect()
            return False, "未在设备上找到媒体中继服务(FFF0/FFF1)"

        self._client = client
        self._cmd_char = cmd_ch
        self._state_char = state_ch
        self.connected = True

        # 订阅状态：ESP 在订阅成功的瞬间就会把缓存的那一帧推上来，
        # 不订的话"绝对音量"永远是空的（notify 没有订阅者会被协议栈直接丢弃）。
        if state_ch is not None:
            try:
                await client.start_notify(state_ch, self._on_state)
            except Exception as e:
                return True, f"已连接，但状态订阅失败：{e}"
        # 再要一帧**新鲜**的：缓存那帧可能是几分钟前的（ESP 只保存最后一帧）。
        # 0x10 由 ESP 转发给手机，手机收到立刻 report 一次。
        try:
            await client.write_gatt_char(cmd_ch, bytes([OP_REQUEST_STATE, 0x00]),
                                         response=True)
        except Exception:
            pass
        return True, ""

    def _on_state(self, _char, data):
        """FFF4 通知：手机 → ESP32 → 电脑的整帧 JSON（无 opcode）。

        跑在 bleak 的事件循环线程里，**只解析、只存值**，绝不碰 Qt ——
        主线程靠 [state_version] 发现变化后再统一更新界面，
        和 connected 标志位的处理方式保持一致。
        """
        try:
            text = bytes(data).decode("utf-8", "ignore").strip("\x00").strip()
            obj = json.loads(text)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        with self._state_lock:
            self._state = obj
            self._state_ver += 1

    def state(self):
        """最近一帧状态的副本（没有则为空字典）。"""
        with self._state_lock:
            return dict(self._state)

    def state_version(self):
        """收到过多少帧；主线程拿它判断"有没有新状态"，比分发队列便宜。"""
        with self._state_lock:
            return self._state_ver

    def mtu_size(self):
        """协商到的 MTU（拿不到返回 0）。

        状态帧是 150~200 字节的单包 notify，**固件会在 len > MTU-3 时直接不发**。
        Windows 通常会自动协商到 247 以上，但个别适配器只有 23 —— 那种情况下
        界面会一直是"--%"，这条读数就是最直接的证据。
        """
        try:
            if self._client is not None:
                return int(self._client.mtu_size)
        except Exception:
            pass
        return 0

    def _clear_state(self):
        with self._state_lock:
            self._state = {}
            self._state_ver += 1

    def _on_disconnected(self, client):
        """bleak 的断线回调，跑在 BLE 事件循环线程里：**只改标志位**。

        不碰 Qt 控件、不发信号 —— 主线程的 poll 会发现 BLE_CONNECTED 与它
        不一致，再统一走 set_ble_connected()。这样所有 UI 变更仍然只发生在
        主线程，和原来的状态流转方式保持一致。
        """
        if client is not self._client:
            return
        self.connected = False
        self._cmd_char = None
        self._state_char = None
        self._client = None
        self._clear_state()

    def connect(self, address, timeout=20.0):
        """连接指定地址。

        [timeout] 是"等这次连接整段结束"的外层上限，不等于 bleak 自己的
        连接超时（15s）。自动发现流程里可能连着试两次（先试上次的地址、
        再扫一台），外层上限要相应放宽，否则第二次会直接被判"事件循环未就绪"。
        """
        self.start()
        res = self._run(self._connect(address), timeout=timeout)
        return res if res is not None else (False, "BLE 事件循环未就绪")

    async def _disconnect(self):
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
        self._client = None
        self._cmd_char = None
        self._state_char = None
        self.connected = False
        self._clear_state()

    def disconnect(self):
        if self._loop is None:
            return
        # 后台命令线程等断开完成，再处理下一次连接。
        self._run(self._disconnect())

    # ------------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------------
    async def _send(self, opcode, payload=b""):
        if self._client is None or self._cmd_char is None or not self._client.is_connected:
            return False, "BLE 未连接"
        frame = bytes([opcode & 0xFF, 0x00]) + bytes(payload)
        try:
            await self._client.write_gatt_char(self._cmd_char, frame, response=True)
            return True, OP_LABELS.get(opcode, f"0x{opcode:02X}")
        except Exception as e:
            return False, str(e)

    def send(self, opcode, payload=b""):
        """发送一条命令，返回 (ok, msg)。msg 成功时为动作名，失败时为原因。

        [payload] 是 seq 之后的附加字节（目前只有静音用：1=静音、0=取消）。
        """
        res = self._run(self._send(opcode, payload), timeout=10.0)
        return res if res is not None else (False, "BLE 事件循环未就绪")


# ============================================================================
# 模块级接口
#
# 为什么不直接 `ble = BleController()` 导出实例：调用方写的是 `from app import ble`
# 再 `ble.send(...)`，而本模块本身就叫 `app.ble` —— `from app import ble` 拿到的是
# **模块对象**，不是实例，`ble.send` 会直接 AttributeError。把方法导成模块级函数，
# 调用方 `ble.start() / ble.send()` 既走得通，`ble.OP_NEXT` 这些常量也照常可读。
# ============================================================================
_controller = BleController()


def start():
    """启动 BLE 事件循环线程（幂等）。"""
    _controller.start()


def stop():
    """断开并停止 BLE 事件循环线程。"""
    _controller.stop()


def scan(timeout=8.0):
    """扫描附近广播名以XiaoE开头的 ESP32，返回 [{name, address}, ...]。"""
    return _controller.scan(timeout)


def connect(address, timeout=20.0):
    """连接指定地址的 ESP32，返回 (ok, msg)。"""
    return _controller.connect(address, timeout)


def disconnect():
    """断开 ESP32 连接。"""
    _controller.disconnect()


def send(opcode, payload=b""):
    """下发一条命令，返回 (ok, msg)。[payload] 见 BleController.send。"""
    return _controller.send(opcode, payload)


def state():
    """最近一帧手机状态（dict，可能为空）。键：op/seq/st/pos/dur/vol/vmax/flags/title/artist。"""
    return _controller.state()


def state_version():
    """状态帧版本号：变了就说明有新一帧，主线程据此决定要不要刷界面。"""
    return _controller.state_version()


def mtu_size():
    """协商到的 MTU（0 = 未知）。状态帧 150~200 字节，MTU 太小时固件不会发。"""
    return _controller.mtu_size()


def is_connected():
    """BLE 链路当前是否可用。"""
    return _controller.connected

