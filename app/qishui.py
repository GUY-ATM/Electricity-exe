# -*- coding: utf-8 -*-
"""神秘小零食：汽水音乐自动看广告（纯 UI 自动化，adb + OCR）。

逻辑来自独立脚本 qishui_auto.py，改为在程序内以后台线程运行：
  · adb 路径复用设置里的 adb.exe（app.adb.find_adb），同样支持设备地址 -s
  · 所有输出经 emit 回调送回界面日志，不再直接 print
  · 通过 stop_event 随时停止，退出时自动恢复音量

原理：
  主通道 —— adb exec-out screencap + RapidOCR（视频广告是持续渲染的 SurfaceView，
            uiautomator 等不到 idle，所以 OCR 才是主通道）
  可选   —— adb shell uiautomator dump（默认关闭，连续失败会自动关闭）
  附加   —— input keyevent 164 静音（退出恢复）

声明：只点击界面上真实存在的按钮，不修改 App、不伪造广告观看进度、不加速播放。
"""
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime

from . import adb as adb_mod
from .config import app_dir, cfg

# ================== 配置区 ==================
# 领奖目标（按优先级，先点靠前的）
REWARD_TARGETS = ["领取奖励", "继续观看"]
# 关闭类目标：广告结束页右上角的「领取成功 ×」胶囊，点它才会关掉广告、弹出奖励弹窗
CLOSE_TARGETS = ["领取成功", "退出不看了"]
# 跳过目标（仅当广告本身允许跳过时才会出现）
SKIP_TARGETS = ["跳过广告", "跳过", "关闭广告"]
ENABLE_SKIP = True          # 默认勾选：提前点“跳过”视情况可在界面关掉

USE_UIAUTOMATOR = False     # True / False / "auto"。默认关：它看不到弹窗等覆盖层，会抢占 OCR
OCR_SCORE = 0.5             # OCR 置信度下限
FUZZY = True                # 允许轻微识别误差
# 每档为（未命中后等待毫秒，识别宽度上限）；第 5 档保持原行为。
SPEED_PROFILES = ((1200, 720), (800, 720), (500, 720), (250, 720),
                  (100, 720), (50, 720), (0, 720), (0, 672), (0, 608))
# 限制检测网络的长边，文字识别仍使用较清晰的原始裁片。
DET_LIMITS = {7: 1280, 8: 960, 9: 736}
FAST_COOLDOWN = {7: 0.35, 8: 0.15, 9: 0.05}


def speed_level():
    level = cfg.get("qishui_speed", 5)
    return level if type(level) is int and 1 <= level <= len(SPEED_PROFILES) else 5


def speed_profile():
    return SPEED_PROFILES[speed_level() - 1]


CLICK_COOLDOWN = 1.0        # 点击后冷却；同坐标重复点击另有 3s 去重兜底
MUTE_ON_START = True        # 运行期间静音，退出恢复
SAVE_CLICK_DEBUG = True     # 命中时保存标注截图
DUMP_PATH = "/sdcard/qishui_dump.xml"
UIA_TIMEOUT = 4             # uiautomator 单次超时
UIA_MAX_FAIL = 3            # 连续失败几次后自动关闭 uiautomator

# 各目标允许点击的区域（相对屏幕宽高 0~1）
TARGET_ROI = {
    "领取奖励": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "继续观看": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "领取成功": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "退出不看了": {"x": (0.00, 1.00), "y": (0.80, 1.00)},
    "跳过广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "跳过":     {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "关闭广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
}
CENTER_TARGETS = {"领取奖励", "继续观看"}
# ===========================================

INJECT_DENIED = False

INJECT_HELP = (
    "❌【点击被系统拦截】脚本能截图、能识别，但点不动界面\n"
    "   底层报错：SecurityException: Injecting input events requires\n"
    "             ... the INJECT_EVENTS permission\n"
    "   这是小米 / HyperOS（部分 MIUI）的默认限制，开一个开关就好：\n"
    "     设置 → 更多设置 → 开发者选项 → 打开「USB 调试（安全设置）」\n"
    "     （有的版本写作「允许通过 USB 调试模拟输入 / 修改权限」；\n"
    "       开启时需登录小米账号，并等 10 秒倒计时后确认）\n"
    "   开完重新点「开始运行」即可，数据线不用重插。"
)

# 运行期状态（每次启动前由 _reset_state 清空）
click_seq = 0
ocr_engine = None
last_ocr_ts = 0.0
screen_cache = None
muted = False
saved_volume = None
pending_mute = False
uia_ok = None
uia_fails = 0
last_click = {"target": None, "x": -1, "y": -1, "ts": 0.0}

_emit = None
_thread = None
_stop_event = threading.Event()


# ------------------------- 日志 -------------------------
def _log(text):
    cb = _emit
    if cb is not None:
        try:
            cb(("log", str(text)))
            return
        except Exception:
            pass
    try:
        print(text)
    except Exception:
        pass


# ------------------------- 线程管理 -------------------------
def is_running():
    return _thread is not None and _thread.is_alive()


def start(options, emit):
    """启动后台自动化线程。options: {"mute": bool, "skip": bool}。"""
    global _thread, _emit, ENABLE_SKIP, MUTE_ON_START
    if is_running():
        return False
    ENABLE_SKIP = bool(options.get("skip", True))
    MUTE_ON_START = bool(options.get("mute", True))
    _emit = emit
    _stop_event.clear()

    def target():
        task_ok = True
        try:
            _run(_stop_event)
        except Exception as e:  # 任何未预料异常都要把界面状态收回来
            task_ok = False
            _log(f"❌ 运行异常：{e}")
        finally:
            try:
                unmute()
            except Exception:
                pass
            text = "已停止" if _stop_event.is_set() else "运行结束"
            if not task_ok:
                text = "运行异常"
            # 无论正常退出还是异常，都要发一次 state：界面靠它把按钮解锁、
            # 把状态灯收回灰色（异常时若不发，轮询兜底也会补一次，但提示会丢）。
            cb = _emit
            if cb is not None:
                try:
                    cb(("state", False, text))
                except Exception:
                    pass

    _thread = threading.Thread(target=target, daemon=True, name="qishui")
    _thread.start()
    return True


def stop():
    """请求停止；线程会在当前这一轮结束后退出并恢复音量。"""
    _stop_event.set()


def _reset_state():
    global click_seq, ocr_engine, last_ocr_ts, screen_cache, muted
    global saved_volume, pending_mute, uia_ok, uia_fails, last_click, INJECT_DENIED
    click_seq = 0
    last_ocr_ts = 0.0
    screen_cache = None
    muted = False
    saved_volume = None
    pending_mute = False
    uia_ok = None
    uia_fails = 0
    last_click = {"target": None, "x": -1, "y": -1, "ts": 0.0}
    INJECT_DENIED = False


# ------------------------- adb 基础 -------------------------
def _adb_base():
    """adb 可执行文件 + 可选设备序列号（设置里的设备地址）。"""
    base = [adb_mod.find_adb()]
    dev = (cfg.get("device") or "").strip()
    return base, dev


def adb_raw(args, binary=False, timeout=20):
    """执行 adb，返回 (returncode, stdout, stderr)。binary 时 stdout 为 bytes。"""
    base, dev = _adb_base()
    cmd = list(base)
    if args and args[0] != "devices" and dev:
        cmd += ["-s", dev]
    cmd += list(args)
    try:
        r = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = r.stdout if binary else r.stdout.decode("utf-8", "ignore")
        err = r.stderr.decode("utf-8", "ignore")
        return r.returncode, out, err
    except Exception as e:
        return -1, (b"" if binary else ""), str(e)


def adb(args, binary=False, timeout=20):
    """执行 adb 命令，失败/超时返回 None"""
    rc, out, _ = adb_raw(args, binary=binary, timeout=timeout)
    if rc != 0:
        return None
    return out


# ------------------------- 设备连接检查 -------------------------
def list_adb_devices():
    """解析 `adb devices`，返回 ([(序列号, 状态), ...], 错误详情)。
    adb 命令本身执行失败时，第一个返回值为 None。"""
    rc, out, err = adb_raw(["devices"], timeout=15)
    if rc != 0:
        return None, (err or out or "adb 执行失败").strip()
    devices = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices, out


def ensure_device():
    """启动前确认有在线（已授权）的 ADB 设备；没有就给出排查提示并返回 False。"""
    # WiFi 设备（ip:port）先自动 connect 一次，与「连接设备」页的行为保持一致
    addr = (cfg.get("device") or "").strip()
    if ":" in addr:
        adb_raw(["connect", addr], timeout=12)
    devices, detail = list_adb_devices()
    if devices is None:
        _log("❌ 无法执行 adb 命令，脚本不启动")
        _log("   请确认已安装 Android platform-tools，并把 adb 所在目录加入 PATH")
        _log(f"   详情：{detail[:200]}")
        return False

    online = [d for d in devices if d[1] == "device"]
    if online:
        _log(f"✅ ADB 设备已连接：{online[0][0]}")
        if len(online) > 1:
            serials = ", ".join(s for s, _ in online)
            _log(f"⚠️  检测到多台在线设备：{serials}")
            _log("    adb 默认只操作第一台；建议只保留一台，或在「连接设备」页填写设备地址")
        return True

    _log("❌ 未检测到可用的 ADB 设备，脚本不启动")
    if devices:
        states = {s: st for s, st in devices}
        _log(f"   当前 adb devices 可见设备：{', '.join(f'{s}({st})' for s, st in states.items())}")
        if any(st == "unauthorized" for st in states.values()):
            _log("   ▸ 未授权（unauthorized）：解锁手机，在「允许 USB 调试吗？」弹窗里")
            _log("     勾选「一律允许」并点「允许」；没看到弹窗就重新插拔数据线")
        if any(st == "offline" for st in states.values()):
            _log("   ▸ 离线（offline）：重新插拔数据线，或执行 adb kill-server 后重试")
        others = sorted({st for st in states.values() if st not in ("unauthorized", "offline")})
        if others:
            _log(f"   ▸ 设备状态异常：{', '.join(others)}（重启 USB 调试或重新插拔）")
    else:
        _log("   排查步骤：")
        _log("     1. 数据线是否支持数据传输（换线 / 换 USB 口试试）")
        _log("     2. 设置 → 关于手机 → 连点版本号，打开开发者选项")
        _log("     3. 开发者选项 → 打开「USB 调试」，USB 连接方式选「传输文件」")
        _log("     4. 小米 / HyperOS 还需打开「USB 调试（安全设置）」否则点不动界面")
        _log("     5. 插上手机后在手机上点「允许 USB 调试」，执行 adb devices 确认出现 device")
    _log("   处理完成后重新点「开始运行」即可。")
    return False


# ------------------------- 输入注入权限自检 -------------------------
def injection_allowed():
    """发一个无害的 keyevent 0 探针，看系统是否拒绝注入。"""
    rc, out, err = adb_raw(["shell", "input", "keyevent", "0"], timeout=10)
    if rc == 0:
        return True
    text = (out or "") + (err or "")
    if "INJECT_EVENTS" in text or "SecurityException" in text:
        return False
    return True


def screen_size():
    """返回逻辑分辨率 (宽, 高)，取 wm size 最后一个匹配值（Override）。"""
    global screen_cache
    if screen_cache:
        return screen_cache
    out = adb(["shell", "wm", "size"]) or ""
    ms = re.findall(r"(\d+)x(\d+)", out)
    screen_cache = (int(ms[-1][0]), int(ms[-1][1])) if ms else (1080, 2400)
    return screen_cache


def set_screen_size(w, h):
    global screen_cache
    if w and h:
        screen_cache = (int(w), int(h))


# ------------------------- 文字匹配 -------------------------
def normalize_text(s):
    if not s:
        return ""
    s = s.strip().replace(" ", "").replace("\u3000", "")
    s = re.sub(r"[×xX✕✖·•\|丨\[\]【】()（）\d:：，,。.]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•\|丨]+", "", s)
    s = s.replace("领収", "领取").replace("领职", "领取").replace("领敢", "领取")
    s = s.replace("奨", "奖").replace("奬", "奖").replace("勵", "励")
    return s


def text_match(recognized, target):
    a = normalize_text(recognized)
    b = normalize_text(target)
    if not a:
        return False
    if a == b or b in a:
        return True
    # 识别结果比目标短时，只允许 3 字以上的子串（避免“广告”误配“关闭广告”）
    if len(a) >= 3 and a in b:
        return True
    if not FUZZY:
        return False
    hit = sum(1 for ch in b if ch in a)
    return hit >= max(2, len(b) - 1)


def in_roi(cx, cy, sw, sh, target):
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    (x0, x1), (y0, y1) = roi["x"], roi["y"]
    return x0 * sw <= cx <= x1 * sw and y0 * sh <= cy <= y1 * sh


# ------------------------- 通道一：OCR（主） -------------------------
_OCR_ERROR = ""


def ocr_error():
    """最近一次 ocr_available() 失败的原因（空串表示可用）。"""
    return _OCR_ERROR


def ocr_available():
    global _OCR_ERROR
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        _OCR_ERROR = ""
        return True
    except Exception as e:
        # 记住真实原因，供界面对「OCR 不可用」给出可排查的提示；
        # 常见的是 PyQt5 自带旧版 VC 运行库与 onnxruntime 冲突
        # （ImportError: DLL load failed while importing onnxruntime_pybind11_state）。
        _OCR_ERROR = f"{type(e).__name__}: {e}"
        return False


def get_ocr():
    global ocr_engine
    if ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        ocr_engine = RapidOCR()
    return ocr_engine


def screenshot():
    import cv2
    import numpy as np
    if speed_level() == 9 and getattr(_frame, 'jpeg_ok', True):
        data = adb(['exec-out', 'screencap', '-j'], binary=True, timeout=4)
        if data and data.startswith(b'\xff\xd8'):
            try:
                img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            except cv2.error:
                img = None
            if img is not None:
                if not hasattr(_frame, 'jpeg_ok'):
                    _log('极限档：使用 JPEG 取图')
                _frame.jpeg_ok = True
                return img
        _frame.jpeg_ok = False
        _log('极限档：JPEG 取图不可用，已切回 PNG')
    data = adb(["exec-out", "screencap", "-p"], binary=True, timeout=10)
    if not data:
        return None
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    return img


def _capture():
    started = time.perf_counter()
    image = screenshot()
    return started, image, time.perf_counter()


class FramePipeline:
    """最多预取一帧；点击前启动的截图不能用于下一次点击。"""
    def __init__(self):
        from concurrent.futures import ThreadPoolExecutor
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='frame')
        self.pending = None

    def take(self, stop_event):
        fast = speed_level() in DET_LIMITS
        future, self.pending = self.pending, None
        if future is not None:
            frame = future.result()
            if not fast or time.perf_counter() - frame[2] > 0.15:
                frame = None
        else:
            frame = None
        if stop_event.is_set():
            return None
        if frame is None:
            frame = self.pool.submit(_capture).result() if fast else _capture()
        start, image, end = frame
        if image is None or stop_event.is_set():
            return None
        h, w = image.shape[:2]
        set_screen_size(w, h)
        _frame.start, _frame.capture_ms = start, (end - start) * 1000
        _frame.ocr_start = time.perf_counter()
        if fast:
            self.pending = self.pool.submit(_capture)
        return image

    def discard(self):
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None

    def close(self):
        self.discard()
        self.pool.shutdown(wait=True, cancel_futures=True)


def ocr_nodes(screen):
    """返回 [(label, cx, cy, x1, y1, x2, y2), ...]，坐标为原图像素"""
    import cv2
    import numpy as np
    h, w = screen.shape[:2]
    scale = 1.0
    img = screen
    max_width = speed_profile()[1]
    if w > max_width:
        scale = max_width / float(w)
        img = cv2.resize(screen, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    engine = get_ocr()
    resize = engine.text_detector.preprocess_op[0]
    limit = DET_LIMITS.get(speed_level())
    resize.limit_type, resize.limit_side_len = ('max', limit) if limit else ('min', 736)
    result, _ = engine(img, use_cls=False)
    if not result:
        return []
    inv = 1.0 / scale
    items = []
    for row in result:
        if not row or len(row) < 3:
            continue
        box, text, score = row[0], row[1], float(row[2])
        if score < OCR_SCORE:
            continue
        pts = np.array(box, dtype=np.float32)
        cx = float(pts[:, 0].mean()) * inv
        cy = float(pts[:, 1].mean()) * inv
        x1 = int(round(float(pts[:, 0].min()) * inv))
        x2 = int(round(float(pts[:, 0].max()) * inv))
        y1 = int(round(float(pts[:, 1].min()) * inv))
        y2 = int(round(float(pts[:, 1].max()) * inv))
        items.append((str(text), int(round(cx)), int(round(cy)), x1, y1, x2, y2))
    return items


# ------------------------- 通道二：uiautomator（可选） -------------------------
def dump_nodes(timeout=20):
    """返回 [(label, cx, cy, x1, y1, x2, y2), ...]；失败返回 None"""
    adb(["shell", "rm", "-f", DUMP_PATH], timeout=timeout)
    adb(["shell", "uiautomator", "dump", "--compressed", DUMP_PATH], timeout=timeout)
    xml = adb(["shell", "cat", DUMP_PATH], timeout=timeout)
    if not xml or "<hierarchy" not in xml:
        return None
    xml = xml[xml.find("<hierarchy"):]
    end = xml.rfind(">")
    if end > 0:
        xml = xml[: end + 1]
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None

    nodes = []
    for n in root.iter("node"):
        label = (n.get("text") or "").strip() or (n.get("content-desc") or "").strip()
        if not label:
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        nodes.append((label, (x1 + x2) // 2, (y1 + y2) // 2, x1, y1, x2, y2))
    return nodes


def uia_available():
    """启动探测一次；失败则本次会话关闭。"""
    global uia_ok
    if uia_ok is not None:
        return uia_ok
    if USE_UIAUTOMATOR is False:
        uia_ok = False
    elif USE_UIAUTOMATOR is True:
        uia_ok = True
    else:
        _log("· 探测 uiautomator …")
        t = time.time()
        uia_ok = dump_nodes(timeout=UIA_TIMEOUT) is not None
        _log(f"  {'✅ 可用' if uia_ok else '❌ 不可用（等不到 idle），改用 OCR'}"
             f"（{time.time() - t:.1f}s）")
    return uia_ok


# ------------------------- 点击 -------------------------
def save_debug(screen, x, y, target, label):
    if not SAVE_CLICK_DEBUG or screen is None:
        return
    try:
        import cv2
        debug_dir = os.path.join(app_dir(), "debug_clicks")
        os.makedirs(debug_dir, exist_ok=True)
        vis = screen.copy()
        cv2.drawMarker(vis, (x, y), (0, 0, 255), cv2.MARKER_CROSS, 60, 3)
        cv2.circle(vis, (x, y), 28, (0, 0, 255), 3)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", target)
        buf = cv2.imencode(".png", vis)[1]
        # cv2.imwrite 在 Windows 上打不开中文路径，走 imencode + open 写字节
        with open(os.path.join(debug_dir, f"{ts}_{click_seq:04d}_{safe}_{x}_{y}.png"), "wb") as f:
            f.write(buf.tobytes())
    except Exception as e:
        _log(f"  ⚠️  调试图保存失败：{e}")


_frame = threading.local()


def do_click(x, y, target, label, source, screen=None):
    """点击并抑制 3 秒内同一坐标的重复点击。返回 True 表示系统确实接收了这次点击。"""
    global click_seq, INJECT_DENIED
    now = time.time()
    if (target == last_click["target"]
            and abs(x - last_click["x"]) < 20
            and abs(y - last_click["y"]) < 20
            and now - last_click["ts"] < 3.0):
        return False

    click_seq += 1
    last_click.update(target=target, x=x, y=y, ts=now)
    if source == 'ocr' and hasattr(_frame, 'start'):
        elapsed = (time.perf_counter() - _frame.start) * 1000
        source += (f"（取图 {_frame.capture_ms:.0f} ms，OCR {_frame.ocr_ms:.0f} ms，"
                   f"截图开始至发送点击前 {elapsed:.0f} ms）")
    _log(f"  >>> 点击 #{click_seq} [{datetime.now():%H:%M:%S}] "
         f"{target} <- 「{label}」 @({x},{y}) via {source}")

    rc, out, err = adb_raw(["shell", "input", "tap", str(x), str(y)], timeout=15)
    if rc != 0:
        text = ((out or "") + (err or "")).strip()
        if "INJECT_EVENTS" in text or "SecurityException" in text:
            INJECT_DENIED = True
            _log("  ❌ 系统拒绝注入点击（INJECT_EVENTS），这次点击没有生效")
        else:
            _log(f"  ⚠️  adb tap 失败（rc={rc}）：{text[:150]}")
        return False

    if speed_level() not in DET_LIMITS:
        save_debug(screen, x, y, target, label)
    return True


# 「xx秒后 / xx s 后进入直播间 [取消]」：数字 + 秒/s/S + 后，且同段含「进入直播间」
LIVE_ENTER_RE = re.compile(r"\d+\s*[秒sSｓＳ]\s*后")


def try_cancel_live_enter(nodes, source):
    """检测到「4s后进入直播间」这类倒计时时，点「取消」拦下来，避免被自动带进直播间。"""
    if not nodes:
        return False

    def is_countdown(lbl):
        return bool(LIVE_ENTER_RE.search(lbl)) and ("进入直播间" in lbl)

    if not any(is_countdown(n[0]) for n in nodes):
        return False

    for n in nodes:
        if normalize_text(n[0]) == "取消":
            _log(f"  >>> 拦截「进入直播间」，点取消 <- 「{n[0]}」 @({n[1]},{n[2]})")
            do_click(n[1], n[2], "取消", n[0], source)
            return True

    for n in nodes:
        lbl = normalize_text(n[0])
        if "取消" in lbl and len(lbl) <= 12:
            x1, x2 = n[3], n[5]
            tx = int(x2 - (x2 - x1) * 0.12)
            _log(f"  >>> 拦截「进入直播间」，点取消(合并段右侧) <- 「{n[0]}」 @({tx},{n[2]})")
            do_click(tx, n[2], "取消", n[0], source)
            return True

    return False


def match_and_click(nodes, source, screen=None):
    """在节点里找目标并点击。命中返回目标字符串，否则 None"""
    if not nodes:
        return None
    if try_cancel_live_enter(nodes, source):
        return "取消"
    sw, sh = screen_size()
    targets = REWARD_TARGETS + CLOSE_TARGETS + (SKIP_TARGETS if ENABLE_SKIP else [])

    for target in targets:
        cands = []
        for node in nodes:
            label, cx, cy = node[0], node[1], node[2]
            if not text_match(label, target):
                continue
            if not in_roi(cx, cy, sw, sh, target):
                continue
            cands.append(node)
        if not cands:
            continue

        if target in CENTER_TARGETS:
            midx, midy = sw * 0.5, sh * 0.5
            cands.sort(key=lambda c: (c[1] - midx) ** 2 + (c[2] - midy) ** 2)
        else:
            cands.sort(key=lambda c: (-c[1], c[2]))  # 偏右上

        label, cx, cy = cands[0][0], cands[0][1], cands[0][2]
        do_click(cx, cy, target, label, source, screen)
        return target

    return None


# ------------------------- 静音 -------------------------
# 静音只走 input keyevent 164（静音切换），恢复也走 164；
# 不要用 --set 具体数值（改了不生效，还会把音量卡在 0）。
def get_music_volume(retries=3):
    """返回媒体音量索引；读不到返回 None"""
    for _ in range(max(1, retries)):
        out = adb(["shell", "cmd", "media_session", "volume", "--stream", "3", "--get"]) or ""
        m = re.search(r"volume is (\d+)", out)
        if m:
            return int(m.group(1))
        time.sleep(0.2)
    return None


def press_key(code, wait=0.35):
    rc, _, _ = adb_raw(["shell", "input", "keyevent", str(code)], timeout=10)
    time.sleep(wait)
    return rc == 0


def toggle_mute():
    # KEYCODE_VOLUME_MUTE：在「原音量」和 0 之间切换
    return press_key(164)


def mute_now(verbose=True):
    """把媒体音量压到 0；成功返回 True，并把静音前音量记进 saved_volume"""
    global muted, saved_volume
    v = saved_volume if saved_volume else get_music_volume()
    if v is None:
        if verbose:
            _log("⚠️  读不到媒体音量，跳过自动静音（不影响点击）")
        return False
    if v == 0:
        if verbose:
            _log("🔇 当前已是静音，跳过")
        return True
    saved_volume = v

    for attempt in range(2):
        toggle_mute()
        for _ in range(5):
            if get_music_volume(retries=1) == 0:
                muted = True
                if verbose:
                    _log(f"🔇 已静音（原音量 {v}，退出时恢复）")
                return True
            time.sleep(0.2)
        if verbose:
            _log(f"   静音第 {attempt + 1} 次未生效，重试…")
    if verbose:
        _log("⚠️  静音未生效")
    return False


def mute_on_start():
    global pending_mute
    if not MUTE_ON_START:
        return
    if mute_now(verbose=True):
        pending_mute = False
    else:
        pending_mute = True
        _log("   ↳ 媒体流可能还没激活，识别到广告画面后会再静音一次")


def unmute():
    global muted, saved_volume
    if not muted:
        return
    if get_music_volume() == 0:
        toggle_mute()
        if get_music_volume() == 0 and saved_volume:
            for _ in range(30):
                cur = get_music_volume(retries=1)
                if cur is None or cur >= saved_volume:
                    break
                press_key(24)  # VOLUME_UP
    muted = False
    _log(f"🔊 已恢复音量（当前 {get_music_volume(retries=1)}）")


# ------------------------- 主循环 -------------------------
def _run(stop_event):
    global last_ocr_ts, uia_fails, pending_mute

    _reset_state()
    _log("🚀 汽水音乐自动看广告启动")
    _log("   提示：手机保持亮屏并打开汽水音乐，进入看广告页面；随时可点「停止」")

    # 第一件事：确认真的有已授权的 ADB 设备
    if not ensure_device():
        return

    use_ocr = ocr_available()
    use_uia = uia_available()
    sw, sh = screen_size()
    can_inject = injection_allowed()

    _log(f"   逻辑分辨率: {sw}x{sh}")
    _log(f"   主通道: {'OCR' if use_ocr else '（OCR 不可用）'}   "
         f"uiautomator: {'开' if use_uia else '关'}")
    _log(f"   点击权限: {'✅ 可注入' if can_inject else '❌ 被系统拦截'}")
    _log(f"   领奖目标: {REWARD_TARGETS}")
    _log(f"   跳过目标: {SKIP_TARGETS if ENABLE_SKIP else '已禁用'}")
    _log("-" * 50)

    if not use_ocr and not use_uia:
        _log("❌ 没有可用通道：OCR 依赖未能加载")
        _log("   pip install opencv-python numpy rapidocr-onnxruntime")
        if ocr_error():
            _log(f"   具体原因：{ocr_error()}")
            if "onnxruntime" in ocr_error() or "DLL" in ocr_error():
                _log("   这通常是运行库冲突（旧版 msvcp140.dll）；请确认使用最新打包版本，")
                _log("   或安装最新『Microsoft Visual C++ 2015-2022 Redistributable (x64)』后重试。")
        return

    if not can_inject:
        for line in INJECT_HELP.splitlines():
            _log(line)
        return

    if MUTE_ON_START:
        mute_on_start()
    idle = 0
    frames = FramePipeline()
    try:
        if use_ocr:
            get_ocr()  # 首次模型加载放在截图前，避免使用加载期间过时的画面
        while not stop_event.is_set():
            if INJECT_DENIED:
                for line in INJECT_HELP.splitlines():
                    _log(line)
                break

            clicked = False

            # 主通道：OCR。奖励弹窗等覆盖层 uiautomator 抓不到，必须靠 OCR
            if use_ocr:
                screen = frames.take(stop_event)
                if stop_event.is_set():
                    break
                if screen is not None:
                    nodes = ocr_nodes(screen)
                    if stop_event.is_set():
                        break
                    _frame.ocr_ms = (time.perf_counter() - _frame.ocr_start) * 1000
                    if match_and_click(nodes, "ocr", screen):
                        clicked = True

            # 兜底：OCR 没找到时才用 uiautomator
            if not clicked and use_uia and not stop_event.is_set():
                nodes = dump_nodes(timeout=UIA_TIMEOUT)
                if nodes is None:
                    uia_fails += 1
                    if uia_fails >= UIA_MAX_FAIL:
                        _log(f"⚠️  uiautomator 连续失败 {uia_fails} 次，本次会话关闭")
                        use_uia = False
                else:
                    uia_fails = 0
                    if match_and_click(nodes, "uia"):
                        clicked = True

            if clicked:
                if pending_mute:
                    pending_mute = not mute_now(verbose=True)
                idle = 0
                frames.discard()
                stop_event.wait(FAST_COOLDOWN.get(speed_level(), CLICK_COOLDOWN))
                continue

            idle += 1
            if idle % 10 == 0:
                _log(f"· 等待中…（{idle} 轮，未发现可点按钮）")
            # 截图异常时避免在高速档无间隔重试。
            delay = speed_profile()[0] / 1000
            if use_ocr and screen is None:
                delay = max(delay, 0.25)
            stop_event.wait(delay)
    finally:
        frames.close()
        if stop_event.is_set():
            _log("⏹ 已停止")
