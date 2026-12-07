"""serve/engine_launch.py - 引擎调度层：按模型选中推理引擎、组装参数、启动、握手、取词。

设计前提：引擎是外部现成的可执行文件，有自己的命令行参数和自己的输出格式（不是 Maya 的
`READY/GEN/T/DONE` 行协议）。因此本层不认识任何具体引擎，它按配置里的 `engine_dialect` 声明
去适配——方言是数据，不是代码，接一个新引擎改配置即可。

配置沿用 Maya 的 maya-*.json（serve/models.py:1046 用 glob 发现这些文件），新增一个可选的
`engine_dialect` 块。没有这个块时走 Maya 原生协议，老的配置零改动。

    {
      "exe": "/path/my-engine",
      "args": ["--model", "{model_dir}", "--ctx", "{context}"],
      "engine_dialect": {
        "mode": "cli",
        "ready":  {"kind": "line_prefix", "prefix": "ENGINE-READY",
                   "context_re": "ctx=(\\d+)", "flags": {"stop": "stop=yes"}, "timeout": 600},
        "stream": {"kind": "json_delta", "token_key": "token", "done_key": "finish",
                   "stat_key": "stat"},
        "prompt": {"transport": "stdin_line", "template": "{prompt}"},
        "quit":   {"line": "SHUTDOWN", "close_stdin": true}
      }
    }

    用法（干跑，只看解析出的命令，不启动）：
        python -m serve.engine_launch --config maya-foo.json
    用法（启动并握手）：
        python -m serve.engine_launch --config maya-foo.json --launch
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 参数模板里的 {占位符}：小写字母开头的名字，值从配置取
PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

# 一个模型家族对应哪个引擎（serve/server.py:8457 按 cfg["exe"] 启动，这里给出选择依据）。
# 用户的引擎可以不在表里：exe 直接写在配置里时按 exe 用，不猜。
ENGINE_SPECS = {
    "glm": "maya", "deepseek": "maya-ds4", "minimax": "maya-mm3",
    "hy4": "maya-hy4", "hy4-q4": "maya-hy4", "ik2": "maya-ik2", "ling": "maya-ling",
}

# Maya 原生协议的缺省方言（serve/server.py:1211 的 READY 行、行 1153 的 GEN 行）
MAYA_DIALECT = {
    "mode": "maya",
    "ready": {"kind": "maya_ready", "timeout": 1800},
    "stream": {"kind": "maya_stream"},
    "prompt": {"transport": "maya_gen"},
    "quit": {"line": "QUIT", "close_stdin": True},
}

DEFAULT_READY_TIMEOUT = 600.0
READY_ATTEMPT_NOTE = 5.0        # 每等这么多秒说一句"还在加载"，避免看起来卡死

MASK = "***"
_SECRET = re.compile(r"key|token|secret|password", re.I)   # 同 serve/models.py:64 的口径

# 管道 EOF 的哨兵。不能拿 None 或 "" 当哨兵：引擎完全可能吐一行空行，
# 那在握手里必须被当作"一行没用的输出"跳过，而不是"进程没了"。
_EOF = object()


class EngineConfigError(Exception):
    """配置本身的问题（缺 exe、占位符没有对应值、方言写错）。启动前就能判定。"""


class EngineStartError(Exception):
    """引擎起不来：进程提前退出、握手超时、握手行不合方言。"""


# ---------------------------------------------------------------- 配置

def load_config(path) -> dict:
    """读一个 maya-*.json。只要求 json 是对象，其余字段按需在 build_args 里校验。"""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise EngineConfigError(f"读不到配置 {p}: {e}") from e
    except ValueError as e:
        raise EngineConfigError(f"配置 {p} 不是合法 json: {e}") from e
    if not isinstance(data, dict):
        raise EngineConfigError(f"配置 {p} 顶层不是对象")
    data.setdefault("_path", str(p))
    return data


def model_of(cfg: dict) -> str:
    """这个配置跑的是哪个模型：model_name 优先，其次 installer.family，最后配置名。"""
    for key in ("model_name", "model"):
        v = cfg.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    inst = cfg.get("installer")
    if isinstance(inst, dict):
        fam = inst.get("family")
        if isinstance(fam, str) and fam.strip():
            return fam.strip()
    p = cfg.get("_path")
    if p:
        # maya-<id>.json → <id>（serve/models.py:1046 的命名约定）
        name = Path(p).name
        if name.startswith("maya-") and name.endswith(".json"):
            return name[len("maya-"):-len(".json")]
    return "unknown"


def engine_of(cfg: dict) -> str:
    """这个配置该用哪个引擎可执行文件的名字（不解析路径，路径是 exe）。
    显式 exe 优先；只有家族时查 ENGINE_SPECS。"""
    exe = cfg.get("exe")
    if isinstance(exe, str) and exe.strip():
        return Path(exe.strip()).name
    fam = model_of(cfg).lower()
    for key, exe_name in ENGINE_SPECS.items():
        if fam == key or fam.startswith(key + "-"):
            return exe_name
    raise EngineConfigError(
        f"配置没有 exe，模型 {model_of(cfg)!r} 也不在引擎表里"
        f"（已登记: {', '.join(sorted(ENGINE_SPECS))}）；在配置里写 \"exe\" 指向你的引擎")


def dialect_of(cfg: dict) -> dict:
    """配置的方言，缺省是 Maya 原生协议。合并规则：块级覆盖，不逐字段深合并
    （半套 ready + 半套 stream 拼出来的握手最容易出诡异问题）。"""
    raw = cfg.get("engine_dialect")
    if raw is None:
        return dict(MAYA_DIALECT)
    if not isinstance(raw, dict):
        raise EngineConfigError("engine_dialect 必须是对象")
    out = dict(MAYA_DIALECT)
    out.update(raw)
    if out.get("mode") not in ("maya", "cli"):
        raise EngineConfigError(f"engine_dialect.mode 只认 maya / cli，写了 {out.get('mode')!r}")
    return out


# ---------------------------------------------------------------- 参数

def substitutions(cfg: dict) -> dict:
    """{占位符} 的取值表：配置的标量字段 + 几个派生值。"""
    sub: dict[str, str] = {}
    for k, v in cfg.items():
        if k.startswith("_") or isinstance(v, (dict, list)) or isinstance(v, bool):
            continue
        if v is None:
            continue
        sub[k] = str(v)
    exe = cfg.get("exe")
    if isinstance(exe, str) and exe.strip():
        sub.setdefault("exe", exe.strip())
        sub.setdefault("exe_dir", str(Path(exe.strip()).parent))
    if cfg.get("_path"):
        sub.setdefault("config", str(cfg["_path"]))
        sub.setdefault("config_dir", str(Path(cfg["_path"]).parent))
    sub.setdefault("cwd", str(cfg.get("cwd") or ROOT))
    sub.setdefault("model", model_of(cfg))
    return sub


def build_args(cfg: dict) -> list[str]:
    """按配置的 args 模板拼出命令行参数。

    模板里 {name} 用配置字段替换。替换不出值时：`--ctx {context}` 这种成对写法整对丢掉
    （配置里没有 context 就不传这个 flag），这比传一个字面的 "{context}" 给引擎安全。
    单独的 {name}（前面没有 flag）替换不出值时报错——它多半是必填的位置参数。
    """
    args = cfg.get("args")
    if args is None:
        args = []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise EngineConfigError("配置的 args 必须是字符串数组")
    sub = substitutions(cfg)
    out: list[str] = []
    i = 0
    while i < len(args):
        item = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        # 前瞻：这是一个 flag 且它的值全是取不到值的占位符 → 连 flag 一起跳过
        if nxt is not None and item.strip().startswith("-"):
            need = PLACEHOLDER.findall(nxt)
            if need and all(n not in sub for n in need):
                i += 2
                continue
        missing = [n for n in PLACEHOLDER.findall(item) if n not in sub]
        if missing:
            raise EngineConfigError(
                f"参数模板 {item!r} 需要 {', '.join('{%s}' % n for n in missing)}，配置里没有")
        out.append(PLACEHOLDER.sub(lambda m: sub[m.group(1)], item))
        i += 1
    return out


def apply_maya_rules(cfg: dict, args: list[str], dialect: dict) -> list[str]:
    """Maya 侧的两条运行时规则，与 serve/server.py:2583 的 engine_args 同语义：
    多卡补 --layer-split；MAYA_PAR_MAX 给 --parallel 封顶。
    自定方言的引擎不套（它没有这些 flag），只记一句提示。"""
    if dialect.get("mode") != "maya":
        return args
    args = list(args)
    gpus = cfg.get("gpus")
    if isinstance(gpus, list) and len(gpus) > 1 and "--layer-split" not in args:
        args += ["--layer-split", str(cfg.get("layer_split") or "auto")]
    cap = (cfg.get("env") or {}).get("MAYA_PAR_MAX") or os.environ.get("MAYA_PAR_MAX")
    if str(cap).strip().isdigit() and int(str(cap).strip()) >= 1:
        cap_n = int(str(cap).strip())
        for i, a in enumerate(args):
            if a == "--parallel" and i + 1 < len(args) and str(args[i + 1]).isdigit() \
                    and int(args[i + 1]) > cap_n:
                args[i + 1] = str(cap_n)
    return args


def command_of(cfg: dict) -> dict:
    """解析出的启动命令（dry-run 用，也供页面预览）。密钥字段掩掉，同 serve/models.py:1040。"""
    dialect = dialect_of(cfg)
    exe = cfg.get("exe")
    if not (isinstance(exe, str) and exe.strip()):
        exe = engine_of(cfg)      # 家族查表得到的名字，交给 PATH 找
    args = apply_maya_rules(cfg, build_args(cfg), dialect)
    env = {str(k): (MASK if _SECRET.search(str(k)) else str(v)) for k, v in (cfg.get("env") or {}).items()}
    return {"exe": str(exe).strip(), "args": args, "cwd": str(cfg.get("cwd") or ROOT),
            "env": env, "mode": dialect.get("mode")}


def command_line(cmd: dict) -> str:
    """exe + args 拼成一行能直接贴进终端执行的命令。

    引号规则随平台走，两边不能通用：
      Windows 用 subprocess.list2cmdline——就是 Popen 自己拼 argv 用的那个函数，
      所以这一行与真正启动的进程参数必然一致，粘进 cmd / PowerShell 可直接跑。
      POSIX 用 shlex.join——单引号转义，bash / sh 认。
    （shlex.quote 在 Windows 下给出的是 POSIX 单引号，cmd 不认，带空格的路径会散开。）
    """
    argv = [str(cmd["exe"]), *[str(a) for a in cmd.get("args") or []]]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


# ---------------------------------------------------------------- 引擎句柄

class EngineHandle:
    """一个跑起来的引擎进程：握手字段 + 取词队列 + 发提示 + 收尾。

    一条读线程独占 stdout（管道写满会让引擎卡死，serve/server.py:1879 的 _pump 是同一个理由）。
    握手从这条线程的队列取行；握手返回后 start_pump() 接着消费同一个队列，所以握手期之后
    的行一行不丢。
    """

    def __init__(self, exe: str, args: list[str], *, cwd=None, env=None, dialect=None,
                 log=None, ready_timeout=None, label: str = "", close_timeout: float = 10.0):
        self.exe, self.args = exe, list(args)
        self.dialect = dialect or dict(MAYA_DIALECT)
        self.label = label or Path(exe).name
        self.log = log
        self.close_timeout = close_timeout
        self.max_context = 0
        self.can_stop = False
        self.can_pause = False
        self.multi = 0
        self.info: dict = {}
        self.notes: list[str] = []
        self.ended = False
        self._events: queue.Queue = queue.Queue()
        self._raw_q: queue.Queue = queue.Queue()
        self._stop_reading = threading.Event()
        self._prompt_seq = 0

        ready = self.dialect.get("ready") or {}
        timeout = ready_timeout if ready_timeout is not None else float(
            ready.get("timeout", DEFAULT_READY_TIMEOUT))

        argv = [exe, *args]
        try:
            self.proc = subprocess.Popen(argv, cwd=cwd or None, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=log or subprocess.DEVNULL,
                                         text=True, encoding="utf-8", errors="replace",
                                         bufsize=1, env=env)
        except OSError as e:
            raise EngineStartError(f"引擎起不来 {argv[0]}: {e}") from e

        # 一条读线程独占 stdout：管道满会让引擎卡死，且握手期读到的行不能丢
        # （加载中的引擎可能先吐 DONE 再 READY，serve/server.py:1911 就在握手期消费 DONE）。
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        try:
            self._handshake(timeout, ready)
        except Exception:
            self.close()
            raise

    # ---- 读线程

    def _read_loop(self) -> None:
        """独占 stdout，把原始行塞进 _raw_q；结束时放一个 _EOF 哨兵。"""
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                if self._stop_reading.is_set():
                    break
                self._raw_q.put(line.rstrip("\r\n"))
        except (ValueError, OSError):
            pass
        self._raw_q.put(_EOF)          # 管道断了，引擎不会再多说话

    def _next_line(self, timeout: float):
        """取一行原始输出。_EOF 表示管道断了，None 表示超时。"""
        try:
            return self._raw_q.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None

    # ---- 握手

    def _handshake(self, timeout: float, ready: dict) -> None:
        kind = ready.get("kind", "maya_ready")
        if kind == "none":
            return
        prefix = ready.get("prefix")
        deadline = time.monotonic() + timeout
        last_note = time.monotonic()
        while True:
            line = self._next_line(max(0.1, deadline - time.monotonic()))
            if line is None:                       # 超时
                raise EngineStartError(
                    f"{self.label}: {timeout:.0f} 秒内没有就绪信号"
                    + (f"（等的是以 {prefix!r} 开头的行）" if prefix else "")
                    + (f"，看 {getattr(self.log, 'name', '')}" if self.log else ""))
            if line is _EOF:                       # 管道断了
                raise EngineStartError(
                    f"{self.label} 在就绪之前就退出了"
                    + (f"（见 {getattr(self.log, 'name', '')}）" if self.log else ""))
            s = line.strip()
            if not s:
                continue
            if time.monotonic() - last_note > READY_ATTEMPT_NOTE:
                print(f"[engine_launch] {self.label}: 还在加载…", file=sys.stderr, flush=True)
                last_note = time.monotonic()
            if kind == "line_prefix":
                if prefix and s.startswith(prefix):
                    self._parse_ready_fields(s, ready)
                    return
                self._collect_startup_line(s)
                continue
            if kind == "first_line":
                self._parse_ready_fields(s, ready)
                return
            # maya_ready
            if s.startswith("READY"):
                self._parse_maya_ready(s)
                return
            self._collect_startup_line(s)

    def _parse_maya_ready(self, s: str) -> None:
        f = s.split()
        if len(f) < 2 or not f[1].isdigit():
            raise EngineStartError(f"{self.label}: READY 行读不懂: {s!r}")
        self.max_context = int(f[1])
        self.can_stop = "stop" in f[2:]
        self.can_pause = "pause" in f[2:]
        self.multi = next((int(x[6:]) for x in f[2:] if x.startswith("multi=") and x[6:].isdigit()), 0)

    def _parse_ready_fields(self, s: str, ready: dict) -> None:
        ctx_re = ready.get("context_re")
        if ctx_re:
            m = re.search(ctx_re, s)
            if m:
                self.max_context = int(m.group(1))
        flags = ready.get("flags") or {}
        for name, needle in flags.items():
            if str(needle) not in s:
                continue
            if name == "stop":
                self.can_stop = True
            elif name == "pause":
                self.can_pause = True
        multi_re = ready.get("multi_re")
        if multi_re:
            m = re.search(multi_re, s)
            if m:
                self.multi = int(m.group(1))

    def _collect_startup_line(self, s: str) -> None:
        """启动期的 NOTE/INFO 行（serve/server.py:1199）。"""
        if s.startswith("NOTE "):
            self.notes.append(s[5:].strip())
        elif s.startswith("INFO "):
            for kv in s.split()[1:]:
                k, eq, v = kv.partition("=")
                if not eq:
                    continue
                self.info[k] = int(v) if v.lstrip("-").isdigit() else v

    # ---- 运行

    def _pump(self) -> None:
        """握手之后接着消费 _raw_q（握手期 consumed 的行已被 _handshake 取走，不会重复）。"""
        stream = self.dialect.get("stream") or {}
        kind = stream.get("kind", "maya_stream")
        while True:
            line = self._raw_q.get()
            if line is _EOF:                       # 管道断了
                break
            s = line.strip()
            if not s:
                continue
            for ev in self._parse_event(s, stream, kind):                self._events.put(ev)
        self.ended = True
        self._events.put(("closed", None))

    def _parse_event(self, s: str, stream: dict, kind: str) -> list[tuple]:
        if kind == "maya_stream":
            if s.startswith("T "):
                return [("token", s[2:])]
            if s.startswith("DONE"):
                return [("done", s.split())]
            if s.startswith(("NOTE ", "INFO ")):
                self._collect_startup_line(s)
                return [("note", s)]
            if s.startswith(("STAT ", "DP ", "PP ", "VRAM ")):
                return [(s.split()[0].lower(), s)]
            return [("line", s)]
        if kind == "json_delta":
            try:
                obj = json.loads(s)
            except ValueError:
                return [("line", s)]
            if not isinstance(obj, dict):
                return [("line", s)]
            ev: list[tuple] = []
            tk = stream.get("token_key", "token")
            if tk in obj and obj.get(tk) not in (None, ""):
                ev.append(("token", str(obj[tk])))
            # stat 排在 done 之前：done 会结束这一轮，采集方一到 done 就收口，
            # 同一行里的 stat 若排在后面会被丢掉
            sk = stream.get("stat_key")
            if sk and obj.get(sk):
                ev.append(("stat", obj[sk]))
            dk = stream.get("done_key", "done")
            if obj.get(dk):
                ev.append(("done", obj))
            return ev or [("line", obj)]
        if kind == "token_line":
            done_prefix = stream.get("done_prefix")
            if done_prefix and s.startswith(done_prefix):
                return [("done", s)]
            return [("token", s)]
        if kind == "raw_line":
            done_prefix = stream.get("done_prefix")
            if done_prefix and s.startswith(done_prefix):
                return [("done", s)]
            return [("line", s)]
        return [("line", s)]

    def start_pump(self) -> None:
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def send_prompt(self, text: str, *, request_id: int | None = None, **sampling) -> int:
        """把一个提示送进引擎。Maya 方言发 GEN 行；自定方言按 prompt.template 填。
        返回这一轮的内建 id，events() 里带不上时用来自行配对。"""
        self._prompt_seq += 1
        rid = request_id if request_id is not None else self._prompt_seq
        assert self.proc.stdin is not None
        prompt = self.dialect.get("prompt") or {}
        if prompt.get("transport") == "maya_gen":
            rest = dict(sampling)
            max_new = rest.pop("max_new", 256)
            ids = rest.pop("ids", "")
            keys = " ".join(f"{k}={v}" for k, v in rest.items())
            line = f"GEN {max_new} {keys} {ids}".strip()
        else:
            template = prompt.get("template", "{prompt}")
            line = template.replace("{prompt}", text).replace("{rid}", str(rid))
        self.proc.stdin.write(line.rstrip("\r\n") + "\n")
        self.proc.stdin.flush()
        return rid

    def events(self, timeout: float | None = None):
        """取一个事件 (kind, payload)；None 表示没有（超时）。closed 表示引擎输出已断。"""
        try:
            return self._events.get(timeout=timeout)
        except queue.Empty:
            return None

    def collect(self, timeout: float = 120.0, stop_on_done: bool = True) -> tuple[str, list]:
        """把一轮生成读到 done：返回 (拼好的文本, 其余事件)。测试与命令行用。"""
        parts: list[str] = []
        rest: list = []
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ev = self.events(timeout=left)
            if ev is None:
                break
            kind, payload = ev
            if kind == "token":
                parts.append(payload)
            elif kind == "done":
                rest.append(ev)
                if stop_on_done:
                    break
            elif kind == "closed":
                break
            else:
                rest.append(ev)
        return "".join(parts), rest

    def alive(self) -> bool:
        return not self.ended and self.proc.poll() is None

    def close(self) -> None:
        """收尾：发退出行、关管道、等进程走，超时就 kill。幂等。"""
        quit_spec = self.dialect.get("quit") or {}
        line = quit_spec.get("line", "QUIT")
        if self.proc.poll() is None:
            try:
                if line and self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.write(line + "\n")
                    self.proc.stdin.flush()
            except (OSError, ValueError):
                pass
        for pipe in (self.proc.stdin, self.proc.stdout):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            self.proc.wait(timeout=self.close_timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=self.close_timeout)
            except subprocess.TimeoutExpired:
                pass
        self._stop_reading.set()
        self.ended = True


# ---------------------------------------------------------------- 装配


def launch(cfg: dict, *, log=None, ready_timeout: float | None = None,
           close_timeout: float = 10.0, start_pump: bool = True) -> EngineHandle:
    """按配置启动引擎并完成握手。"""
    dialect = dialect_of(cfg)
    cmd = command_of(cfg)
    exe = cmd["exe"]
    if not (isinstance(exe, str) and exe.strip()):
        raise EngineConfigError("配置没有 exe，也没有可查表的模型家族")
    env_src = cfg.get("env") or {}
    env = dict(os.environ)
    env.update({str(k): str(v) for k, v in env_src.items()})
    handle = EngineHandle(exe, cmd["args"], cwd=cmd["cwd"], env=env, dialect=dialect,
                          log=log, ready_timeout=ready_timeout, close_timeout=close_timeout,
                          label=model_of(cfg))
    if start_pump:
        handle.start_pump()
    return handle


def find_configs(root, limit: int = 200) -> list[Path]:
    """maya-*.json，最近用过的在前（与 serve/models.py:1046 同一约定）。"""
    found = [p for p in Path(root).glob("maya-*.json") if not p.name.endswith(".shared-settings.json")]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:limit]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m serve.engine_launch")
    ap.add_argument("--config", required=True, help="maya-*.json 路径")
    ap.add_argument("--launch", action="store_true", help="真的启动并握手（默认只解析）")
    ap.add_argument("--prompt", help="握手后送一个提示并把生成打到 stdout（配合 --launch）")
    ap.add_argument("--timeout", type=float, default=None, help="握手超时秒数")
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    cmd = command_of(cfg)
    print(f"model:  {model_of(cfg)}")
    print(f"engine: {engine_of(cfg)}")
    print(f"mode:   {cmd['mode']}")
    print("command: " + command_line(cmd))
    print(f"cwd:    {cmd['cwd']}")
    if not a.launch:
        print("（没有 --launch：只解析，不启动）")
        return 0

    handle = launch(cfg, ready_timeout=a.timeout)
    print(f"ready:  max_context={handle.max_context} stop={handle.can_stop} "
          f"pause={handle.can_pause} multi={handle.multi} info={handle.info}")
    if a.prompt:
        handle.send_prompt(a.prompt)
        text, rest = handle.collect()
        print(f"reply:  {text}")
        for kind, payload in rest:
            print(f"{kind}: {payload}")
    handle.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
