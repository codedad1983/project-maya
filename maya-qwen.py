"""maya-qwen - 在当前进程内执行 maya_patch.py，目标固定为项目根的 maya.py。

    python maya-qwen.py --setup
    等价于 python maya_patch.py maya.py --setup

命令行参数原样传给 maya.py。脚本由 runpy 加载，run_name 为空，不会触发它的
"__main__" 块；脚本自己调用 main() 并负责退出码。
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

patch = ROOT / "maya_patch.py"
maya = ROOT / "maya.py"
sys.argv = [str(patch), str(maya), *sys.argv[1:]]
runpy.run_path(str(patch), run_name="")
