# -*- coding: utf-8 -*-
"""线程间通信总线：UI 与后台 worker / 全局钩子共用。"""

import queue

cmd_q = queue.Queue()       # UI -> worker：下发 adb / BLE 控制命令
result_q = queue.Queue()    # worker -> UI：回传执行结果
capture_q = queue.Queue()   # 钩子 -> UI：捕获到的鼠标按键
tray_q = queue.Queue()      # 钩子 -> UI：鼠标在托盘图标上滚动滚轮产生的音量步数
log_q = queue.Queue()       # 神秘小零食后台线程 -> UI：运行日志 / 状态事件

# 连接状态：只有用户点击「连接」并成功后才置为 True，未连接时所有控制操作冻结
CONNECTED = {"ok": False}

# BLE 连接状态：独立于 adb，只有连上 ESP32 后为 True
BLE_CONNECTED = {"ok": False}
