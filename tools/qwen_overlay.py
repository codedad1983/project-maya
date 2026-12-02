"""qwen_overlay - Qwen config 的外挂覆盖层（原始代码零改动）。

规则直接写在下方 RULES 字典里，不再依赖单独的 json 文件。
args 的 flag 集合与拼装顺序取自 Strata 生成的 strata-swift-iq3_s.json（setup.py 调用
strata_control/setup_config.py）：与 project-maya 重叠的 flag 保留原值（路径、上下文、
KV 等一律不动），缺少的按 setup 默认值补齐，多余的删除。只改 args，不碰其他字段。

两个入口共用这一套规则：

  模式二（wrapper）：maya-qwen.py 在 write_config_qwen 写盘后调用 apply_file()
  模式三（手动）：  python tools/qwen_overlay.py apply [--dry-run]

设计要点：
  - 只对 Qwen 的两个 config stem 生效，其他文件一律原样放行；
  - 调用即生效，没有 enabled 开关；不调用就完全透明；
  - apply() 是纯函数，返回新 dict 和改动描述，绝不原地改入参；
  - 原配置有 exe / vision.exe 时：发现到 Strata 可执行文件就替换，发现不到保持原样；
    原配置没有这两个字段就不补；
  - JSON 读不出来时原样放行，不让外挂把已有配置写坏。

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
# args 对齐 Strata setup.py 生成的 strata-swift-iq3_s.json：
#   canonical 是权威 flag 清单（顺序也按它）。重叠的 flag 保留 project-maya 写的值，
#   缺失的用 default/bool 补，清单外的（含重复项）一律删掉。不带 default 的 flag
#   缺失时不补，避免凭空造路径。
RULES: dict = {
    "match": list(STEMS),
    "exe": "{ENGINE}",
    "vision": {"exe": "{VISION}"},
    "env": {},
    "args": {
        "canonical": [
            {"flag": "--pack"},
            {"flag": "--native"},
            {"flag": "--ple-gguf"},
            {"flag": "--expert-profile"},
            {"flag": "--expert-cache", "default": "auto"},
            {"flag": "--prefill", "default": "auto"},
            {"flag": "--spec", "default": "4"},
            {"flag": "--spec-min-p", "default": "0.5"},
            {"flag": "--mtp"},
            {"flag": "--max-context"},
            {"flag": "--kv", "default": "int8"},
            {"flag": "--resident-experts", "bool": True},
            {"flag": "--vision"},   # 有就保留、没有不补；与配置里有没有 vision 段无关
            {"flag": "--vram-reserve-mib", "default": "700"},
        ],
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
    """视觉编码器的目录：先 build-vision[-hip]/bin，再引擎自己的 build_dirs。

    有些构建把 strata-vision-hip 和 strata 放在同一个构建目录里，所以引擎目录也必须查。
    """
    if is_hip(cfg, stem):
        primary = (ROOT / "build-vision-hip" / "bin", ROOT / "build-vision" / "bin")
    else:
        primary = (ROOT / "build-vision" / "bin", ROOT / "build-vision-hip" / "bin")
    return primary + build_dirs(cfg, stem)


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


def _canonical(args: list[str], spec) -> list[str]:
    """把 args 收敛到 spec 的 flag 集合：重叠保留原值，缺失按默认值补，多余（含重复）删除。

    spec 每项是一个 dict：{"flag": "--x"}（保留原值，缺失不补）、
    {"flag": "--x", "default": "v"}（缺失时补 --x v）、
    {"flag": "--x", "bool": True}（布尔 flag，缺失时补裸 flag，原值后的杂项删掉）。
    最终顺序严格按 spec；路径类 flag 不写默认值，绝不凭空造路径。
    """
    if not isinstance(spec, (list, tuple)):
        return list(args)
    groups: list[list] = []
    i = 0
    while i < len(args):
        if _is_flag(args[i]):
            j = i + 1
            while j < len(args) and not _is_flag(args[j]):
                j += 1
            groups.append([args[i], args[i:j], False])
            i = j
        else:
            groups.append([None, [args[i]], True])   # 孤立 token 视为多余
            i += 1

    out: list[str] = []
    for item in spec:
        if not isinstance(item, dict):
            continue
        flag = item.get("flag")
        default = item.get("default")
        bool_flag = bool(item.get("bool"))
        if not isinstance(flag, str) or not flag:
            continue
        want: list[str] | None                     # None=缺失不补；[]=补裸 flag；["v"]=补带值
        if bool_flag:
            want = []
        elif default is None:
            want = None
        else:
            want = [str(default)]
        kept = False
        for g in groups:
            if g[0] != flag or g[2]:
                continue
            g[2] = True
            if kept:                                # 重复出现的 flag 只留第一组
                continue
            if want is None:
                out.extend(g[1])                    # 路径/尺寸类：值原样保留
            elif not want:
                out.append(flag)                    # 布尔类：只留 flag，后面的杂项删掉
            else:
                old = g[1][1:1 + len(want)]
                out.extend([flag] + (old if old else want))
            kept = True
        if not kept and want is not None:
            out.extend([flag] + want)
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
        old = out.get("exe")
        has_exe = isinstance(old, str) and bool(old.strip())
        new = _expand_placeholders(exe, stem, cfg)
        # 只在原配置已有 exe 且确实发现到新引擎时替换；发现不到或本来没有就保持原样
        if new and has_exe and old != new:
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
        canonical = a.get("canonical")
        if isinstance(canonical, list) and canonical:
            before = [str(x) for x in (out.get("args") or [])]
            args = _canonical(before, canonical)
            if args != before:
                out["args"] = args
                changes.append(f"args: {before} -> {args}")

    vision = rules.get("vision")
    if isinstance(vision, dict) and isinstance(vision.get("exe"), str) and vision["exe"].strip():
        v = out.get("vision")
        if isinstance(v, dict):
            old = v.get("exe")
            has_vision_exe = isinstance(old, str) and bool(old.strip())
            new = _expand_placeholders(vision["exe"], stem, cfg)
            # 同上：发现到才替换，发现不到或本来没有就不动
            if new and has_vision_exe and old != new:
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
        try:
            changes = apply_file(t, rules=rules, dry_run=a.dry_run)
        except OverlayError as e:
            print(f"{t.name}: 外挂应用失败: {e}", file=sys.stderr)
            return 1
        tag = "DRY-RUN " if a.dry_run else ""
        print(f"{tag}{t.name}:")
        for c in changes:
            print("  " + c)
        total += len(changes)
    print(f"共 {total} 项改动" + ("（未写盘）" if a.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
