"""Run a helper with the modules it expects supplied in-process, via exec + main().

    python pack_patch.py <program> [args ...]

The helpers under tools/qwen/ were copied out of tools/, where _paths.py lives.  This runner supplies the missing sibling
modules first, then hands every remaining argument to <program> unchanged, so the same helper runs either way:

    python pack_patch.py iq_pack.py --gguf <model>.gguf --out <pack>
    python pack_patch.py mtp_fetch.py inventory --out DIR
    python pack_patch.py mtp_pack.py --src DIR --experts q2_0 --out mtp.gguf
    python pack_patch.py mtp_rt.py --gguf mtp.gguf --out rt

A program name without a directory is looked up in tools/qwen/; an absolute path is used as-is.

Like download_patch.py, the program is exec'd into its own namespace and that namespace's main() is called here.  The
name is deliberately not "__main__": each helper's own `if __name__ == "__main__"` block would otherwise run as well.
Because the namespace is the functions' real globals, assignments made here are visible to every function in the
program; it is not registered in sys.modules, so imported modules are untouched.

This runner only supplies paths and sibling modules.  The Qwen display names (maya_quants) are handled by
maya-qwen.py (loaded by engine_launch.py in the dashboard-server child); the pack helpers do not need them.
"""
from __future__ import annotations

import importlib.util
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

        sys.argv = [str(program), *argv[1:]]      # argparse in main() reads sys.argv[1:]
        ns = {"__file__": str(program), "__name__": "", "__builtins__": __builtins__}
        exec(compile(program.read_text(encoding="utf-8"), str(program), "exec"), ns)
        sys.exit(ns["main"]())
    except KeyboardInterrupt:
        print("\nstopped.")
        sys.exit(1)
