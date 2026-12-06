"""原版 Maya 的启动入口：先把下载主机换成 HF 镜像，再启动 maya.py。

    python download_patch.py [maya.py 的参数...]

不改动 maya.py 本身——只在进程内把它的 maya.HF 指向镜像，默认 hf-mirror.com，
HF_ENDPOINT 环境变量可覆盖；URL 格式串与原版一致，sha256 校验照旧。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

HF_ENDPOINT_DEFAULT = "https://hf-mirror.com"

import maya  # noqa: E402  (原版入口，这里只替换它的 HF，其余走原样)
from setup import say  # noqa: E402  (say: Ctrl-C 提示)


def hf_endpoint() -> str:
    """下载主机：HF_ENDPOINT 覆盖，默认 hf-mirror；尾部斜杠剥掉。"""
    return (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_ENDPOINT_DEFAULT


def patch_endpoint():
    """把 maya.HF 换成镜像地址；{repo}/resolve/{revision}/{path} 格式保持不变。"""
    maya.HF = f"{hf_endpoint()}/{{repo}}/resolve/{{revision}}/{{path}}"


if __name__ == "__main__":
    try:
        patch_endpoint()
        sys.exit(maya.main())
    except KeyboardInterrupt:
        say("\nstopped.")
        sys.exit(1)
