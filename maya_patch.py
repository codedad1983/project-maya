"""maya-qwen - Maya 的启动入口：自带 Qwen3.8-Flash-Next 全家桶 setup（清单来自 Strata setup.py v0.2.14）。

参数 1 必填：任何含 main() 的 py 脚本路径；参数 2 等后续参数原样传给它的 argparse：

    python maya_patch.py maya.py --setup    # 装一个 Qwen3.8-Flash-Next（清单选择 → 下载 → pack → 配置）
    python maya_patch.py maya.py            # 正常启动已装好的模型
    python maya_patch.py serve/server.py --config x.json   # 服务端子进程入口
    ./maya.sh  →  python maya_patch.py maya.py   # run 脚本里也换一行

做了什么：用 exec 把参数 1 的脚本加载进独立命名空间 MAYA_NS，把四个函数、QWEN 和下载基址
HF 覆盖在这个命名空间里，再调 MAYA_NS["main"]()——它内部互相调用时看到的就是覆盖后的版本，
既不 monkeypatch sys.modules['maya']，也不影响 import maya 的其他调用方。其余一切
（参数、流程、TUI、服务启动）都由参数 1 脚本的 main() 负责：

  1. set_up_qwen —— 本入口自己的实现（下方 FAMILIES/MODELS 清单）：
       · 清单解析：下方 FAMILIES/MODELS + 每文件 (bytes, sha256) 与 revision pin，
         家族 qwen(ISTA GSQ-RCO) / swift / coder / unsloth(UD 系列) / gyro；
       · UI 选择：choose()（在终端里走 setup_tui 界面）选家族、尺寸、上下文、是否看图；
       · 下载：默认 hf-mirror.com（HF_ENDPOINT 环境变量可覆盖），S.download 断点续传，
         逐文件 sha256 核验（GGUF 放 <models>/<家族+尺寸>/）；
       · pack：tools/qwen/iq_pack.py（--compat-bf16 按家族）+ expert-profile 拷贝，落在 <模型>/pack/；
       · MTP 草稿层：tools/qwen/mtp_fetch.py → mtp_pack.py → mtp_rt.py（离线不阻塞），
         以上工具都经根目录 pack_patch.py 补齐依赖后调用；
         三段产物都在 <模型>/pack/mtp/（src/、mtp-q2_0.gguf、rt/），跟 pack 一起按档位隔离；
       · vision：mmproj 放 <models>/ 根与家族目录平级、跨家族共用（同 sha 的旧副本硬链接复用），
         配置写 "vision" 段（strata-vision 由下方 engine_exe/vision_exe 发现）；
       · 配置：写 maya-qwen-*.json（exe=strata 引擎，只发现不编译，MAYA_QWEN_EXE 可显式指定）
         和 run-*.bat/.sh（指向本文件），返回 cfg_path 交给 main() 启动。
  2. rename_programs —— 换成空实现（不把 strata(.exe) 改名成 maya(.exe)）。
  3. fix_config_names —— 换成空实现（不把配置里的 strata 路径改成 maya）。
  4. MAYA_NS["HF"] —— 换成 hf-mirror.com（maya 的下载 URL 都经它 format）。
     注意：tools/ds4/vision_pack.py 有自己独立的 HF，不走本镜像。

配置由 qwen_config() 一次写成最终形态（args、引擎路径、run 脚本指向本文件），
直接交给 main() 启动。write_config_qwen 保持上游原样：它是 set_up_qwen 内部的私有步骤，
而本入口整体替换了 set_up_qwen，那条路径不会执行。

rename_programs / fix_config_names 保持空实现：本入口使用的引擎名是 strata，
不让启动时的改名迁移把它写成 maya，配置里的引擎路径才能继续生效。

从本入口启动即启用以上全部覆盖。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

PATCH = ROOT / "pack_patch.py"          # 根目录 runner：先补 _paths，再转发到 tools/qwen 的工具
QWEN_TOOLS = ROOT / "tools" / "qwen"


def qwen_tool(name: str, *args: str) -> list[str]:
    """一条经 pack_patch.py 调 tools/qwen/<name> 的命令行（其余参数原样透传）。"""
    return [sys.executable, str(PATCH), name, *args]

import setup as S  # noqa: E402  (项目根 setup.py：S.UI / say / step / ok / warn / fail / run / ask / download)
import maya_names as N  # noqa: E402
import serve.server as server                # noqa: E402  (不跑 __main__ 块，单纯拿到模块)
from setup import ask, fail, ok, say, step, warn  # noqa: E402  (S.UI 存在时 ask/choose 自动走 TUI 界面)

# 参数 1 必填且无兜底：任何含 main() 的 py 脚本都可作为 exec 目标。消费掉它，
# 其余参数原样留给目标脚本的 argparse（读 sys.argv[1:]）。
if len(sys.argv) < 2:
    raise SystemExit("usage: maya_patch.py <program.py> [program.py args ...]")
maya_py = Path(sys.argv[1]).resolve(strict=True)
sys.argv = [str(maya_py), *sys.argv[2:]]

# exec 加载目标脚本到独立命名空间：覆盖写进它的 globals，main() 里互相调用的函数
# 就都会看到新版本；不注册进 sys.modules['maya']，import maya 的调用方不受影响。
# __name__ 不给 "__main__"，否则 maya.py 尾部的 sys.exit(main()) 在 exec 阶段就触发。
MAYA_NS = {"__file__": str(maya_py), "__name__": "", "__builtins__": __builtins__}
exec(compile(maya_py.read_text(encoding="utf-8"), str(maya_py), "exec"), MAYA_NS)

# qwen 侧函数用的 maya 助手：从 exec 命名空间取，和 main() 看到的是同一批函数对象
maya_choose = None if "choose" not in MAYA_NS else MAYA_NS["choose"]
maya_keep_args = MAYA_NS["keep_args"] if "keep_args" in MAYA_NS else None
maya_mem_gb = MAYA_NS["mem_gb"] if "mem_gb" in MAYA_NS else None
maya_parse_env = MAYA_NS["parse_env"] if "parse_env" in MAYA_NS else None
maya_read_json = MAYA_NS["read_json"] if "read_json" in MAYA_NS else None
maya_sha256_checked = MAYA_NS["sha256_checked"] if "sha256_checked" in MAYA_NS else None
maya_sha256_ok = MAYA_NS["sha256_ok"] if "sha256_ok" in MAYA_NS else None
maya_write_run_script = MAYA_NS["write_run_script"] if "write_run_script" in MAYA_NS else None

# 上游原函数留作复用；覆盖统一在文件末尾写进 MAYA_NS
maya_rename_programs = MAYA_NS["rename_programs"] if "rename_programs" in MAYA_NS else None
maya_fix_config_names = MAYA_NS["fix_config_names"] if "fix_config_names" in MAYA_NS else None
maya_set_up_qwen = MAYA_NS["set_up_qwen"] if "set_up_qwen" in MAYA_NS else None
maya_server_command = MAYA_NS["server_command"] if "server_command" in MAYA_NS else None

# ============================================================ 模型清单（Strata setup.py v0.2.14 提取）
# ---- 从 Strata setup.py v0.2.14 提取的 Qwen3.8-Flash-Next 清单 ----

HF_REVISIONS = {
    "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF": "ed59f92082b1e93c0e96d60a8b11aab089b52f09",        # 2026-09-29
    "ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF": "99bb8f7f95c7aa7b24a36a7786a4f657b30f5d3d",   # 2026-10-07 (adds IQ3_S)
    "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF": "bba88856f8c3c0c9e40e45f82d05e228b814ac43",  # 2026-10-19 (the new expert-pruned shard 1)
    "unsloth/Qwen3.8-Flash-Next-GGUF": "38bb39ee97821de2c9009abb7e93950eec396e66",                   # 2026-09-30
    "unsloth/Qwen3.6-35B-A3B-MTP-GGUF": "5bc3e238d916f48a861bac2f8a1990a0e9b7e98d",                  # 2026-10-12
    "agentionai/Qwen3.8-Flash-Next-Gyro-GGUF": "1ada08422e404aca51ab9df665f089f34c419c6b",           # 2026-10-13
    "ornith-ai/Ornith-1.5-35B-A3B-GGUF": "12393612fd4f730ff5aadc23e9b8f9648aa49ceb",                 # 2026-08-24
}

ISTA_FILES = {
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00001-of-00002.gguf":
        (39225954592, "92cee27ae5bbadcd732416a0f7a7f0acc092399dbbe8f5a5efa707c2ec0a49d7"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00002-of-00002.gguf":
        (28800138432, "316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf":
        (54817524224, "4c1eb2ceb4915e1192f4f386021897bde56a97f40a0bb78bb86465e0f7d2aca3"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf":
        (28800138432, "316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf":
        (47039860096, "219ea929900dfa9ef091f3aa473fdba6874b65fcb36526d7d851ac9e95856d15"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00002-of-00002.gguf":
        (28800138432, "316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113"),
    "Qwen3.8-Flash-Next-GSQ-RCO-Q2_0-00001-of-00002.gguf":
        (37623740192, "69820c02ec7d0b45ef2ebb19d6620299db749fe2aded7f39f93c6b88b199b720"),
    "Qwen3.8-Flash-Next-GSQ-RCO-Q2_0-00002-of-00002.gguf":
        (28800138432, "316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113"),
    "mmproj-Qwen3.8-Flash-Next-BF16.gguf":
        (907543008, "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0"),
}

SWIFT_FILES = {
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00001-of-00002.gguf":
        (39788473344, "ca3b302d3d1eb6eddce3ea4acc79854e6cc5fdc0583e374a6a8b6bb67327743b"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00002-of-00002.gguf":
        (28363693824, "e4996a6de18fd49c58d9a0040fcfd73787db6407c51973f29884bee7b14c9dbb"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf":
        (44900816736, "46cb3996cd1a17fe8bc5ae1f9bb16869480de5a03f17f868d6047a20a46edd3b"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf":
        (38842920384, "70ce6fb48a94fe34bd7e9a53a526be68066c64b5a5077cdc82fb31350b66b608"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf":
        (39785790560, "3bddaa667c750f63baca766df9433e1afd35a139f401c5ca5e7ff560ceff3d23"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00002-of-00002.gguf":
        (36180282560, "b0b15f782af71eb471909d2f3313b2927c324962f86c084325c247cd411a0160"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-Q2_0-00001-of-00002.gguf":
        (39799117984, "79e2a3873f1b05df835a1a191b20f2e74b9e12df949cd89861d17d98b6ef9678"),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-Q2_0-00002-of-00002.gguf":
        (26750834816, "ef3bb04fb4e14f04624abd8acf25faf1603594a034050b048df85ec152ad5ae0"),
    "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf":
        (907543520, "cd1140f4abba943ce8d9fa92fed8407e389954d26907efde7b72153c75bd8a60"),
}

CODER_FILES = {
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ1_M-00001-of-00002.gguf":
        (29608446496, "bfa3644db4adfff072fc946c20994f2909d2cf89879d83f80a4c811d4016c211"),
    "Qwen3.8-Flash-Next-GSQ-RCO-IQ1_M-00002-of-00002.gguf":
        (28800138432, "316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113"),
    "mmproj-Qwen3.8-Flash-Next-BF16.gguf":
        (907543008, "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0"),
}

UNSLOTH_SHARDS = {
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00001-of-00004.gguf":
        (10946624, "4448186216b3af4cc558bbce2c3213f01608f8f8b2e5267a9767971dd3ec8082"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00002-of-00004.gguf":
        (49859583136, "3f342f1c1580473f1ee94ddd5b28206e8c07a70fa1a366f59d1d6c922919a6c9"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00003-of-00004.gguf":
        (49376141504, "56758f40269cad5cd9b0d3d6fbae0f40f6d5be6de49e4ab392dbe83157d9cbd3"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00004-of-00004.gguf":
        (12087983520, "753bda48b98ba4f1636134a90a967de1b2d3908a236c026e464777342e53510a"),
}

UNSLOTH_IQ4_XS_SHARDS = {
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00001-of-00003.gguf":
        (10946624, "5ce89370720f8bf90890f439361282104c1aa1482d4013bb9a50923e758e71a4"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00002-of-00003.gguf":
        (49835229856, "577a38a2392b40ca2193cea502e1d92f60b8cd370675d308e0ec21885d9daaa7"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00003-of-00003.gguf":
        (43836407744, "d4634e6d84f0ebb0940be15c90d3790bf6464e3dea3a1cddc567dc0e83ad8833"),
}

UNSLOTH_BIG_SHARDS = {
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00001-of-00006.gguf":
        (10946618, "610922cdb1afe1094e95d7a3e86b12ee33317ebbf7320ac9344e21b6ae4bb69f"),
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00002-of-00006.gguf":
        (682434912, "494ca4ed3dbf97bc28da88af3890b8877b9032f909812d00c0526a9ca5e91d2e"),
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00003-of-00006.gguf":
        (54400261312, "34efd79a80a1ce540a517a5d56171924b66ce1c38b04c904f17ad6d8ef17cf20"),
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00004-of-00006.gguf":
        (49990245824, "9ee6bbe462e6830864382d629101490625b1c95afa15492b7ad550c7bed2dd13"),
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00005-of-00006.gguf":
        (49882416192, "0b2437f661f584030cb5aeb8fb1bb70f6422518a6746bfcc0304167c7b6b8beb"),
    "Qwen3.8-Flash-Next-UD-Q5_K_XL-00006-of-00006.gguf":
        (3320101792, "55dd96c5ad0863b06b6393151b9ad0ac727b8d58a62e02a296ca5d5ddbfee4a3"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00001-of-00006.gguf":
        (10946624, "8bdc6bad55b6699f46f60708829932ff4018d7ac9bd309c388534fa31753bdb7"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00002-of-00006.gguf":
        (682434912, "494ca4ed3dbf97bc28da88af3890b8877b9032f909812d00c0526a9ca5e91d2e"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00003-of-00006.gguf":
        (54400261312, "34efd79a80a1ce540a517a5d56171924b66ce1c38b04c904f17ad6d8ef17cf20"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00004-of-00006.gguf":
        (49814108512, "0ea4b599880a5a52fcd9c188ba1443f646c69c96571904ddbd6a79246a01a997"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00005-of-00006.gguf":
        (49419317344, "9948e81ae8368144b135a7403d8c0f2cf9a6c2f9f692313865855b2832e696c9"),
    "Qwen3.8-Flash-Next-UD-Q6_K_XL-00006-of-00006.gguf":
        (14838313984, "e4ae255234f42b18012f6d6eec5bf615b57479b7e0a0233c47436a321ffeec3f"),
    "Qwen3.8-Flash-Next-Q8_0-00001-of-00006.gguf":
        (10946624, "2dabcbb53ca537a7947bc7d20414fd464eeaf4d66d43021b5b2556cc87544ad2"),
    "Qwen3.8-Flash-Next-Q8_0-00002-of-00006.gguf":
        (682434912, "494ca4ed3dbf97bc28da88af3890b8877b9032f909812d00c0526a9ca5e91d2e"),
    "Qwen3.8-Flash-Next-Q8_0-00003-of-00006.gguf":
        (54400261312, "34efd79a80a1ce540a517a5d56171924b66ce1c38b04c904f17ad6d8ef17cf20"),
    "Qwen3.8-Flash-Next-Q8_0-00004-of-00006.gguf":
        (49446841216, "bfa634025fabbd2658bf7694bc80b90e571699c768723f844c934c7ef06c691a"),
    "Qwen3.8-Flash-Next-Q8_0-00005-of-00006.gguf":
        (49668930400, "232a8f14cc0fa4262e7efe8593774b136fe40909e39c7a020342ddaa27259a97"),
    "Qwen3.8-Flash-Next-Q8_0-00006-of-00006.gguf":
        (34015618784, "538a93bca918064983409a41187ad4c68640f9aced6f29564da8f551bf86d7a5"),
}

UNSLOTH_V31_SHARDS = {
    "Qwen3.8-Flash-Next-UD-IQ1_M-00001-of-00003.gguf":
        (10946618, "b0d883bb9464021f31074145af74bfc2aa2d4bf0cf506f26f6f5107f4ca6ce17"),
    "Qwen3.8-Flash-Next-UD-IQ1_M-00002-of-00003.gguf":
        (39196009888, "bddcd79634ccddbb2e0951345c73c6ae8bd7b12594f55a2a529474701757391e"),
    "Qwen3.8-Flash-Next-UD-IQ1_M-00003-of-00003.gguf":
        (28800138432, "05716382c280d999b81afff92b2d527fadbfd926ac225ffdc273f2d1d13331c6"),
    "Qwen3.8-Flash-Next-UD-Q2_0-00001-of-00003.gguf":
        (10946618, "38803c4e8d13077165aa9854502b3d4e7fef750e72a21d27a38ee42089f96ad6"),
    "Qwen3.8-Flash-Next-UD-Q2_0-00002-of-00003.gguf":
        (41738806688, "57af20207d5f18fa72fba503806d98d65f58ba3982fe55c89c6ed6e691471acc"),
    "Qwen3.8-Flash-Next-UD-Q2_0-00003-of-00003.gguf":
        (28800138432, "05716382c280d999b81afff92b2d527fadbfd926ac225ffdc273f2d1d13331c6"),
    "Qwen3.8-Flash-Next-UD-IQ2_XS-00001-of-00003.gguf":
        (10946618, "91e8dc8f1428ce25d48fd1f711e4bf1f42215c5bac0f32eeb5608e6ec7ae91e9"),
    "Qwen3.8-Flash-Next-UD-IQ2_XS-00002-of-00003.gguf":
        (47021008288, "11a67c82f54a9edf683d6b708062de78d803921a18a6cb2bf1dd55949b4ef9bd"),
    "Qwen3.8-Flash-Next-UD-IQ2_XS-00003-of-00003.gguf":
        (28800138432, "05716382c280d999b81afff92b2d527fadbfd926ac225ffdc273f2d1d13331c6"),
    "Qwen3.8-Flash-Next-UD-Q2_K_XL-00001-of-00004.gguf":
        (10946618, "297e174dc185f2bf3ab1856461059cb8a05aa741bc27edf42461cde87e5420af"),
    "Qwen3.8-Flash-Next-UD-Q2_K_XL-00002-of-00004.gguf":
        (49732486272, "a4782511810bb61bd6b3236607a0aad05b1bfa04b90356defd202bb17e7db16d"),
    "Qwen3.8-Flash-Next-UD-Q2_K_XL-00003-of-00004.gguf":
        (1037181344, "4dffc4a1cea7ad484f2d5c711b747840e459b040b636cc8ddaa524d01e60662e"),
    "Qwen3.8-Flash-Next-UD-Q2_K_XL-00004-of-00004.gguf":
        (28800138432, "5de8b5dbf89409acc39468decafd4a4a95b13c29d88a14b0356107897829ec36"),
    "Qwen3.8-Flash-Next-UD-IQ3_XXS-00001-of-00004.gguf":
        (10946618, "9d5644b371ffac921427c8021cc7242dab8e3ba37d7b48d1e79fe3770fbf9915"),
    "Qwen3.8-Flash-Next-UD-IQ3_XXS-00002-of-00004.gguf":
        (49946027488, "aacaff3bdb9032c2c3be428167930809735f65d3cfb204eba07d85e421e7ddf4"),
    "Qwen3.8-Flash-Next-UD-IQ3_XXS-00003-of-00004.gguf":
        (4869325888, "ef8f14e790ab471b363f146d5e8664eefbaf03e5776f317a1fb96a2bc7707b07"),
    "Qwen3.8-Flash-Next-UD-IQ3_XXS-00004-of-00004.gguf":
        (28800138432, "5de8b5dbf89409acc39468decafd4a4a95b13c29d88a14b0356107897829ec36"),
    "Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00004.gguf":
        (10946618, "7666000ba91eb5527f8e12e0414de36766dc82a082876337f7827c2caa859143"),
    "Qwen3.8-Flash-Next-UD-Q3_K_XL-00002-of-00004.gguf":
        (49742117248, "e954cb3044ae087a003ce8cc1631c9d40fe15ae64a8befcf4aa06457848c647c"),
    "Qwen3.8-Flash-Next-UD-Q3_K_XL-00003-of-00004.gguf":
        (10911746208, "fcce26b1e5e6e54559a7e7c2f8d6e37067ec695ff1f14bce662810bde78abe1f"),
    "Qwen3.8-Flash-Next-UD-Q3_K_XL-00004-of-00004.gguf":
        (28800138432, "5de8b5dbf89409acc39468decafd4a4a95b13c29d88a14b0356107897829ec36"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00001-of-00004.gguf":
        (10946618, "93ff23a08e5cd7501f24fa16f5b415d5807d0175e04edd3ed6a7a41b601a4eef"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00002-of-00004.gguf":
        (49604491008, "13d5dc8b93d039e4cfade5a9af7037f10c97f7ec4e53f75bd2e9ae34aae54aeb"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00003-of-00004.gguf":
        (15256783680, "f6b9b5934908a2043732269dd740155d0f921d0763a1dcdd3452246311651f87"),
    "Qwen3.8-Flash-Next-UD-IQ4_XS-00004-of-00004.gguf":
        (28800138432, "5de8b5dbf89409acc39468decafd4a4a95b13c29d88a14b0356107897829ec36"),
}

UNSLOTH_Q4_V31_SHARDS = {
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00001-of-00004.gguf":
        (10946618, "acc44040f74d0e55fb89c3967056cce5dbda1bcc52e909c3ba6fc72b5e9c0858"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00002-of-00004.gguf":
        (49720539552, "45792ae869072d8229384c51c7c73dd959e191505252b41dd71852d9746f5ce4"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00003-of-00004.gguf":
        (32803030176, "8c76e79d444b16a663d9c8db54e585ed3b1da13eebd2619c37b0c355da803c82"),
    "Qwen3.8-Flash-Next-UD-Q4_K_XL-00004-of-00004.gguf":
        (28800138432, "5de8b5dbf89409acc39468decafd4a4a95b13c29d88a14b0356107897829ec36"),
}

GYRO_FILES = {
    "Qwen3.8-Flash-Next-Gyro-S-TQ1_0.gguf":
        (58487015808, "c6ea1b08ca312f99095b27588ba35976b53f948268e7f91e7761926aa01d9c87"),
    "Qwen3.8-Flash-Next-Gyro-M-TQ2_0.gguf":
        (91965774272, "7aa36d15131d255179ab6c87fa9c9f81a0b541fc9e81e959d4c3e29eb20feb5f"),
}

UNSLOTH_V31_REVISION = "d96201194f103c906994f283f504209dc8d2a10c"

UNSLOTH_V31_IQ4_XS = "UD-IQ4_XS-v31"

UNSLOTH_V31_ENGINE = (0, 1, 57)

GYRO_ENGINE = (0, 1, 45, 1)

MMPROJ = "mmproj-Qwen3.8-Flash-Next-BF16.gguf"

VISION = {"gpu": {"max_tokens": 1024, "reserve_mib": 700},
          "cpu": {"max_tokens": 300, "reserve_mib": 0}}

FAMILIES = {'qwen': {'title': 'Qwen3.8-Flash-Next', 'by': 'Qwen; GSQ-RCO quants by ISTA-DASLab', 'about': 'the original model', 'hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF' + '{q}/', 'file': 'Qwen3.8-Flash-Next-GSQ-RCO-{q}-0000{i}-of-00002.gguf', 'tag': '', 'mmproj_hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF', 'mmproj': 'mmproj-Qwen3.8-Flash-Next-BF16.gguf', 'name': 'qwen3.8-flash-next'}, 'swift': {'title': 'Swift 1.5', 'by': "UkisAI's fine-tune of Qwen3.8-Flash-Next", 'about': "thinks much shorter (-63% thinking tokens, 1.8x sooner answers by its authors' numbers)", 'hf': 'ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF', 'file': 'Swift-Qwen3.8-Flash-Next-GSQ-RCO-{q}-0000{i}-of-00002.gguf', 'tag': 'swift-', 'mmproj_hf': 'ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF', 'mmproj': 'mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf', 'name': 'swift-1.5', 'license': 'Swift Open License 1.0: https://huggingface.co/ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF'}, 'coder': {'title': 'Qwen3.8-Flash-Next Coder', 'by': "ISTA-DASLab's coding version", 'about': 'half the experts (code, tools, images kept): needs ~32 GB of RAM, faster; weaker outside coding', 'hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF' + '{q}/', 'file': 'Qwen3.8-Flash-Next-GSQ-RCO-{q}-0000{i}-of-00002.gguf', 'tag': 'coder-', 'mmproj_hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF', 'mmproj': 'mmproj-Qwen3.8-Flash-Next-BF16.gguf', 'name': 'qwen3.8-flash-next-coder', 'profile': 'expert-profile-coder.bin'}, 'unsloth': {'title': 'Qwen3.8-Flash-Next (Unsloth)', 'by': "Unsloth's 1- to 8-bit quantizations", 'about': 'UD-IQ1_M, UD-Q2_0, UD-IQ2_XS, UD-Q2_K_XL, UD-IQ3_XXS, UD-Q3_K_XL, UD-IQ4_XS, UD-IQ4_XS-v31, UD-Q4_K_XL, UD-Q5_K_XL, UD-Q6_K_XL or Q8_0 (68 to 188 GB downloads): every expert in RAM from ~50 GB (UD-IQ1_M) to ~136 GB (Q8_0) of RAM, else part of them read from the SSD', 'hf': 'unsloth/Qwen3.8-Flash-Next-GGUF' + '{q}/', 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00004.gguf', 'shards': 4, 'tag': 'unsloth-', 'mmproj_hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF', 'mmproj': 'mmproj-Qwen3.8-Flash-Next-BF16.gguf', 'name': 'qwen3.8-flash-next-unsloth', 'vision': True, 'pack_args': ['--compat-bf16']}, 'gyro': {'title': 'Qwen3.8-Flash-Next (Gyro)', 'by': 'Gyro quantizations by agentionai', 'about': 'Gyro-S (27.6 GB of memory) and Gyro-M (35 GB): the smallest sizes, for PCs with little memory; 58 and 92 GB downloads (the files include the n-gram table)', 'hf': 'agentionai/Qwen3.8-Flash-Next-Gyro-GGUF', 'file': 'Qwen3.8-Flash-Next-{q}.gguf', 'shards': 1, 'tag': 'gyro-', 'name': 'qwen3.8-flash-next-gyro', 'vision': True, 'pack_args': ['--compat-bf16'], 'mmproj_hf': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF', 'mmproj': 'mmproj-Qwen3.8-Flash-Next-BF16.gguf', 'license': "Qwen Community License 1.0 (Qwen3.8-Flash-Next's; the Gyro files are agentionai's quantization): https://huggingface.co/agentionai/Qwen3.8-Flash-Next-Gyro-GGUF"}}

MODELS = {'Q2_0': {'about': '2-bit, the fastest', 'download_gb': 66.4, 'ram_gb': 48, 'arena_gb': 34.0, 'families': ('qwen',)}, 'IQ2_XS': {'about': '2-bit i-quant, a little better quality, close in speed', 'download_gb': 68.0, 'ram_gb': 48, 'arena_gb': 35.5}, 'IQ3_XXS': {'about': '3-bit i-quant, better quality, slower (more CPU work per token)', 'download_gb': 75.8, 'ram_gb': 60, 'arena_gb': 42.9}, 'IQ3_S': {'about': '3.5-bit i-quant, the best quality (matches the full model), the slowest; needs a 64 GB PC with little else running', 'download_gb': 83.6, 'ram_gb': 62, 'arena_gb': 50.3}, 'IQ1_M': {'about': "the Coder's only size: half the experts, stored like IQ3_S (3.5 bits)", 'download_gb': 58.4, 'ram_gb': 32, 'arena_gb': 23.4, 'families': ('coder',)}, 'UD-IQ4_XS': {'about': '~4-bit i-quant (Unsloth Dynamic), between IQ3_S and UD-Q4_K_XL in quality; on a PC with less than ~80 GB of RAM part of its experts are read from the SSD', 'download_gb': 93.7, 'ram_gb': 48, 'arena_gb': 59.5, 'families': ('unsloth',), 'budget': True, 'shards': 3, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00003.gguf', 'engine': (0, 1, 38), 'vision': True}, 'UD-Q4_K_XL': {'about': '4-bit (Unsloth Dynamic): K-quant experts, between UD-IQ4_XS and UD-Q5_K_XL in quality', 'download_gb': 111.3, 'ram_gb': 48, 'arena_gb': 77.0, 'families': ('unsloth',), 'budget': True, 'vision': True}, 'UD-Q5_K_XL': {'about': '5-bit (Unsloth Dynamic): Q5_K experts with Q8_0 downs, close to Q8_0 in quality', 'download_gb': 158.3, 'ram_gb': 108, 'arena_gb': 98.4, 'families': ('unsloth',), 'budget': True, 'shards': 6, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00006.gguf', 'engine': (0, 1, 44), 'vision': True}, 'UD-Q6_K_XL': {'about': '6-bit (Unsloth Dynamic): Q6_K experts with Q8_0 downs', 'download_gb': 169.2, 'ram_gb': 118, 'arena_gb': 109.2, 'families': ('unsloth',), 'budget': True, 'shards': 6, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00006.gguf', 'engine': (0, 1, 44), 'vision': True}, 'Q8_0': {'about': '8-bit, the reference quality (every expert Q8_0); for a 192 GB PC', 'download_gb': 188.2, 'ram_gb': 136, 'arena_gb': 128.3, 'families': ('unsloth',), 'budget': True, 'shards': 6, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00006.gguf', 'engine': (0, 1, 38), 'vision': True}, 'UD-IQ1_M': {'about': '~1-bit (Unsloth Dynamic v3.1), the smallest download', 'download_gb': 68.0, 'ram_gb': 48, 'arena_gb': 34.8, 'families': ('unsloth',), 'budget': True, 'shards': 3, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00003.gguf', 'quant': 'UD-IQ1_M', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'UD-Q2_0': {'about': '2-bit (Unsloth Dynamic v3.1)', 'download_gb': 70.5, 'ram_gb': 48, 'arena_gb': 37.4, 'families': ('unsloth',), 'budget': True, 'shards': 3, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00003.gguf', 'quant': 'UD-Q2_0', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'UD-IQ2_XS': {'about': '2-bit i-quant (Unsloth Dynamic v3.1)', 'download_gb': 75.8, 'ram_gb': 48, 'arena_gb': 42.3, 'families': ('unsloth',), 'budget': True, 'shards': 3, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00003.gguf', 'quant': 'UD-IQ2_XS', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'UD-Q2_K_XL': {'about': '2-bit (Unsloth Dynamic v3.1) with some 3-bit experts', 'download_gb': 79.6, 'ram_gb': 48, 'arena_gb': 46.0, 'families': ('unsloth',), 'budget': True, 'shards': 4, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00004.gguf', 'quant': 'UD-Q2_K_XL', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'UD-IQ3_XXS': {'about': '3-bit i-quant (Unsloth Dynamic v3.1)', 'download_gb': 83.6, 'ram_gb': 48, 'arena_gb': 50.3, 'families': ('unsloth',), 'budget': True, 'shards': 4, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00004.gguf', 'quant': 'UD-IQ3_XXS', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'UD-Q3_K_XL': {'about': '3-bit (Unsloth Dynamic v3.1) with some 4-bit experts', 'download_gb': 89.5, 'ram_gb': 48, 'arena_gb': 56.2, 'families': ('unsloth',), 'budget': True, 'shards': 4, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00004.gguf', 'quant': 'UD-Q3_K_XL', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, UNSLOTH_V31_IQ4_XS: {'about': '~4-bit i-quant (Unsloth Dynamic v3.1), a newer file than UD-IQ4_XS with other tensor types', 'download_gb': 93.7, 'ram_gb': 48, 'arena_gb': 60.4, 'families': ('unsloth',), 'budget': True, 'shards': 4, 'file': 'Qwen3.8-Flash-Next-{q}-0000{i}-of-00004.gguf', 'quant': 'UD-IQ4_XS', 'revision': UNSLOTH_V31_REVISION, 'engine': UNSLOTH_V31_ENGINE, 'vision': True, 'uma_pool_auto': True}, 'Gyro-S': {'about': 'the smallest option, for PCs with little memory (27.6 GB of VRAM + RAM together); lower quality than the 2-3-bit sizes, and the 2-bit Q2_0 decodes faster', 'download_gb': 58.5, 'ram_gb': 27.6, 'arena_gb': 25.8, 'families': ('gyro',), 'mem_total': True, 'file': 'Qwen3.8-Flash-Next-Gyro-S-TQ1_0.gguf', 'shards': 1, 'engine': GYRO_ENGINE, 'vision': True}, 'Gyro-M': {'about': 'about IQ3_XXS quality with about 20% less GPU memory (35 GB of VRAM + RAM together); decodes about 16-21% slower than Q2_0 on 12 GB cards', 'download_gb': 92.0, 'ram_gb': 35.0, 'arena_gb': 32.1, 'families': ('gyro',), 'mem_total': True, 'file': 'Qwen3.8-Flash-Next-Gyro-M-TQ2_0.gguf', 'shards': 1, 'engine': GYRO_ENGINE, 'vision': True}}
# ============================================================ 清单之上的解析与工具

QWEN_FAMILY_DEFAULT = "qwen"
QWEN_CONTEXTS = [8192, 32768, 65536, 131072, 204800, 262144]      # 模型原生 256K 内（超出需 rope scaling，本版不做）
QWEN_KV_BYTES = 12 * (2 * 2 * 256 + 2 * 2 * 256 // 64 * 2 + 128)  # 每 context token 的 KV 字节（int8）
QWEN_KV = "int8"
HF_ENDPOINT_DEFAULT = "https://hf-mirror.com"
PACK_SOURCES = "sources.json"
PACK_FILES = ("index.txt", "native_experts.txt", "dense.bin", "tokenizer/vocab.json", "tokenizer/merges.txt",
              "tokenizer/tokenizer.json", "tokenizer/chat_template.jinja", "tokenizer/token_type.json")
VERIFIED = ".sha256-verified.json"       # <模型文件夹>/：核验过的文件记账，pack 重跑不必再全量重算


def hf_endpoint() -> str:
    """下载主机：HF_ENDPOINT（镜像，如 https://hf-mirror.com），默认 hf-mirror。sha256 核验与主机无关。"""
    return (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/") or HF_ENDPOINT_DEFAULT


def model_quant(model: str) -> str:
    """文件在 Hub 上的名字：目录名 == 文件名里的 {q}，除 v3.1 的 UD-IQ4_XS 用目录名 UD-IQ4_XS-v31。"""
    return MODELS.get(model, {}).get("quant", model)


def model_hf_repo(fam: dict, model: str) -> str:
    """模型 shard 所在的 Hub 仓库名（提取后的 fam["hf"] 就是 "<repo>" 或 "<repo>{q}/"）。"""
    return fam["hf"].replace("{q}/", "").rstrip("/")


def model_subfolder(fam: dict, model: str) -> str:
    """仓库里 shard 的子目录：GSQ-RCO/unsloth 家族按量化分文件夹（"<q>"），其余为空。"""
    base = fam["hf"].format(q=model_quant(model))
    return base[len(model_hf_repo(fam, model)):].strip("/")


def model_revision(fam: dict, model: str) -> str:
    """文件的 commit pin：模型自己的 "revision"（v3.1 系列），否则仓库在 HF_REVISIONS 的 pin。"""
    return MODELS.get(model, {}).get("revision") or HF_REVISIONS[model_hf_repo(fam, model)]


def model_url(fam: dict, model: str, name: str) -> str:
    """一个 shard 的下载地址（hf_endpoint 主机 + 仓库 + 固定 commit + 家族 {q} 子目录）。"""
    sub = model_subfolder(fam, model)
    path = f"{sub}/{name}" if sub else name
    return f"{hf_endpoint()}/{model_hf_repo(fam, model)}/resolve/{model_revision(fam, model)}/{path}"


def mmproj_url(fam: dict) -> str:
    """视觉编码器 mmproj 的下载地址（mmproj_hf 仓库、家族 mmproj 文件名）。"""
    repo = fam["mmproj_hf"]
    return f"{hf_endpoint()}/{repo}/resolve/{HF_REVISIONS[repo]}/{fam['mmproj']}"


def model_file(fam: dict, model: str, i: int) -> str:
    """第 i 块 shard 的文件名：模型自己的 file 模板优先（#621：UD-IQ4_XS 三块不是四块）。"""
    return MODELS.get(model, {}).get("file", fam["file"]).format(q=model_quant(model), i=i)


def model_shards(fam: dict, model: str) -> int:
    return MODELS.get(model, {}).get("shards", fam.get("shards", 2))


def model_folder(models: Path, fam: dict, model: str) -> Path:
    """模型文件夹：models 下按 tag+尺寸命名（qwen 家族 tag 为空 → 尺寸名）。"""
    return models / f"{fam.get('tag', '')}{model}"


def file_verified(path: Path, sha: str) -> bool:
    """记账本里这个文件已按 sha256 核验过（pack 重跑、setup 再跑时免重算）。"""
    try:
        book = json.loads((path.parent / VERIFIED).read_text(encoding="utf-8"))
        return book.get(path.name) == sha and path.is_file() and path.stat().st_size
    except (OSError, ValueError):
        return False


def mark_verified(path: Path, sha: str) -> None:
    f = path.parent / VERIFIED
    try:
        book = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        book = {}
    book[path.name] = sha
    try:
        f.write_text(json.dumps(book, indent=1), encoding="utf-8")
    except OSError:
        pass


def download_pinned(url: str, dst: Path, size: int, sha: str, what: str) -> None:
    """下载一个文件并核验 sha256：大小先对（服务端大小不符在大量字节落地前就停），
    核验过（记账本）直接跳过；坏文件删掉重下（sha256_ok 复用 maya 的实现）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if file_verified(dst, sha):
        ok(f"{what}: 已核验，跳过")
        return
    S.download(url, dst, what)
    if dst.stat().st_size != size:
        fail(f"{dst.name}: {dst.stat().st_size:,} 字节，发布页是 {size:,}（镜像可能截断了文件）",
             "删掉这个文件重跑，或设 HF_ENDPOINT 换源")
    if file_verified(dst, sha):
        return

    def check() -> bool:
        if maya_sha256_ok(dst, sha):
            mark_verified(dst, sha)
            return True
        if maya_sha256_checked(dst, sha):      # 旧记账命中
            mark_verified(dst, sha)
            return True
        return False

    if check():
        return
    warn(f"{dst.name}: sha256 与发布值不符，删除后重下一遍 ...")
    dst.unlink(missing_ok=True)
    (dst.with_name(dst.name + ".done")).unlink(missing_ok=True)
    (dst.with_name(dst.name + ".part")).unlink(missing_ok=True)
    S.download(url, dst, what)
    if not check():
        fail(f"{dst.name}: sha256 与发布值不符（两次都不过）——文件是坏的",
             f"设 HF_ENDPOINT 换源后重跑，或删除 {dst} 所在文件夹后重来")


def gguf_ple_shard(files: list, first: Path) -> Path | None:
    """n-gram 表（per_layer_token_embd.weight）所在的 shard：第一块里就有 → None（引擎自己顺着找）；
    否则扫后续 shard 找它。GGUF 头坏了时返回 None（引擎会给出更准的错）。"""
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import gguf_reader as G
        for f in files:
            if f == first:
                continue
            try:
                if any(t.name == "per_layer_token_embd.weight" for t in G.GGUFFile(f).tensors):
                    return f
            except Exception:
                continue
    except ImportError:
        pass
    return None


# ---- 引擎/视觉编码器发现（只发现，不编译）：环境变量 → 项目构建目录 → PATH，不写死绝对路径。
# HIP 的构建目录是 build-hip（CUDA 为 build），视觉编码器在 build-vision[-hip]/bin（有些构建
# 把它和引擎放同一个目录，所以引擎目录也要查）。显式环境变量最高优先；找不到返回 None。
ENGINE_ENV = "MAYA_QWEN_EXE"
VISION_ENV = "MAYA_QWEN_VISION_EXE"
BACKEND_ENV = "MAYA_QWEN_BACKEND"        # 显式覆盖：hip/amd/rocm 或 cuda/nvidia
ENGINE_NAMES = ("strata.exe", "strata")
VISION_NAMES = ("strata-vision-hip.exe", "strata-vision-hip")


def is_hip() -> bool:
    """是否 AMD(HIP) 平台：MAYA_QWEN_BACKEND 显式覆盖 → 本机 ROCm 环境。"""
    explicit = os.environ.get(BACKEND_ENV, "").strip().lower()
    if explicit in ("hip", "amd", "rocm"):
        return True
    if explicit in ("cuda", "nvidia"):
        return False
    return bool(os.environ.get("ROCM_PATH") or os.environ.get("HIP_PATH"))


def build_dirs(hip: bool) -> tuple:
    """引擎的构建目录：HIP 先 build-hip，CUDA 先 build（另一个作为兜底）。"""
    return (ROOT / "build-hip", ROOT / "build") if hip else (ROOT / "build", ROOT / "build-hip")


def vision_dirs(hip: bool) -> tuple:
    """视觉编码器目录：先 build-vision[-hip]/bin，再引擎自己的 build_dirs。"""
    primary = ((ROOT / "build-vision-hip" / "bin", ROOT / "build-vision" / "bin") if hip
               else (ROOT / "build-vision" / "bin", ROOT / "build-vision-hip" / "bin"))
    return primary + build_dirs(hip)


def find_executable(env: str, names: tuple, fallback_dirs: tuple) -> str | None:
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


def find_engine() -> str | None:
    """strata 引擎可执行文件：MAYA_QWEN_EXE → build[-hip] → PATH（只发现，不编译）。"""
    return find_executable(ENGINE_ENV, ENGINE_NAMES, build_dirs(is_hip()))


def find_vision_engine() -> str | None:
    """视觉编码器 strata-vision[-hip]：MAYA_QWEN_VISION_EXE → build-vision*/bin → PATH。"""
    return find_executable(VISION_ENV, VISION_NAMES, vision_dirs(is_hip()))



# ============================================================ set_up_qwen：清单 → 选择 → 下载 → pack → 配置

def qwen_sizes(fam_key: str) -> list:
    """这个家族提供的尺寸名（实验性排最后，永远不做默认）。"""
    names = [m for m, d in MODELS.items() if fam_key in d.get("families", ("qwen", "swift"))]
    names.sort(key=lambda m: bool(MODELS[m].get("experimental")))
    return names


def qwen_fit(model: str, vram: float, ram: float) -> str:
    """"fits" 或 "会慢"：权重（arena_gb）对显存+内存之和（strata 的 model_fit 口径，够简单）。"""
    d = MODELS[model]
    return "fits" if vram + ram >= d["arena_gb"] * 1.07 + 16 else "会慢（部分专家读 SSD）"


def choose_qwen_family(prev: dict, yes: bool) -> str:
    """选家族：上次装的排默认；about 用 FAMILIES 的说明（TUI 上高亮时显示）。"""
    was = (prev.get("installer") or {}).get("family")
    keys = [k for k in FAMILIES if qwen_sizes(k)]
    default = keys.index(was) if was in keys else keys.index(QWEN_FAMILY_DEFAULT)
    rows = [(f"{d['title']}（{m}）" if (m := ", ".join(qwen_sizes(k))) else d["title"], d.get("by"), d.get("about"))
            for k, d in FAMILIES.items() if qwen_sizes(k)]
    pick = maya_choose("Qwen3.8-Flash-Next 的哪个版本?", ["选一个模型家族："], rows, default, yes)
    return keys[pick]


def choose_qwen_size(fam_key: str, fam: dict, vram: float, ram: float, prev: dict, yes: bool) -> str:
    """选尺寸：每档列 about、下载量、内存需求、本机是否装得下；推荐 = 本机装得下的最小档。"""
    names = qwen_sizes(fam_key)
    was = (prev.get("installer") or {}).get("qwen_quant")
    rows = []
    fits = [m for m in names if qwen_fit(m, vram, ram) == "fits"]
    for m in names:
        d = MODELS[m]
        note = f"下载 {d['download_gb']:.0f} GB，权重 {d['arena_gb']:.0f} GB"
        about = f"{d['about']}。本机: {qwen_fit(m, vram, ram)}"
        if d.get("mem_total"):
            about = f"{d['about']}。显存+内存合计 {d['ram_gb']:.0f} GB。本机: {qwen_fit(m, vram, ram)}"
        rows.append((f"{m}" + ("（推荐）" if fits and m == fits[0] else ""), note, about))
    default = names.index(was) if was in names else (names.index(fits[0]) if fits else 0)
    pick = maya_choose(f"{fam['title']} 的哪个尺寸?",
                       [f"显存 {vram:.0f} GB + 内存 {ram:.0f} GB："], rows, default, yes)
    return names[pick]


def choose_qwen_context(vram: float, prev: dict, yes: bool) -> int:
    """上下文：KV 缓存最多占显存 12% 的最大档（和 maya.qwen_recommended_context 同一规则）。"""
    args = (prev.get("args") or [])
    prev_ctx = int(args[args.index("--max-context") + 1]) if "--max-context" in args[:-1] else None
    rec = next((c for c in reversed(QWEN_CONTEXTS) if c * QWEN_KV_BYTES / 2**30 <= 0.12 * vram), QWEN_CONTEXTS[0])
    rec = prev_ctx if prev_ctx in QWEN_CONTEXTS else rec
    rows = [(f"{c // 1024}K", f"KV 缓存约 {c * QWEN_KV_BYTES / 2**30:.1f} GB 显存", None) for c in QWEN_CONTEXTS]
    pick = maya_choose("多长的上下文?", [f"推荐 {rec // 1024}K（显存 {vram:.0f} GB）："],
                       rows, QWEN_CONTEXTS.index(rec), yes)
    return QWEN_CONTEXTS[pick]


def fetch_model(a, fam_key: str, fam: dict, model: str, d: Path) -> list:
    """下载这个档的全部 shard（sha256 逐个核验），返回文件路径表（第一块在最前）。"""
    step(5, f"下载模型（{fam['title']} {model}）")
    n = model_shards(fam, model)
    files = [d / model_file(fam, model, i) for i in range(1, n + 1)]
    if not getattr(a, "yes", False) and not getattr(a, "download_model", False):
        say()
        if ask(f"下载 {fam['title']} {model}：约 {MODELS[model]['download_gb']:.0f} GB "
               f"到 {d}（断点续传，sha256 核验）?", ["y", "n"], "y", False) != "y":
            fail("没有下载模型：安装停止", "再跑一次并同意下载，或用 --models-dir 指向已有文件的文件夹")
    for i, f in enumerate(files, 1):
        repo = model_hf_repo(fam, model)
        name = f.name
        pin = (REPO_PIN_MAP.get((repo, model_revision(fam, model)), REPO_PIN_MAP.get(repo, {}))).get(name)
        if pin is None:
            fail(f"{name}: 清单里没有它的 sha256 pin", "检查 maya_patch.py 的清单（不该发生）")
        size, sha = pin
        label = f"{model} shard {i}/{n}"
        if size and f.exists() and f.stat().st_size == size and file_verified(f, sha):
            ok(f"{label}: 已就位且已核验")
            continue
        download_pinned(model_url(fam, model, name), f, size, sha, label)
    kb = sum(f.stat().st_size for f in files) / 1e6
    ok(f"{fam['title']} {model}: {kb / 1000:.1f} GB 在 {d}")
    return files


def fetch_mtp_layer(a, pack: Path, quiet_yes: bool) -> Path | None:
    """MTP 草稿层：Qwen 原 checkpoint 的 ~5 GB MTP 张量 → q2_0 GGUF → 运行时文件。
    三段产物都在 <pack>/mtp 下（src/、mtp-q2_0.gguf、rt/），跟 pack 一起按模型档位隔离；
    返回 rt 目录；离线/停止时返回 None（模型照跑，无草稿加速）。"""
    step(6, "MTP 草稿层（speculative decoding，输出约 2x 快）")
    mtp = pack / "mtp"
    rt = mtp / "rt"
    if (rt / "experts.bin").exists():
        ok(f"MTP 草稿层已建好: {rt}")
        return rt
    say("  只下载 Qwen3.8-Flash-Next 原 checkpoint 里 MTP 块的 ~5 GB 张量（tools/qwen/mtp_fetch.py，断点续传）...")
    r = S.run(qwen_tool("mtp_fetch.py", "fetch", "--out", str(mtp)), check=False)
    rc = 0 if r is None else r.returncode
    if rc != 0:
        warn(f"MTP 张量没有取到（exit {rc}，多半是网络不通）：模型照常安装，只是没有草稿加速；"
             "有网后重跑本 setup 会补上")
        return None
    say("  打包成 q2_0 的 MTP GGUF，再转成运行时文件 ...")
    gguf_out = mtp / "mtp-q2_0.gguf"
    S.run(qwen_tool("mtp_pack.py", "--src", str(mtp), "--experts", "q2_0", "--out", str(gguf_out)))
    S.run(qwen_tool("mtp_rt.py", "--gguf", str(gguf_out), "--out", str(rt)))
    ok(f"MTP 草稿层: {rt}")
    return rt


def pack_source_records(files: list) -> list:
    """sources.json 的 files 记录：必须是 list[{name,size,mtime_ns}]，maya.pack_stale() 按这个格式读。"""
    return [{"name": f.name, "size": f.stat().st_size, "mtime_ns": f.stat().st_mtime_ns} for f in files]


def read_pack_sources(pack: Path, files: list) -> dict | None:
    """读 pack 的 sources.json；dict 记账（路径 -> 大小）就地补成列表，供 maya.pack_stale() 读取。"""
    path = pack / PACK_SOURCES
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cur = rec.get("files")
    if isinstance(cur, dict):                       # dict 记账：路径 -> size，没有 mtime
        rec["files"] = [{"name": Path(k).name, "size": v,
                         "mtime_ns": Path(k).stat().st_mtime_ns if Path(k).exists() else 0}
                        for k, v in cur.items()]
        try:
            path.write_text(json.dumps(rec, indent=1), encoding="utf-8")
        except OSError:
            pass
    elif not isinstance(cur, list):
        return None
    return rec


def qwen_pack(a, fam: dict, model: str, d: Path, files: list) -> Path:
    """pack：tools/qwen/iq_pack.py 建全部张量索引 + 小数权重 + 分词器（专家与 n-gram 表留在 GGUF 里原位读）；
    经 pack_patch.py 补齐依赖后调用。源文件与工具没变时跳过重建。unsloth/gyro 走 --compat-bf16（GSQ 系原生 BF16，不需要）。"""
    step(7, "pack（引擎读模型文件用的索引）")
    pack = d / "pack"
    tools = ("pack_patch.py", "tools/qwen/iq_pack.py", "tools/qwen/strata_tokenizer.py", "tools/qwen/gguf_reader.py")
    hashes = [S.source_hash(tools)] if hasattr(S, "source_hash") else None
    if not getattr(a, "repack", False) and (pack / "index.txt").exists() and (pack / "dense.bin").exists() \
            and all((pack / f).exists() for f in PACK_FILES):
        rec = read_pack_sources(pack, files) or {}
        names = {r.get("name") for r in (rec.get("files") or [])}
        same_src = all(f.name in names for f in files)
        if same_src and (hashes is None or rec.get("tools") == hashes):
            ok(f"pack 已建好: {pack}")
            return pack
    if not os.access(d, os.W_OK):
        fail(f"{d} 不可写：pack 要写在 GGUF 旁边")
    say("  写全部张量的索引、小数权重（约 1.5 GB）和分词器（几分钟）...")
    extra = fam.get("pack_args", [])
    S.run(qwen_tool("iq_pack.py", "--gguf", str(files[0]), "--out", str(pack), *extra))
    missing = [f for f in PACK_FILES if not (pack / f).exists()]
    if missing:
        fail(f"pack 构建器没写出 {pack / missing[0]}", "原因见上面的输出")
    profile = ROOT / "data" / fam.get("profile", "expert-profile-qwen.bin")
    if profile.exists():
        shutil.copyfile(profile, pack / "expert-profile.bin")
    (pack / PACK_SOURCES).write_text(json.dumps(
        {"files": pack_source_records(files), "tools": hashes,
         "built": time.strftime("%Y-%m-%d %H:%M")}, indent=1), encoding="utf-8")
    ok(f"pack: {pack}")
    return pack


def qwen_vision(a, fam: dict, d: Path, gguf: Path, vexe: str | None, models: Path) -> dict | None:
    """配置的 "vision" 段（附件 setup.py 的放置规则）：mmproj 放 <models>/<文件名>，与家族目录平级、
    跨家族共用一份；已有同 sha 的副本直接复用（硬链接），不重复下载，最后做 sha256 核验。"""
    step(8, "看图（视觉编码器）")
    if getattr(a, "no_vision", False):
        ok("跳过（--no-vision）：模型只读文本")
        return None
    if vexe is None:
        warn("没有找到 strata-vision 可执行文件（build-vision*/bin 下）：跳过看图；"
             "编好后重跑 setup，或设 MAYA_QWEN_VISION_EXE")
        return None
    mm = fam["mmproj"]
    dst = models / mm
    repo = fam["mmproj_hf"]
    pin = REPO_PIN_MAP.get(repo, {}).get(mm)
    if pin is None:
        warn(f"清单里没有 {mm} 的 sha256 pin：跳过看图")
        return None
    size, sha = pin
    reused = False
    if not dst.exists():
        # 同 sha 的副本：其他家族/尺寸的根目录，或 <模型>/vision/ 下的那份（大小+sha 都对才算）
        places = dict.fromkeys([models / mm, *models.glob(f"*/{mm}"), *models.glob(f"*/vision/{mm}")])
        for src in places:
            if not src.is_file() or src.stat().st_size != size:
                continue
            if not (file_verified(src, sha) or maya_sha256_ok(src, sha)):
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.link(src, dst)
                mark_verified(dst, sha)
                ok(f"{mm}: 复用 {src.parent.name} 的副本（硬链接，不重复下载）")
            except OSError:                            # 跨盘：直接指过去，不复制几个 GB
                dst = src
                ok(f"{mm}: 复用 {dst}（跨盘，直接引用）")
            reused = True
            break
    if not reused and not file_verified(dst, sha):     # 已有的未核验文件交给它核验/重下
        download_pinned(mmproj_url(fam), dst, size, sha, f"视觉编码器 {mm}")
    ok(f"看图：ON —— {vexe} 配 {mm}（只在请求带图时启动，不占显存）")
    return {"exe": str(vexe), "mmproj": str(dst), "model": str(gguf), "gpu": True}


def qwen_config(a, fam_key: str, fam: dict, model: str, d: Path, pack: Path, files: list,
                ctx: int, models: Path, mtp_rt: Path | None, vision: dict | None, hip: bool,
                gpu_indices: list) -> Path:
    """maya-qwen-<家族>-<尺寸>[-hip].json + run 脚本（maya.py 改指本文件）；返回配置路径。"""
    step(9, "配置与启动脚本")
    stem = f"maya-qwen-{fam_key}-{model}" + ("-hip" if hip else "")
    cfg_path = ROOT / f"{stem}.json"
    old = maya_read_json(cfg_path)
    exe = find_engine()
    if exe is None:
        fail("找不到 strata 引擎（build/build-hip 下的 strata(.exe)，PATH 里也没有）",
             "本入口只发现引擎、不编译：先编好 strata，或设 MAYA_QWEN_EXE 指到它")
    ple = gguf_ple_shard(files, files[0])
    args = ["--pack", str(pack), "--native", str(files[0]), "--ple-gguf", str(ple or files[0]),
            "--expert-cache", "auto", "--prefill", "auto", "--spec", "4", "--spec-min-p", "0.5",
            "--max-context", str(ctx), "--kv", QWEN_KV, "--resident-experts", "--vram-reserve-mib", "700"]
    if (pack / "expert-profile.bin").exists():
        args += ["--expert-profile", str(pack / "expert-profile.bin")]
    if mtp_rt:
        args += ["--mtp", str(mtp_rt)]
    if vision:
        args.append("--vision")
    # 再跑一次 setup：上次手加的引擎开关保留（与上游 keep_args 同一名单）
    KEEP = ("--mtp-max-t", "--kv", "--vram-reserve-mib", "--pool-workers", "--experts-from-gguf", "--ple-io",
            "--expert-profile", "--expert-profile-save", "--resident-budget-gib")
    maya_keep_args(old.get("args") or [], args, KEEP)   # 就地改 args；返回值是"保留了哪些"的说明，不是 args
    port = a.port or 8080
    # 生成的 json 必须带 GPU：HIP 路径上 S.gpus()（只看 NVIDIA）为空时会落到 0 号卡，
    # 否则 gpu_list(cfg) 返回 []，server.py 不设 HIP_VISIBLE_DEVICES，引擎选卡就没有依据。
    gpu = gpu_indices or [0]
    cfg = {"exe": str(exe), "args": args, "cwd": str(ROOT), "tokenizer": str(pack / "tokenizer"),
           **({"backend": "hip"} if hip else {}),
           "model_name": fam["name"],
           "gpu": gpu,
           "lib_dirs": old.get("lib_dirs") or [], "port": port}
    if vision:
        cfg["vision"] = vision
    if a.host:
        cfg["host"] = a.host
    if a.api_key:
        cfg["api_key"] = a.api_key
    env = {**(old.get("env") or {}), **maya_parse_env(getattr(a, "env", None) or [])}
    if env:
        cfg["env"] = env
    cfg["log"] = str(cfg_path.with_suffix(".log"))
    cfg["installer"] = {"family": fam_key, "qwen_quant": model, "qwen_flash_next": True,
                        "models_dir": str(models), "model_dir": str(d),
                        "written": time.strftime("%Y-%m-%d %H:%M")}
    cfg_path.write_text(json.dumps(N.env_out(cfg), indent=1), encoding="utf-8")
    ok(f"配置: {cfg_path}")
    script = maya_write_run_script(cfg_path, port)
    note = repoint_run_script(cfg_path)          # 脚本里 maya.py → maya_patch.py（保住 strata 引擎路径）
    ok(f"启动脚本: {script.name}" + (f" —— {note}" if note else ""))
    return cfg_path


def set_up_qwen(a, prev: dict) -> Path | None:
    """Qwen3.8-Flash-Next（5 家族清单版）的完整 setup：PC 检查 → 选择 → 下载 → pack → MTP → 看图 → 配置。
    返回配置路径（main() 负责启动）；用户拒绝下载时返回 None（main 按未安装退出 0）。"""
    step(1, "检查这台 PC")
    yes = getattr(a, "yes", False)
    hip = is_hip()
    gpus = S.gpus()
    if not gpus and not hip:
        fail("没找到 NVIDIA GPU（nvidia-smi 没应答）",
             "装好 NVIDIA 驱动再跑；AMD 卡设 MAYA_QWEN_BACKEND=hip 并先编好 build-hip/strata(.exe)")
    vram = sum(g["vram_gb"] for g in gpus)
    try:
        ram, _ = maya_mem_gb()
    except Exception:
        ram = S.ram_gb()
    say(f"  显存合计 {vram:.0f} GB，内存 {ram:.0f} GB，后端 {'HIP (AMD)' if hip else 'CUDA (NVIDIA)'}")

    # 2. 选择（S.UI 在则全部走 TUI 界面）
    step(2, "你的选择")
    fam_key = choose_qwen_family(prev, yes)
    fam = FAMILIES[fam_key]
    if fam.get("license"):
        say(f"  它的许可证: {fam['license']}")
    model = choose_qwen_size(fam_key, fam, vram, ram, prev, yes)
    if qwen_fit(model, vram, ram) != "fits" and not yes:
        say(f"  注意：{model} 的权重放不进 {vram + ram:.0f} GB 的显存+内存，装不下的专家边答边从 SSD 读（会明显慢）")
        if ask("继续装它?", ["y", "n"], "y", False) != "y":
            return set_up_qwen(a, prev)          # 重问尺寸
    d = model_folder(qwen_models_dir(a), fam, model)
    ok(f"模型: {fam['title']} {model} -> {d}")
    ctx = choose_qwen_context(vram, prev, yes)
    ok(f"上下文: {ctx} tokens（KV 缓存约 {ctx * QWEN_KV_BYTES / 2**30:.1f} GB 显存）")
    want_vision = not getattr(a, "no_vision", False)
    if not getattr(a, "no_vision", False) and fam.get("vision", True):
        want_vision = ask("让模型也读图片?", ["y", "n"], "y", yes) == "y"

    # 3. 下载
    files = fetch_model(a, fam_key, fam, model, d)

    # 4. pack
    pack = qwen_pack(a, fam, model, d, files)

    # 5. MTP 草稿层（离线不阻塞）
    mtp_rt = fetch_mtp_layer(a, pack, yes)

    # 6. 看图
    vexe = find_vision_engine()
    vision = qwen_vision(a, fam, d, files[0], vexe, qwen_models_dir(a)) if want_vision else None

    # 7. 配置 + run 脚本
    return qwen_config(a, fam_key, fam, model, d, pack, files, ctx, qwen_models_dir(a),
                       mtp_rt, vision, hip, [g["index"] for g in gpus])


def qwen_models_dir(a) -> Path:
    """模型文件夹的根：--models-dir，否则 Maya-data/models（与 maya 各家族同一个地方）。"""
    return (Path(a.models_dir).expanduser().resolve() if getattr(a, "models_dir", None)
            else ROOT.parent / "Maya-data" / "models")


# ---- sha256 pin 的查找表：(repo, commit) 优先，repo 兜底（strata 的 REPO_PINS/REV_PINS 规则）
REPO_PIN_MAP = {
    "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF": ISTA_FILES,
    "ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF": SWIFT_FILES,
    "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF": CODER_FILES,
    "unsloth/Qwen3.8-Flash-Next-GGUF": {**UNSLOTH_V31_SHARDS, **UNSLOTH_SHARDS,
                                        **UNSLOTH_IQ4_XS_SHARDS, **UNSLOTH_BIG_SHARDS},
    "agentionai/Qwen3.8-Flash-Next-Gyro-GGUF": GYRO_FILES,
}
REV_PIN_MAP = {("unsloth/Qwen3.8-Flash-Next-GGUF", UNSLOTH_V31_REVISION):
               {**UNSLOTH_V31_SHARDS, **UNSLOTH_Q4_V31_SHARDS}}
REPO_PIN_MAP.update(REV_PIN_MAP)


def repoint_run_script(cfg_path: Path) -> str | None:
    """把 run 脚本改指本文件，并在参数 1 补上 maya.py（本入口的参数 1 必填）。"""
    wrapper = str(__file__)
    for name in (f"run-{cfg_path.stem}.bat", f"run-{cfg_path.stem}.sh"):
        script = ROOT / name
        if not script.is_file():
            continue
        try:
            text = script.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if wrapper in text:                          # 已改过：避免把 maya.py 再塞一遍
            return f"{name} 已经通过 maya_patch.py 启动"
        old = re.compile(re.escape(str(ROOT / "maya.py")))
        # 替换路径本身（外层引号不动），在 maya_patch.py 后接上参数 1 的 maya.py
        new = f'{wrapper}" "{ROOT / "maya.py"}'
        patched = old.sub(lambda m: new, text)      # lambda：Windows 路径的反斜杠不能当替换模板转义
        if patched == text:
            return None
        try:
            script.write_text(patched, encoding="utf-8")
        except OSError:
            continue
        return f"{name} 改为通过 maya_patch.py 启动（保住 strata 引擎路径）"
    return None

def rename_programs(*args, **kwargs) -> None:
    """maya.rename_programs 的空实现：不把 strata(.exe) 改名成 maya(.exe)。"""
    return None

def fix_config_names(cfg: dict) -> bool:
    """maya.fix_config_names 的空实现：不把配置里的 strata 路径改成 maya。返回 False = 没改过。"""
    return False

def server_command(cfg_path: Path, a) -> tuple:
    """服务器命令指向本入口（参数 1 是 serve/server.py）：子进程 exec 出的命名空间里
    替换 StrataEngine，READY 后清理引擎 working set；Qwen 显示名由加载本文件时改名。"""
    cmd, env, info = maya_server_command(cfg_path, a)
    return [cmd[0], str(__file__), *cmd[1:]], env, info

class StrataEngine(server.StrataEngine):
    """收到 READY 后清理引擎进程 working set；pid 去重，不重复清同一进程。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)    # 阻塞直到 READY（模型加载完成）
        proc = getattr(self, "proc", None)
        pid = getattr(proc, "pid", None)
        if pid is None or getattr(self, "_qwen_cleaned_pid", None) == pid:
            return
        self._qwen_cleaned_pid = pid
        try:
            script = ROOT / "tools" / "working_set_clear.py"
            cp = subprocess.run(
                [sys.executable, str(script), str(pid)],
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode:
                print(f"[qwen] working set 清理脚本退出码 {cp.returncode}: "
                      f"{cp.stderr.strip()}")
        except Exception as exc:
            print(f"[qwen] working set 清理失败: {exc}")

# ============================================================ 覆盖 exec 命名空间
# 写在 MAYA_NS（maya.py 函数的真实 globals）里：main → server_command / set_up_qwen 等
# 内部调用一律看到下面这几个版本；进程里的 maya 模块仍是原版，不产生 monkeypatch 副作用。
# 每项都先确认上游定义了这个名字才覆盖，避免上游改名/删除时凭空造出新变量。
# 每处替换只报"哪个名字已替换"：server.py 从引擎子进程的 stdout 读 READY，
# 这里 print 走自己的 stdout 不会碰到引擎的协议流。
if "rename_programs" in MAYA_NS:
    print("[qwen] MAYA_NS['rename_programs'] 已替换")
    MAYA_NS["rename_programs"] = rename_programs
if "fix_config_names" in MAYA_NS:
    print("[qwen] MAYA_NS['fix_config_names'] 已替换")
    MAYA_NS["fix_config_names"] = fix_config_names
if "set_up_qwen" in MAYA_NS:
    print("[qwen] MAYA_NS['set_up_qwen'] 已替换")
    MAYA_NS["set_up_qwen"] = set_up_qwen
if "server_command" in MAYA_NS:
    print("[qwen] MAYA_NS['server_command'] 已替换")
    MAYA_NS["server_command"] = server_command
if "QWEN" in MAYA_NS:
    print("[qwen] MAYA_NS['QWEN'] 已替换")
    MAYA_NS["QWEN"] = "Qwen-3.8-Flash-Next"
if "HF" in MAYA_NS:
    print("[qwen] MAYA_NS['HF'] 已替换")
    MAYA_NS["HF"] = f"{hf_endpoint()}/{{repo}}/resolve/{{revision}}/{{path}}"

# Q 是 exec 时 maya.py 导入为 Q 的那份共享量化表模块（serve.server 也导入它）。
# 改名写在 MAYA_NS["Q"] 上，既走 exec 命名空间、又是进程级副作用。
# 同样先确认上游有这张表和这个 family，缺失时不新建。
if "Q" in MAYA_NS and hasattr(MAYA_NS["Q"], "MODEL") and "qwen" in MAYA_NS["Q"].MODEL:
    print("[qwen] Q.MODEL['qwen'] 已替换")
    MAYA_NS["Q"].MODEL["qwen"] = "Qwen-3.8-Flash-Next"
if "Q" in MAYA_NS and hasattr(MAYA_NS["Q"], "SHOWN") and "qwen" in MAYA_NS["Q"].SHOWN:
    print("[qwen] Q.SHOWN['qwen'] 已替换")
    MAYA_NS["Q"].SHOWN["qwen"] = "Qwen-3.8-Flash-Next"

if "maya_quants" in MAYA_NS and hasattr(MAYA_NS["maya_quants"], "MODEL") and "qwen" in MAYA_NS["maya_quants"].MODEL:
    print("[qwen] maya_quants.MODEL['qwen'] 已替换")
    MAYA_NS["maya_quants"].MODEL["qwen"] = "Qwen-3.8-Flash-Next"
if "maya_quants" in MAYA_NS and hasattr(MAYA_NS["maya_quants"], "SHOWN") and "qwen" in MAYA_NS["maya_quants"].SHOWN:
    print("[qwen] maya_quants.SHOWN['qwen'] 已替换")
    MAYA_NS["maya_quants"].SHOWN["qwen"] = "Qwen-3.8-Flash-Next"

if "StrataEngine" in MAYA_NS:
    print("[qwen] MAYA_NS['StrataEngine'] 已替换")
    MAYA_NS["StrataEngine"] = StrataEngine

try:
    sys.exit(MAYA_NS["main"]())
except KeyboardInterrupt:
    sys.exit(1)
