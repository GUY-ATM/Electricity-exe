# -*- coding: utf-8 -*-
"""后台命令线程：所有 adb 调用都在这里串行执行，避免阻塞 UI。"""

import threading
import time

from . import adb, ble
from .bus import cmd_q, result_q, CONNECTED, BLE_CONNECTED
from .config import cfg, save_config

# adb 媒体键码 -> BLE 下行 opcode（切歌/播放暂停/停止）。
# 音量加减在 BLE 侧只能相对调节（手机不上报"命令生效后的档位"都由状态帧补），
# 所以单独处理，不在此表。静音也不再走键码：BLE 有 0x08 绝对静音帧。
_ADB_CODE_TO_BLE_OP = {
    "87": ble.OP_NEXT,        # 下一曲
    "88": ble.OP_PREV,        # 上一曲
    "85": ble.OP_PLAY_PAUSE,  # 播放/暂停
    "86": ble.OP_STOP,        # 停止
}

# BLE 侧"上一次已知音量档位"的兜底缓存。
# 2026-11-21 起优先用手机上报的真实值（见 _current_vol），这里只在
# "刚连上、状态帧还没来"的那一两秒里顶一下。
_ble_vol_last = [0]
# 上一次由**本地命令**改动档位的时刻：状态帧有 0.3~1 秒的滞后，
# 刚发完命令就按状态帧重算相对步数会把同一段位移算两遍（越拖越远）。
_ble_vol_sent_at = [0.0]

# 自动发现窗口：ESP32 的广播间隔约 100ms，6 秒足够扫到。
# 太长用户点一次要干等，太短偶尔会漏扫（尤其蓝牙刚被系统重置时）。
_BLE_SCAN_SECONDS = 6.0


def _current_vol():
    """当前媒体音量档位：优先手机上报的真实值，没有再退回上一次推算值。

    手机在状态帧里带 `vol` / `vmax`（档位 + 上限），ESP 原样转给电脑。
    有了它，"拖滑杆到 60%" 就能算成 `target - 真实档位` 的相对步数，
    不再依赖那个从上电就漂的本地计数器。

    例外：**本地刚发过命令的 1.5 秒内不用状态帧** —— 那几帧反映的是
    "命令生效之前"的档位，拿它算增量会把已经发出去的步数再发一遍。
    """
    st = ble.state()
    vol = st.get("vol")
    vmax = st.get("vmax")
    fresh = (time.time() - _ble_vol_sent_at[0]) > 1.5
    if (fresh and isinstance(vol, int) and isinstance(vmax, int)
            and vmax > 0 and 0 <= vol <= vmax):
        _ble_vol_last[0] = vol
        return vol
    return _ble_vol_last[0]


def _ble_volume_step(delta):
    """BLE 相对调音量：delta>0 发音量+、delta<0 发音量-，每格一次。

    BLE 只有相对指令，没有绝对档位；连续多格拆成多次 opcode 下发。
    """
    op = ble.OP_VOLUME_UP if delta > 0 else ble.OP_VOLUME_DOWN
    n = min(abs(int(delta)), 10)  # 单次最多 10 步，防止误触狂发
    if n == 0:
        return True, "音量未变化"
    ok = True
    last_out = ""
    for _ in range(n):
        ok, last_out = ble.send(op)
        if not ok:
            break
        _ble_vol_last[0] = max(0, _ble_vol_last[0] + (1 if delta > 0 else -1))
        _ble_vol_sent_at[0] = time.time()
    return ok, (f"音量{'增' if op == ble.OP_VOLUME_UP else '减'} {n} 步" if ok
                else f"BLE 下发失败：{last_out}")


def _ble_discover(saved, progress, *, only_saved=False):
    """扫描附近的 ESP32，优先选上一次连过的那台。

    返回 ({name, address}, "") 或 (None, 失败原因)。
    """
    progress("正在扫描附近的 ESP32…")
    try:
        devices = ble.scan(timeout=_BLE_SCAN_SECONDS)
    except Exception as e:
        return None, f"扫描失败：{e}"
    if not devices:
        return None, "附近没有发现 XiaoE，请确认屏幕已上电"
    low = (saved or "").lower()
    pick = next((d for d in devices if d["address"].lower() == low), None)
    if pick is None and only_saved:
        return None, "未发现刚断开的 XiaoE"
    return pick or devices[0], ""


def _ble_auto_connect(progress):
    """点一下就完成：直连上次的地址 → 失败再扫描 → 连扫到的那台。

    为什么不总是先扫描：bleak 支持按地址直连，1~2 秒就能连上，比"扫 6 秒
    再连"快得多，而这块屏幕的位置是固定的。扫描只在第一次用、换了主板、
    或系统把地址随机化之后才真正发生。

    返回 (ok, 说明/失败原因, 地址)。
    """
    saved = (cfg.get("ble_device") or "").strip()
    if saved:
        progress("正在连接上次的设备…")
        ok, _out = ble.connect(saved, timeout=25.0)
        if ok:
            return True, saved, saved
    pick, err = _ble_discover(saved, progress)
    if pick is None:
        return False, err, ""
    label = pick.get("name") or pick["address"]
    progress(f"正在连接 {label}…")
    ok, out = ble.connect(pick["address"], timeout=25.0)
    if not ok:
        return False, out or "连接失败", ""
    return True, label, pick["address"]


def _ble_reconnect(progress, cancelled):
    """先扫描，并且只尝试恢复刚才掉线的设备，不误连到另一台 XiaoE。"""
    if cancelled.is_set():
        return False, "已停止自动重连", ""
    saved = (cfg.get("ble_device") or "").strip()
    pick, err = _ble_discover(saved, progress, only_saved=True)
    if cancelled.is_set():
        return False, "已停止自动重连", ""
    if pick is None:
        return False, err, ""
    label = pick.get("name") or pick["address"]
    progress(f"正在重新连接 {label}…")
    ok, out = ble.connect(pick["address"], timeout=25.0)
    if cancelled.is_set():
        if ok:
            ble.disconnect()
        return False, "已停止自动重连", ""
    if not ok or not ble.is_connected():
        return False, out or "重连后链路已断开", ""
    return True, label, pick["address"]


def worker_loop():
    pending = None  # 被本轮挤出来、留到下一轮处理的命令
    while True:
        item = pending if pending is not None else cmd_q.get()
        pending = None
        if item is None:
            break
        kind = item[0]
        if kind == "keyevent":
            _, code, label = item
            # BLE 模式优先：切歌/播放暂停/停止直接走 ESP32（复用同一套热键）
            if BLE_CONNECTED["ok"] and code in _ADB_CODE_TO_BLE_OP:
                op = _ADB_CODE_TO_BLE_OP[code]
                ok, out = ble.send(op)
                result_q.put((label, ok, out if ok else f"BLE 下发失败：{out}"))
                continue
            if not CONNECTED["ok"]:
                result_q.put((label, False, "未连接设备，请先点击「连接」"))
                continue
            ok, out = adb.send_keyevent(code)
            result_q.put((label, ok, out))
        elif kind == "volume_get":
            v, out = adb.read_volume()
            if v is None:
                result_q.put(("音量同步", False, out))
            else:
                result_q.put(("音量同步", True, f"{v[0]},{v[1]}"))
        elif kind == "volume_set":
            _, target = item
            # 连续滚轮会排下一串音量命令，只保留最新的目标值，避免越调越落后
            while True:
                try:
                    nxt = cmd_q.get_nowait()
                except Exception:
                    break
                if nxt[0] == "volume_set":
                    target = nxt[1]
                else:
                    pending = nxt
                    break
            # BLE 模式：手机上报过绝对档位，把绝对目标换算成相对步进
            if BLE_CONNECTED["ok"]:
                delta = int(target) - _current_vol()
                if delta:
                    ok, out = _ble_volume_step(delta)
                else:
                    ok, out = True, "音量未变化"
                result_q.put(("音量", ok, out))
                continue
            if not CONNECTED["ok"]:
                result_q.put(("音量", False, "未连接设备，请先点击「连接」"))
                continue
            ok, out = adb.set_volume_absolute(target)
            result_q.put(("音量", ok, out))
        elif kind == "volume_step":
            _, delta = item
            if BLE_CONNECTED["ok"]:
                ok, out = _ble_volume_step(int(delta))
                result_q.put(("音量", ok, out))
            else:
                # adb 模式：退化为 adj-volume 相对调节
                if not CONNECTED["ok"]:
                    result_q.put(("音量", False, "未连接设备，请先点击「连接」"))
                    continue
                ok, out = adb.adjust_volume_relative(int(delta))
                result_q.put(("音量", ok, out))
        elif kind == "mute":
            # 绝对静音：BLE 走 0x08 帧（第三字节 = 目标状态），adb 走键码。
            # 以前这里统一发 keyevent，仅连 ESP32 时 164 不在映射表里，
            # 于是会报"未连接设备" —— 托盘的「静音」菜单因此一直是坏的。
            _, on = item
            on = bool(on)
            label = "静音" if on else "取消静音"
            if BLE_CONNECTED["ok"]:
                ok, out = ble.send(ble.OP_MUTE, bytes([1 if on else 0]))
                result_q.put((label, ok, out))
            elif CONNECTED["ok"]:
                ok, out = adb.send_keyevent("164" if on else "163")
                result_q.put((label, ok, out))
            else:
                result_q.put((label, False, "未连接设备，请先点击「连接」"))
        elif kind == "connect":
            _, addr = item
            ok, out = adb.connect_device(addr)
            CONNECTED["ok"] = ok
            cfg["device"] = addr.strip()
            save_config()
            result_q.put(("连接设备", ok, out))
        elif kind == "disconnect":
            CONNECTED["ok"] = False
            result_q.put(("断开设备", True, "已断开（未连接状态，操作已冻结）"))
        elif kind == "devices":
            ok, out = adb.list_devices()
            result_q.put(("检测设备", ok, out))
        # ---- BLE（ESP32 直连）----
        elif kind in ("ble_auto_connect", "ble_reconnect"):
            # 扫描 + 选中 + 连接全在这一条命令里完成；中间步骤通过
            # result_q 的 "BLE进度" 推回去，用户能看到它在动。
            def progress(text):
                result_q.put(("BLE进度", True, text))

            reconnect = kind == "ble_reconnect"
            if reconnect:
                ok, out, addr = _ble_reconnect(progress, item[1])
            else:
                ok, out, addr = _ble_auto_connect(progress)
            BLE_CONNECTED["ok"] = ok
            _ble_vol_last[0] = 0  # 换设备后重置音量基准，避免 delta 算错
            if ok and not reconnect:
                cfg["ble_device"] = addr.strip()
                save_config()
            result_q.put(("BLE重连" if reconnect else "BLE连接", ok, out))
        elif kind == "ble_disconnect":
            ble.disconnect()
            BLE_CONNECTED["ok"] = False
            result_q.put(("BLE断开", True, "已断开 ESP32"))
        elif kind == "ble_cmd":
            _, opcode = item
            if not BLE_CONNECTED["ok"]:
                result_q.put((f"BLE {ble.OP_LABELS.get(opcode, opcode)}", False, "ESP32 未连接"))
                continue
            ok, out = ble.send(opcode)
            result_q.put((f"BLE {ble.OP_LABELS.get(opcode, opcode)}", ok, out))


def start_worker():
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    return t
