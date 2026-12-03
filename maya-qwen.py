"""maya-qwen - Maya 的启动入口，带 Qwen 配置外挂（显式 wrapper）。

用法与 maya.py 完全相同，只是把入口换成本文件：

    python maya-qwen.py [--model qwen-...] ...        # setup
    python maya-qwen.py                              # 正常启动已装好的模型
    ./maya.sh  →  改成  python maya-qwen.py           # run 脚本里也换一行

做了什么：导入 maya，直接覆盖它的四个函数和下载基址 HF，其余一切（参数、流程、TUI、服务启动）
都由 maya.main() 负责，行为逐字不变：

  1. write_config_qwen —— 原版写盘并返回 cfg_path 后，外挂读回这个 json、按
     tools/qwen_overlay.py 内嵌的 RULES 覆盖 exe/args/env/vision、再写回去，
     并把配套的 run 脚本改指本文件（否则从脚本启动时下面两个空实现不生效）。
  2. rename_programs —— 换成空实现。
  3. fix_config_names —— 换成空实现（返回 False）。
  4. set_up_qwen —— 换成空实现（返回 None：跳过 Qwen 的 setup 流程，
     main() 按"模型未下载"正常退出 0，不会崩）。
  5. maya.HF —— 换成 hf-mirror.com 镜像（file_url 等下载 URL 都经它 format）。
     注意：tools/ds4/vision_pack.py 有自己独立的 HF，不走本镜像。

为什么要 2、3：v1.1.16 把项目从 Strata 改名为 Maya，maya.py 用
OLD_NAMES = {"strata": "maya", "strata-vision": "maya-vision", ...} 做迁移，而每次启动
server_command() 都会跑一遍：

    rename_programs()   → 把 build[-hip]/strata(.exe) 物理改名成 maya(.exe)
    fix_config_names()  → 把配置里的 strata 路径改成 maya 路径（旁边有 maya(.exe) 时）
    然后写回 json        → 外挂刚写好的 exe 就这样被覆盖回去

本外挂的引擎名正是 strata，与这张迁移表撞名，所以直接停掉它。

从本入口启动即启用外挂。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import maya  # noqa: E402  (项目根，原版入口)
import qwen_overlay as O  # noqa: E402  (tools/，外挂规则层)


# ---------------------------------------------------------------- 1. setup：写盘后应用规则
# 覆盖前留下上游函数，覆盖版直接调用。
maya_write_config_qwen = maya.write_config_qwen
maya_rename_programs = maya.rename_programs
maya_fix_config_names = maya.fix_config_names
maya_set_up_qwen = maya.set_up_qwen

def write_config_qwen(a, pc: dict, meta: dict, pack: Path, gguf: Path, ctx: int, models: Path, d: Path, vision: dict | None = None, quant: str = "q5_k_m", ple: Path | None = None) -> Path:
    """覆盖版：先让上游写好配置和 run 脚本，再应用外挂规则。"""
    cfg_path = maya_write_config_qwen(a, pc, meta, pack, gguf, ctx, models, d, vision, quant, ple)
    try:
        changes = O.apply_file(Path(cfg_path))
        if changes:
            print("[qwen-overlay] 已覆盖 " + str(cfg_path.name), flush=True)
            for c in changes:
                print("  " + c, flush=True)
        note = repoint_run_script(Path(cfg_path))
        if note:
            print("[qwen-overlay] " + note, flush=True)
    except Exception as e:                          # 外挂不阻塞 setup，失败时配置保持原样
        print(f"[qwen-overlay] 覆盖失败，配置保持原样: {e}", file=sys.stderr, flush=True)
    return cfg_path


def repoint_run_script(cfg_path: Path) -> str | None:
    """把这次 setup 生成的 run 脚本改指本文件，返回说明（没改动返回 None）。

    脚本由 write_config_qwen 生成、指向 maya.py；从它启动时没有任何包装层，
    改名迁移会把配置里的 strata 路径写回 maya。
    """
    for name in (f"run-{cfg_path.stem}.bat", f"run-{cfg_path.stem}.sh"):
        script = ROOT / name
        if not script.is_file():
            continue
        try:
            text = script.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        old = re.compile(re.escape(str(ROOT / "maya.py")))
        new = str(ROOT / "maya-qwen.py")
        patched = old.sub(lambda m: new, text)
        if patched == text:
            return f"{name} 已经通过 maya-qwen.py 启动"
        try:
            script.write_text(patched, encoding="utf-8")
        except OSError:
            continue
        return f"{name} 改为通过 maya-qwen.py 启动（保住 strata 引擎路径）"
    return None


# ---------------------------------------------------------------- 2、3. 启动：停掉改名迁移
def rename_programs() -> None:
    """maya.rename_programs 的空实现：不把 strata(.exe) 改名成 maya(.exe)。"""
    return None


def fix_config_names(cfg: dict) -> bool:
    """maya.fix_config_names 的空实现：不把配置里的 strata 路径改成 maya。

    返回 False = "配置没被改过"，原版于是不再把配置写回磁盘，外挂写的 exe 原样保留。
    """
    return False

def set_up_qwen(a, prev: dict) -> Path | None:
    return None

# ---------------------------------------------------------------- 直接覆盖
maya.write_config_qwen = write_config_qwen
maya.rename_programs = rename_programs
maya.fix_config_names = fix_config_names
maya.set_up_qwen = set_up_qwen

maya.HF = "https://hf-mirror.com/{repo}/resolve/{revision}/{path}"

if __name__ == "__main__":
    sys.exit(maya.main())
