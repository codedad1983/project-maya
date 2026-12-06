"""Qwen 旁路的服务器执行入口：先替换 StrataEngine，再运行 serve/server.py。

    python engine_launcher.py <serve/server.py> --engine maya --config <cfg> ...

maya-qwen.py 的 server_command() 把命令改指向本文件。这里必须 import serve.server
（而不是 pack_patch 的 runpy.run_path）：runpy 会把 server.py 当 __main__ 重新执行一遍、
重新定义 StrataEngine，注入的类就丢了。import 之后替换模块全局的 StrataEngine，再调
server.main()——main() 里 8638 行构造引擎时拿到的就是这里定义的子类。

Qwen 显示名（maya_quants.MODEL/SHOWN）由加载 maya-qwen.py 时改名：它在 import serve.server
之前执行，serve.py 顶层 import maya_quants，晚于它改就影响不到 dashboard 的界面名。
pack_patch 只负责补路径和转发工具，不再持有 patch_quants。

自定义引擎在 __init__ 里调 super()（阻塞到引擎输出 READY = 模型加载完成），随后用
subprocess 起 tools/working_set_clear.py 清理引擎进程的 working set——独立进程，不把
psutil/ctypes 带进引擎侧。Popen 的两处自递归（reserve_short 重启、restart 重载）会因为
self 是子类而再次进入本 __init__：用 pid 去重，同一个进程只清一次，restart 换了新 pid
则再清一次。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import importlib.util

# maya-qwen.py 文件名带连字符，不能写成 import 语句：按路径加载，让它在子进程里先完成 Qwen 改名
_spec = importlib.util.spec_from_file_location("maya_qwen", ROOT / "maya-qwen.py")
_maya_qwen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_maya_qwen)

import serve.server as server                # noqa: E402  (不跑 __main__ 块，单纯拿到模块)


class StrataEngine(server.StrataEngine):
    """收到 READY 后清理引擎进程 working set；pid 去重，不重复清同一进程。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)    # 阻塞直到 READY（模型加载完成）
        proc = getattr(self, "proc", None)
        pid = getattr(proc, "pid", None)
        if pid is None or getattr(self, "_qwen_cleaned_pid", None) == pid:
            return
        self._qwen_cleaned_pid = pid
        try:
            script = ROOT / "tools" / "working_set_clear.py"
            cp = subprocess.run(
                [sys.executable, str(script), str(pid)],
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode:
                print(f"[qwen] working set 清理脚本退出码 {cp.returncode}: "
                      f"{cp.stderr.strip()}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[qwen] working set 清理失败: {exc}", file=sys.stderr, flush=True)


server.StrataEngine = StrataEngine


if __name__ == "__main__":
    try:
        argv = sys.argv[1:]
        if not argv:
            raise SystemExit("usage: engine_launcher.py <serve/server.py> [args ...]")
        program = Path(argv[0])
        if not program.is_file():
            program = ROOT / program
        program = program.resolve(strict=True)
        sys.argv = [str(program), *argv[1:]]      # server.main() 的 argparse 参数原样透传
        sys.exit(server.main())
    except KeyboardInterrupt:
        print("\nstopped.")
        sys.exit(1)
