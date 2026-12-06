"""Run a helper (or the dashboard server) with the modules it expects supplied in-process.

    python pack_patch.py <program> [args ...]

The helpers under tools/qwen/ were copied out of tools/, where _paths.py lives.  This runner supplies the missing sibling
modules first, then hands every remaining argument to <program> unchanged, so the same helper runs either way:

    python pack_patch.py iq_pack.py --gguf <model>.gguf --out <pack>
    python pack_patch.py mtp_fetch.py inventory --out DIR
    python pack_patch.py mtp_pack.py --src DIR --experts q2_0 --out mtp.gguf
    python pack_patch.py mtp_rt.py --gguf mtp.gguf --out rt

A program name without a directory is looked up in tools/qwen/; an absolute path is used as-is.

This runner only supplies paths and sibling modules.  The Qwen display names (maya_quants) are handled by
maya-qwen.py (loaded by engine_launcher.py in the dashboard-server child); the pack helpers do not need them.
"""
from __future__ import annotations

import importlib.util
import runpy
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
QWEN_TOOLS = ROOT / "tools" / "qwen"


def _add_to_path(directory: Path) -> None:
    text = str(directory)
    if text not in sys.path:
        sys.path.insert(0, text)


def _supply_missing_modules() -> None:
    """Fill in sibling modules that exist in tools/ but not in tools/qwen/."""
    if importlib.util.find_spec("_paths") is not None:
        return                                    # a real _paths.py is reachable; don't shadow it

    paths = types.ModuleType("_paths")

    def gguf_lib():
        import strata_gguf
        return strata_gguf

    paths.gguf_lib = gguf_lib
    sys.modules["_paths"] = paths

def _config_label(cfg: dict) -> str | None:
    """用于替换界面上的模型信息显示。当前暂不启用，但需保留。"""
    inst = cfg.get("installer")
    if not isinstance(inst, dict):
        return None
    return inst.get("family") + " · " + inst.get("qwen_quant")

if __name__ == "__main__":
    try:
        argv = sys.argv[1:]
        if not argv:
            raise SystemExit("usage: pack_patch.py <program> [args ...]")

        program = Path(argv[0])
        if not program.is_file():
            program = QWEN_TOOLS / program
        program = program.resolve(strict=True)

        _add_to_path(QWEN_TOOLS)                  # strata_gguf, gguf_reader, strata_control, ...
        _add_to_path(program.parent)              # the target's own directory, if elsewhere
        _supply_missing_modules()                 # fake _paths before tools/ joins sys.path

        sys.argv = [str(program), *argv[1:]]
        runpy.run_path(str(program), run_name="__main__")
        sys.exit(0)
    except KeyboardInterrupt:
        print("\nstopped.")
        sys.exit(1)
