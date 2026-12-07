#!/usr/bin/env python3
"""serve/fake_cli_engine.py - 一个讲自定 CLI 协议的假引擎，serve/engine_launch.py 的测试替身。

真实场景里引擎是用户现成的可执行文件：自己的命令行参数、自己的输出格式。这个替身把这两种
自由度都暴露成命令行开关，让测试能拼出任意方言：

    --record PATH        把收到的 argv 和每一行输入按 "ARGV ..." / "STDIN ..." 写进 PATH
                         （测试靠它断言"配置的参数真的传到了引擎"）
    --ready-prefix S     就绪行以 S 开头（缺省打印 Maya 的 READY）
    --ready-ctx N        就绪行带 ctx=N（配 engine_dialect.ready.context_re）
    --ready-flags S      原样拼进就绪行，如 "stop=yes multi=2"
    --ready-delay S      就绪之前先等这么久（其间吐 NOTE/INFO，测启动期输出被收走）
    --no-ready           从不说就绪（测握手超时）
    --blank-lines        就绪之前先吐几行空行/空白（测它们不被当成 EOF）
    --exit-early N       就绪之前退出，退出码 N（测"引擎在就绪之前就退出了"）
    --stream KIND        json | token | raw（缺省 maya：T 行 + DONE）
    --done-prefix S      token/raw 流的结束行前缀
    --quit LINE          退出行（缺省 QUIT）
    --reply TEXT         一次生成要吐的词（按词分片）

    用法：
        serve/fake_cli_engine.py --serve [extra flags]
        serve/fake_cli_engine.py --ready-prefix ENGINE-READY --stream json --quit SHUTDOWN

仿 serve/fake_dspark_engine.py：纯标准库、无 GPU、讲协议。
"""
from __future__ import annotations

import json
import sys
import time

# 管道在 Windows 上是本地代码页（cp936 等），非 ASCII 会乱码。引擎明确按 UTF-8 收发，
# 与调度层的 encoding="utf-8" 对上——真实引擎同样必须如此。
for _stream in (sys.stdin, sys.stdout):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def out(s: str) -> None:
    sys.stdout.write(s + "\n")
    sys.stdout.flush()


def flag(name: str, default=None):
    """取 "--name value" 形式开关的值。"""
    a = sys.argv
    return a[a.index(name) + 1] if name in a else default


def has(name: str) -> bool:
    return name in sys.argv


record_path = flag("--record")
record_lines: list[str] = []


def record(s: str) -> None:
    """追加一条记录并立刻落盘：测试在引擎退出后读这个文件。"""
    record_lines.append(s)
    if record_path:
        with open(record_path, "a", encoding="utf-8") as fh:
            fh.write(s + "\n")
            fh.flush()


record("ARGV " + json.dumps(sys.argv[1:], ensure_ascii=False))

reply_words = (flag("--reply") or "the quick brown fox").split()
# Maya 的 `T <tok>` 是分词后的片段，客户端直接拼接不加分隔，所以片与片的空格带在片段头上：
# 拼回去必须正好是原句，测试才能断言拼接结果。
reply_parts = [w if i == 0 else " " + w for i, w in enumerate(reply_words)]
stream = flag("--stream", "maya")
done_prefix = flag("--done-prefix", "%%DONE%%")
quit_line = flag("--quit", "QUIT")
ready_prefix = flag("--ready-prefix")
ready_delay = float(flag("--ready-delay") or 0.0)

# ---- 启动期输出（就绪之前）：NOTE/INFO 必须被握手阶段收走，不能灌进 token 流

if has("--exit-early"):
    out("NOTE loading the weights")
    sys.exit(int(flag("--exit-early") or 1))

if has("--blank-lines"):
    # 真实引擎加载时会打进度条/空行；握手里它们必须被当作"没用的输出"跳过
    out("")
    out("   ")
    out("")

if ready_delay:
    out("NOTE loading the weights")
    out("INFO gpus=1 vram_mib=24576")
    time.sleep(ready_delay)

if has("--no-ready"):
    time.sleep(30)
    sys.exit(0)

if ready_prefix is None:
    out("READY 4096 stop multi=2")                    # Maya 原生（serve/server.py:1211）
else:
    bits = [ready_prefix]
    ctx = flag("--ready-ctx")
    if ctx:
        bits.append(f"ctx={ctx}")
    extra = flag("--ready-flags")
    if extra:
        bits.append(extra)
    out(" ".join(bits))

# ---- 生成循环

for line in sys.stdin:
    line = line.rstrip("\r\n")
    if not line:
        continue
    record("STDIN " + line)
    if line == quit_line:
        break

    if stream == "maya":
        # Maya：`GEN <max_new> <k=v...> <ids>` 进，`T <tok>` 出，`DONE` 收尾
        for part in reply_parts:
            out("T" + (" " + part if part else ""))
        out("STAT decode 40.0 tok_s 8.0")
        out("DONE 4 4 1.0 8.0 stop 4 4 0 0 0")
        continue

    if stream == "json":
        for w in reply_words:
            out(json.dumps({"token": w}))
        out(json.dumps({"done": True, "stat": {"tok_s": 40.0}}))
        continue

    if stream == "token":
        for w in reply_words:
            out(w)
        out(done_prefix)
        continue

    for w in reply_words:                     # raw：只有行，交给调用方切
        out(w)
    out(done_prefix)
