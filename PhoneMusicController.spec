# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw
from PyInstaller.building.splash import Splash
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import collect_all, collect_submodules

# 启动图设置（修改后重新打包即可生效）。
SPLASH_IMAGE = 'assets/startup_splash.png'  # 原始 PNG，相对于项目目录
SPLASH_MAX_SIZE = (500, 350)                # 最大宽、高（像素），等比缩放
SPLASH_CORNER_RADIUS = 22                   # 圆角半径（像素），0 为直角


def prepare_splash():
    with Image.open(Path(SPECPATH) / SPLASH_IMAGE) as source:
        image = source.convert('RGBA')
    image.thumbnail(SPLASH_MAX_SIZE, Image.Resampling.LANCZOS)

    mask = Image.new('L', image.size, 255)
    radius = min(SPLASH_CORNER_RADIUS, min(image.size) // 2)
    if radius > 0:
        mask = Image.new('L', image.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, image.width - 1, image.height - 1), radius=radius, fill=255
        )
    # Windows 启动屏使用色键透明，二值化可避免边缘出现品红色描边。
    alpha = ImageChops.multiply(image.getchannel('A'), mask)
    image.putalpha(alpha.point(lambda value: 255 if value >= 128 else 0))
    output = Path(CONF['workpath']) / 'startup_splash_rounded.png'
    image.save(output)
    return output


datas = []
binaries = []
hiddenimports = []
tmp_ret = collect_all('qfluentwidgets')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
# BLE（ESP32 直连通道）
# bleak 有官方 hook（hooks_contrib/stdhooks/hook-bleak.py），但只管旧的 dotnet 后端；
# Windows 实际走 WinRT 后端，需要自己收集：
#   · winrt 是命名空间包，所有 .pyd 扩展平铺在 winrt/ 顶层（_winrt*.pyd），
#     collect_all 的 hiddenimports 里带 winrt._winrt*，能把这些扩展模块打进去，
#     同时收到 msvcp140.dll 等依赖；
#   · winrt.windows.* 下各有 __init__.py 的子包，再用 collect_submodules 逐个补全。
tmp_ret = collect_all('bleak')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('winrt')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
for _sub in ('winrt.runtime', 'winrt.windows.foundation',
             'winrt.windows.foundation.collections',
             'winrt.windows.storage.streams', 'winrt.windows.devices.radios',
             'winrt.windows.devices.enumeration',
             'winrt.windows.devices.bluetooth',
             'winrt.windows.devices.bluetooth.advertisement',
             'winrt.windows.devices.bluetooth.genericattributeprofile'):
    hiddenimports += collect_submodules(_sub)
# 神秘小零食（汽水音乐自动看广告）：adb 截图 + RapidOCR 识别。
# RapidOCR 的 onnx 模型随包一起放在 rapidocr_onnxruntime/models 下，
# 必须整包收进去；onnxruntime 自带 DLL，collect_all 一并带上，
# 缺失时界面会提示“OCR 不可用”，功能无法运行。
for _pkg in ('rapidocr_onnxruntime', 'onnxruntime'):
    tmp_ret = collect_all(_pkg)
    if not tmp_ret[2]:
        raise RuntimeError(f'Missing OCR dependency: {_pkg}')
    datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
# 其余：cv2 / numpy 已有官方 hook，按需引入即可
hiddenimports += ['cv2', 'numpy']
hiddenimports = sorted(set(hiddenimports))
# 窗口、托盘与 EXE 统一使用 music 图标（黑底 + 纯白音符）
datas += [('music.png', '.'), ('music.ico', '.')]
# 连接页的设备展示图（用户提供的透明 PNG，原样打包，不做任何图像处理）
datas += [('assets', 'assets')]


a = Analysis(
    ['phone_music_controller.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 本机 site-packages 里还装着 PySide6 / Jupyter 等无关包，collect_all 容易把
    # 别的 Qt 绑定或重型分析库的 hook 一起拉进来（PyInstaller 会因同时收集到
    # PyQt5 与 PySide6 而中止）。这里显式排除与本程序无关的重型包与另一种 Qt 绑定。
    excludes=['PySide6', 'PyQt6', 'IPython', 'ipykernel', 'jupyter', 'jupyter_client',
              'jupyter_core', 'jupyterlab', 'debugpy', 'matplotlib', 'scipy', 'pandas'],
    noarchive=False,
    optimize=0,
)
# Qt 和 WinRT 各自带旧版 DLL，只保留构建机上已验证的统一版本。
import os
runtime = Path(os.environ['SystemRoot']) / 'System32' / 'msvcp140.dll'
if not runtime.is_file():
    raise FileNotFoundError(runtime)
for entries in (a.binaries, a.datas):
    entries[:] = [item for item in entries if Path(item[0]).name.lower() != 'msvcp140.dll']
a.binaries.append(('msvcp140.dll', str(runtime), 'BINARY'))
pyz = PYZ(a.pure)

# 由引导程序在单文件 EXE 解包时显示启动图，而不是等到 Qt 加载完成。
splash = Splash(prepare_splash(), a.binaries, a.datas, max_img_size=SPLASH_MAX_SIZE)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    splash,
    splash.binaries,
    [],
    name='PhoneMusicController',
    icon='music.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
