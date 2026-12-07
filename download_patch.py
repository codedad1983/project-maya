"""原版 Maya 的启动入口：用 exec 把 maya.py 加载进独立命名空间，改好变量后调它的 main。

    python download_patch.py <maya.py> [maya.py 的参数...]

不改动 maya.py 本身——exec 时把 maya.HF 指向镜像，默认 hf-mirror.com，
HF_ENDPOINT 环境变量可覆盖；URL 格式串与原版一致，sha256 校验照旧。

为什么用 exec 而不是 import：这样"相关方法和变量的赋值"直接发生在 maya.py 函数
自己的 globals 里，覆盖对它内部所有互相调用的函数生效，不必回头 monkeypatch 一个
已 import 的模块。加载得到的命名空间不注册进 sys.modules['maya']，不会影响
import maya 的调用方（maya-qwen.py 仍走自己的 patch_endpoint）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HF_ENDPOINT_DEFAULT = "https://hf-mirror.com"


def hf_endpoint() -> str:
    """下载主机：HF_ENDPOINT 覆盖，默认 hf-mirror；尾部斜杠剥掉。"""
    return (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_ENDPOINT_DEFAULT


def patch_endpoint():
    """给 import maya 的调用方用（maya-qwen.py）：改 sys.modules 里那一份的 HF。"""
    import maya  # noqa: E402
    maya.HF = f"{hf_endpoint()}/{{repo}}/resolve/{{revision}}/{{path}}"


if __name__ == "__main__":
    from setup import say  # noqa: E402  (say: Ctrl-C 提示)
    try:
        if len(sys.argv) < 2:
            raise SystemExit("usage: download_patch.py <maya.py> [maya.py args ...]")

        maya_py = Path(sys.argv[1]).resolve(strict=True)   # 参数 1：要加载的 maya.py
        sys.argv = [str(maya_py), *sys.argv[2:]]           # 其余参数原样留下，供 main 的 argparse 解析

        # exec 加载 maya.py 到独立 ns：给 __file__（HERE/ROOT 靠它算）和 __builtins__；
        # __name__ 用非 __main__，否则 maya.py 尾部 sys.exit(main()) 在 exec 阶段就触发。
        ns = {"__file__": str(maya_py), "__name__": "", "__builtins__": __builtins__}
        exec(compile(maya_py.read_text(encoding="utf-8"), str(maya_py), "exec"), ns)

        # 直接在 ns 的 globals 里赋值：用到 HF 的函数（以及 main 调用的每一步）都会看到它。
        # 需要覆盖别的方法/变量时，同样写进 ns 即可。
        ns["HF"] = f"{hf_endpoint()}/{{repo}}/resolve/{{revision}}/{{path}}"

        sys.exit(ns["main"]())
    except KeyboardInterrupt:
        say("\nstopped.")
        sys.exit(1)
