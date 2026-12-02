"""maya-qwen - Maya 的启动入口，带 Qwen 配置外挂（模式二：显式 wrapper）。

用法与 maya.py 完全相同，只是把入口换成本文件：

    python maya-qwen.py [--model qwen-...] ...        # setup
    python maya-qwen.py                              # 正常启动已装好的模型
    ./maya.sh  →  改成  python maya-qwen.py           # run 脚本里也换一行

做了什么：导入 maya，把它的 write_config_qwen 包一层 —— 原始函数写盘并返回 cfg_path 后，
外挂读回这个 json、按 tools/qwen_overlay.py 内嵌的 RULES 覆盖 exe/args/env/vision、再写回去。
其余一切（参数、流程、TUI、服务启动）都由原版 maya.main() 负责，行为逐字不变。

调用本入口即生效（没有 enabled 开关）：不调用 maya-qwen.py 就完全透明。
原配置有 exe / vision.exe 时发现得到 Strata 引擎就替换，发现不到保持原样；没有则不补。
原始代码 maya.py / serve/ / tools/ 一行未改。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import maya  # noqa: E402  (项目根，原版入口)
import qwen_overlay as O  # noqa: E402  (tools/，外挂规则层)


def _make_wrapper(original):
    """包一层：先让原版把配置写好并生成 run 脚本，再对落盘的 Qwen config 应用外挂。"""

    def wrapped(*args, **kwargs):
        # 走模块变量，便于测试替换；正常运行时它就是 original
        cfg_path = globals()["_original_write_config_qwen"](*args, **kwargs)
        try:
            changes = O.apply_file(Path(cfg_path))
            if changes:
                print("[qwen-overlay] 已覆盖 " + str(cfg_path.name), flush=True)
                for c in changes:
                    print("  " + c, flush=True)
        except Exception as e:                      # 外挂不阻塞 setup，失败时配置保持原样
            print(f"[qwen-overlay] 覆盖失败，配置保持原样: {e}", file=sys.stderr, flush=True)
        return cfg_path

    wrapped._qwen_overlay_wrapper = True
    wrapped._original_write_config_qwen = original
    return wrapped


_current = maya.write_config_qwen
if getattr(_current, "_qwen_overlay_wrapper", False):
    # 重复导入（测试 / reload）：复用已有包装层，不叠加
    _installed_write_config_qwen = _current
else:
    _installed_write_config_qwen = _make_wrapper(_current)
    maya.write_config_qwen = _installed_write_config_qwen
_original_write_config_qwen = _installed_write_config_qwen._original_write_config_qwen


if __name__ == "__main__":
    sys.exit(maya.main())
