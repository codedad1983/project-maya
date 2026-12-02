"""qwen_overlay - Qwen config 的外挂覆盖层（原始代码零改动）。

规则直接写在下方 RULES 字典里，不再依赖单独的 json 文件。

两个入口共用这一套规则：

  模式二（wrapper）：maya-qwen.py 在 write_config_qwen 写盘后调用 apply_file()
  模式三（手动）：  python tools/qwen_overlay.py apply [--dry-run]

设计要点：
  - 只对 Qwen 的两个 config stem 生效，其他文件一律原样放行；
  - 调用即生效，没有 enabled 开关；不调用就完全透明；
  - apply() 是纯函数，返回新 dict 和改动描述，绝不原地改入参；
  - 任何异常（规则坏、JSON 坏）都原样放行并给出原因，不让外挂破坏配置。

    python tools/qwen_overlay.py apply --dry-run
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEMS = ("maya-cyber-frost", "maya-qwen-ud-iq2_xs")

# ---------------------------------------------------------------- 规则（在这里改）
# 只要调用本模块（wrapper 或 CLI）规则就生效，没有 enabled 开关；不想介入就不调用。
# 占位符：{ROOT}=项目根，{stem}=配置名（含 -hip 后缀），{ENGINE}=程序化发现的引擎可执行文件，
# {ENGINE_DIR}=其所在目录，{VISION}=程序化发现的视觉编码器可执行文件。
# 以下默认就用占位符，不在代码里写死任何本机绝对路径。
RULES: dict = {
    "match": list(STEMS),
    "exe": "{ENGINE}",
    "vision": {"exe": "{VISION}"},
    "env": {"MY_ENGINE_TOKEN": "replace-me"},
    "args": {
        "set": {"--kv": "q8_0", "--spec": "8"},
        "drop": ["--ple-io"],
        "append": ["--my-flag", "value"],
    },
}
# -----------------------------------------------------------------------------


class OverlayError(ValueError):
    """规则本身有问题（不是 JSON 解析 / 文件 IO 问题）。"""


# ---------------------------------------------------------------- 引擎目录（程序化发现）
# 与源项目保持一致：select_build_backend() 把 HIP 的构建目录设为 build-hip（CUDA 为 build），
# write_config_qwen() 在 AMD 时写 backend="hip" 并给配置名加 -hip 后缀，视觉编码器则来自
# build-vision/bin（切后端前会被挪成 build-vision-<后端>）。按同一组信号判断平台、决定目录；
# 显式环境变量仍最高优先，找不到返回 None，规则里对应项就不生效。
ENGINE_ENV = "MAYA_QWEN_EXE"
VISION_ENV = "MAYA_QWEN_VISION_EXE"
BACKEND_ENV = "MAYA_QWEN_BACKEND"        # 显式覆盖：hip/amd/rocm 或 cuda/nvidia
ENGINE_NAMES = ("strata.exe", "strata")
VISION_NAMES = ("strata-vision-hip.exe", "strata-vision-hip")


def is_hip(cfg: dict | None = None, stem: str | None = None) -> bool:
    """是否 AMD(HIP) 平台：显式覆盖 → 配置的 backend / 配置名 -hip → 本机 ROCm 环境。"""
    explicit = os.environ.get(BACKEND_ENV, "").strip().lower()
    if explicit in ("hip", "amd", "rocm"):
        return True
    if explicit in ("cuda", "nvidia"):
        return False
    if isinstance(cfg, dict) and cfg.get("backend") == "hip":
        return True
    if stem and stem.endswith("-hip"):
        return True
    return bool(os.environ.get("ROCM_PATH") or os.environ.get("HIP_PATH"))


def build_dirs(cfg: dict | None = None, stem: str | None = None) -> tuple[Path, ...]:
    """引擎的构建目录：HIP 先 build-hip，CUDA 先 build（另一个作为兜底）。"""
    if is_hip(cfg, stem):
        return ROOT / "build-hip", ROOT / "build"
    return ROOT / "build", ROOT / "build-hip"


def vision_dirs(cfg: dict | None = None, stem: str | None = None) -> tuple[Path, ...]:
    """视觉编码器的构建目录：HIP 先 build-vision-hip/bin，再 build-vision/bin。"""
    if is_hip(cfg, stem):
        return ROOT / "build-vision-hip" / "bin", ROOT / "build-vision" / "bin"
    return ROOT / "build-vision" / "bin", ROOT / "build-vision-hip" / "bin"


def _find_executable(env: str, names: tuple[str, ...], *, fallback_dirs: tuple[Path, ...] = ()) -> str | None:
    """按 环境变量 → 平台对应的项目构建目录 → PATH 的顺序定位可执行文件。"""
    explicit = os.environ.get(env)
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        if p.is_dir():                       # 允许环境变量指目录，自动拼可执行名
            for name in names:
                q = p / name
                if q.is_file():
                    return str(q)
    for base in fallback_dirs:
        for name in names:
            q = Path(base) / name
            if q.is_file():
                return str(q)
    for name in names:
        found = shutil.which(name)
        if found:
            return str(Path(found).resolve())
    return None


def engine_exe(cfg: dict | None = None, stem: str | None = None) -> str | None:
    """程序化定位 strata 引擎可执行文件；找不到返回 None。"""
    return _find_executable(ENGINE_ENV, ENGINE_NAMES, fallback_dirs=build_dirs(cfg, stem))


def vision_exe(cfg: dict | None = None, stem: str | None = None) -> str | None:
    """程序化定位视觉编码器；找不到返回 None（规则里的 {VISION} 就不替换）。"""
    return _find_executable(VISION_ENV, VISION_NAMES, fallback_dirs=vision_dirs(cfg, stem))


def _base_stem(stem: str) -> str:
    """maya-cyber-frost-hip -> maya-cyber-frost（后端后缀不参与匹配）。"""
    for suffix in ("-hip", "-metal", "-intel"):
        if stem.endswith(suffix):
            return stem[:-len(suffix)]
    return stem


def load_rules(rules: dict | None = None) -> dict:
    """校验并返回规则；结构不对时抛 OverlayError（外挂不会静默改坏配置）。

    rules=None 时读模块里的 RULES；显式传 dict 便于测试与外部调用。
    """
    src = RULES if rules is None else rules
    if not isinstance(src, dict):
        raise OverlayError("RULES 必须是字典")
    match = src.get("match")
    if match is not None and (not isinstance(match, list) or
                              not all(isinstance(x, str) for x in match)):
        raise OverlayError("RULES['match'] 必须是字符串数组")
    return src


def _stringify(v) -> str:
    if isinstance(v, bool):
        return "on" if v else "off"
    return str(v)


def _is_flag(token: str) -> bool:
    return token.startswith("-")


def _value_of(args: list[str], flag: str) -> tuple[int | None, str | None]:
    """在 args 里找 flag，返回 (下标, 值)。布尔 flag（后面没有值，或后面又是 flag）值为 None。"""
    for i, a in enumerate(args):
        if a != flag:
            continue
        if i + 1 >= len(args) or _is_flag(args[i + 1]):
            return i, None
        return i, args[i + 1]
    return None, None


def _drop(args: list[str], flags) -> list[str]:
    out = list(args)
    for flag in flags:
        while True:
            i, value = _value_of(out, str(flag))
            if i is None:
                break
            if value is None:                      # 布尔 flag：只删 token
                del out[i:i + 1]
            else:                                  # 带值的 flag：删 token 和值
                del out[i:i + 2]
    return out


def _set(args: list[str], pairs: dict) -> list[str]:
    out = list(args)
    for flag, value in pairs.items():
        v = _stringify(value)
        i, old = _value_of(out, flag)
        if i is None:
            out.extend((flag, v))
        elif old is None:                      # 原来的布尔 flag：补一个值
            out.insert(i + 1, v)
        else:
            out[i + 1] = v
    return out


def _expand_placeholders(value: str, stem: str, cfg: dict | None = None) -> str | None:
    """展开 exe 路径占位符。发现不到引擎时返回 None（该项不生效，不写死任何路径）。"""
    def lookup(token: str) -> str | None:
        if token == "{ROOT}":
            return str(ROOT)
        if token == "{stem}":
            return stem
        if token == "{ENGINE}":
            return engine_exe(cfg, stem)
        if token == "{ENGINE_DIR}":
            exe = engine_exe(cfg, stem)
            return str(Path(exe).parent) if exe else None
        if token == "{VISION}":
            return vision_exe(cfg, stem)
        return None

    resolved = value
    for token in ("{ROOT}", "{stem}", "{ENGINE}", "{ENGINE_DIR}", "{VISION}"):
        if token not in resolved:
            continue
        found = lookup(token)
        if not found:                          # 发现不到就不替换，让该项整体失效
            return None
        resolved = resolved.replace(token, found)
    return os.path.normpath(resolved) if any(t in value for t in ("{ROOT}", "{stem}")) else resolved


def apply(cfg: dict, stem: str, rules: dict) -> tuple[dict, list[str]]:
    """把规则应用到 cfg 的副本，返回 (新 cfg, 改动描述列表)。不匹配则原样返回。"""
    base = _base_stem(stem)
    match = rules.get("match")
    if match is None:
        match = list(STEMS)
    if base not in match:
        return cfg, []

    out = copy.deepcopy(cfg)
    changes: list[str] = []

    exe = rules.get("exe")
    if isinstance(exe, str) and exe.strip():
        new = _expand_placeholders(exe, stem, cfg)
        if new:
            old = out.get("exe")
            if old != new:
                out["exe"] = new
                changes.append(f"exe: {old!r} -> {new!r}")

    env = rules.get("env")
    if isinstance(env, dict) and env:
        cur = out.setdefault("env", {})
        if not isinstance(cur, dict):
            cur = {}
            out["env"] = cur
        for k, v in env.items():
            v = _stringify(v)
            old = cur.get(k)
            if old != v:
                cur[k] = v
                changes.append(f"env.{k}: {old!r} -> {v!r}")

    a = rules.get("args") or {}
    if isinstance(a, dict):
        args = [str(x) for x in (out.get("args") or [])]
        before = list(args)
        drop = a.get("drop") or []
        if isinstance(drop, list):
            args = _drop(args, drop)
        sets = a.get("set") or {}
        if isinstance(sets, dict):
            args = _set(args, sets)
        append = a.get("append") or []
        if isinstance(append, list) and append:
            block = [str(x) for x in append]
            # 幂等：已经追加过的同一段先去掉，避免每次 setup 都累加一遍
            start = 0
            while start + len(block) <= len(args):
                if args[start:start + len(block)] == block:
                    del args[start:start + len(block)]
                else:
                    start += 1
            args.extend(block)
        if args != before:
            out["args"] = args
            changes.append(f"args: {before} -> {args}")

    vision = rules.get("vision")
    if isinstance(vision, dict):
        v = out.get("vision")
        if isinstance(v, dict) and isinstance(vision.get("exe"), str) and vision["exe"].strip():
            new = _expand_placeholders(vision["exe"], stem, cfg)
            if new:
                old = v.get("exe")
                if old != new:
                    v["exe"] = new
                    changes.append(f"vision.exe: {old!r} -> {new!r}")

    return out, changes


def apply_file(path: Path, *, rules: dict | None = None, dry_run: bool = False) -> list[str]:
    """读一个配置、应用规则、（非 dry_run 时）写回。返回改动描述；没介入返回空列表。"""
    p = Path(path)
    if rules is None:
        rules = load_rules()
    if _base_stem(p.stem) not in (rules.get("match") or list(STEMS)):
        return []
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(cfg, dict):
        return []
    new, changes = apply(cfg, p.stem, rules)
    if changes and not dry_run:
        p.write_text(json.dumps(new, indent=1), encoding="utf-8")
    return changes


def configs(root: Path = ROOT) -> list[Path]:
    """项目根下、受本外挂管辖的配置（按修改时间倒序）。"""
    return sorted((p for p in Path(root).glob("maya-*.json")
                   if _base_stem(p.stem) in STEMS),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Qwen config 外挂覆盖层")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("apply", help="把规则应用到现有 Qwen 配置（模式三）")
    p.add_argument("--config", help="只处理这一个配置（默认：项目根下全部 Qwen 配置）")
    p.add_argument("--dry-run", action="store_true", help="只打印将做的改动，不写盘")
    a = ap.parse_args(argv)

    try:
        rules = load_rules()
    except OverlayError as e:
        print(f"规则有误: {e}", file=sys.stderr)
        return 1
    targets = [Path(a.config)] if a.config else configs()
    if not targets:
        print("没有找到 Qwen 配置。")
        return 0
    total = 0
    for t in targets:
        changes = apply_file(t, rules=rules, dry_run=a.dry_run)
        tag = "DRY-RUN " if a.dry_run else ""
        print(f"{tag}{t.name}:")
        for c in changes:
            print("  " + c)
        total += len(changes)
    print(f"共 {total} 项改动" + ("（未写盘）" if a.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
