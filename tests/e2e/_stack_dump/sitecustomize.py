"""E2E 应用子进程卡死取证钩子（诊断用，非测试模块）。

解释器启动时会自动导入 ``sitecustomize``；只要 ``tests/e2e/helpers/app_launcher.py``
把本目录放进子进程 ``PYTHONPATH``，应用子进程无需改动任何业务代码即可获得
「按固定间隔转储全部线程栈」的能力，用于定位「进程存活但事件循环不再响应」类卡死。

启用条件：环境变量 ``QTRADING_STACK_DUMP_S`` 为正数（由 app_launcher 注入默认值）。
转储写入 stderr，经 app_launcher 的 stdout 汇聚落入 E2E 应用日志与 CI 产物。
"""

import faulthandler
import os
import sys

_interval_text = os.environ.get("QTRADING_STACK_DUMP_S", "").strip()
if _interval_text:
    try:
        faulthandler.dump_traceback_later(float(_interval_text), repeat=True, file=sys.stderr)
    except (ValueError, RuntimeError):
        # 环境变量非法或已存在转储定时器：保持静默，诊断能力缺失不得影响被测应用
        pass
