# -*- coding: utf-8 -*-
"""程序入口：初始化高 DPI、配置、后台线程、全局钩子与主窗口。"""

import ctypes
import os
import sys


def _preload_vc_runtime():
    """在 PyQt5 之前把系统的新版 msvcp140.dll 载入进程。

    PyQt5/Qt5/bin 里捆了一份很旧的 msvcp140.dll（590KB，VC++ 2015 初版）。
    Qt 先加载后，进程里就固定是这份旧运行库，随后 onnxruntime（OCR 用）
    导入 pybind11 扩展时会报
      ImportError: DLL load failed while importing onnxruntime_pybind11_state
    —— 结果「神秘小零食」在打包版里显示「OCR 不可用」。
    在导入任何 Qt 模块之前先按绝对路径加载系统目录的新版，即可避开旧版抢占。
    """
    if sys.platform != "win32":
        return
    if getattr(sys, "frozen", False):
        # 单文件版使用包内统一的运行库，不依赖目标机器的版本。
        ctypes.WinDLL(os.path.join(sys._MEIPASS, "msvcp140.dll"))
        return
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    try:
        ctypes.WinDLL(os.path.join(system_root, "System32", "msvcp140.dll"))
    except OSError:
        pass


_preload_vc_runtime()

from PyQt5.QtCore import QTimer, Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from app.config import load_config
from app.input_hooks import start_hook, stop_hook
from app import ble
from app.ui.main_window import MainWindow
from app.worker import start_worker


def _ocr_self_test():
    """在真实 Qt 导入顺序下验证识别，不启动设备、全局钩子或后台服务。"""
    import traceback
    from pathlib import Path
    try:
        from app import qishui
        if not qishui.ocr_available():
            raise RuntimeError(qishui.ocr_error())
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new('RGB', (480, 140), 'white')
        font = ImageFont.truetype(os.path.join(os.environ['SystemRoot'], 'Fonts', 'msyh.ttc'), 54)
        ImageDraw.Draw(image).text((50, 25), '音乐控制', font=font, fill='black')
        text = ''.join(node[0] for node in qishui.ocr_nodes(np.array(image)))
        if '音乐控制' not in text.replace(' ', ''):
            raise ValueError(f'Unexpected OCR result: {text!r}')
        report, code = f'OK: {text}', 0
    except Exception:
        report, code = traceback.format_exc(), 1
    Path('ocr-self-test.log').write_text(report, encoding='utf-8')
    return code


def main():
    if sys.argv[1:] == ['--ocr-self-test']:
        return _ocr_self_test()
    # 高 DPI 感知（Windows）
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    load_config()
    app = QApplication(sys.argv)
    app.setApplicationName("手机音乐控制")
    app.setOrganizationName("PhoneMusicController")

    start_worker()
    start_hook()
    ble.start()  # BLE 事件循环线程（ESP32 直连通道）

    win = MainWindow()
    win.show()
    if getattr(sys, "frozen", False):
        import pyi_splash

        # 进入 Qt 事件循环后再交接，避免主窗口出现前启动图就消失。
        QTimer.singleShot(0, pyi_splash.close)
    code = app.exec_()

    stop_hook()
    # 后台线程（worker / 钩子消息循环）仍在运行时直接退出，
    # 避免解释器销毁 Qt 对象期间发生访问冲突（退出码 0xC0000005）。
    try:  # 打包为 --noconsole 时 sys.stdout 为 None，不能直接 flush
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())
