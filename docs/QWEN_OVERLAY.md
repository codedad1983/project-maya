# Qwen 配置外挂使用说明

两个入口共用 `tools/qwen_overlay.py` 里内嵌的 `RULES` 字典，没有单独的规则文件。
**原始代码零改动**：`maya.py`、`serve/`、`tools/` 已有文件一行未改。

外挂属于本项目，文件放在项目内（`maya-qwen.py`、`tools/qwen_overlay.py`、
`tools/test_qwen_overlay.py`、本文档）。`.tools/` 只放项目范围以外的工具
（Python 运行时、下载的安装包等）。

## 1. 规则（调用即生效）

规则直接写在 `tools/qwen_overlay.py` 顶部的 `RULES` 字典里，没有 `enabled` 开关：
**调用了外挂入口就会生效**（`maya-qwen.py` 做 setup，或执行
`python tools/qwen_overlay.py apply`）；不调用则完全透明，不需要配置开关。
按需修改下面的覆盖项即可：

- `match`：受影响的 config stem。默认 `maya-cyber-frost` / `maya-qwen-ud-iq2_xs`，
  带 `-hip` 后缀的会自动匹配同名基础 stem。别加其他家族的名字。
- `exe`：整体替换引擎路径。默认 `{ENGINE}`，表示**程序化发现**引擎，不在代码里写死路径。
  发现顺序：`MAYA_QWEN_EXE` 环境变量 → 项目内构建目录 → `PATH`。也可用 `{ROOT}`（项目根）、
  `{stem}`（配置名）、`{ENGINE_DIR}`（引擎所在目录）、`{VISION}` 占位符，或直接写字符串覆盖。
  原配置**有** `exe` 时：发现到 `strata` / `strata.exe` 就替换，发现不到保持原样；
  原配置本来没有 `exe` 则不补，不报错也不中止 setup。
- `vision.exe`：替换视觉编码器路径，默认 `{VISION}`（环境变量 `MAYA_QWEN_VISION_EXE`
  最高优先，其后依次找 `build-vision[-hip]/bin/` 和引擎的构建目录 `build[-hip]/`——
  有些构建把视觉编码器和引擎放在同一个目录）。原配置**有** `vision.exe` 时同样：
  发现到 `strata-vision-hip` / `strata-vision-hip.exe` 就替换，发现不到保持原样；
  原配置没有 `vision` 段或没有 `vision.exe` 则不补。删掉这个键就不动它。
  `vision.exe` 的替换与 args 里的 `--vision` 无关。
- `env`：合并进配置的 env；当前为空，不往配置里塞示例变量。
- `args.canonical`：权威 flag 清单，按 Strata 生成的 `strata-swift-iq3_s.json`
  对齐（`setup.py` 调用 `strata_control/setup_config.py`）。只作用于 `args`，不碰其他字段：
  - **重叠保留**：清单里已有且原配置也有的 flag，值一律保持 project-maya 写的原样
    （`--pack` / `--native` / `--ple-gguf` / `--expert-profile` / `--mtp` 的路径，
    `--max-context`、`--kv`、`--vram-reserve-mib` 的数值都不覆盖）；
  - **缺失补充**：原配置没有的按 setup 默认值补上 `--expert-cache auto`、`--prefill auto`、
    `--spec 4`、`--spec-min-p 0.5`、`--kv int8`、`--resident-experts`、
    `--vram-reserve-mib 700`；路径类 flag 没有默认值，缺失时不补，绝不凭空造路径；
    `--vision` 是例外：只看原配置的 args，有就保留、没有就不加，与 `vision` 段无关；
  - **多余删除**：清单外的 flag（如项目原版的 `--ple-io`、旧的 `--kv-resident`、
    `--resident-budget-gib`、`--mmap-experts`、`--mtp-max-t`）连同其值一起删除，重复项只留第一组；
  - **顺序**：最终按清单排列：`--pack` / `--native` / `--ple-gguf` / `--expert-profile` /
    `--expert-cache` / `--prefill` / `--spec` / `--spec-min-p` / `--mtp` / `--max-context` /
    `--kv` / `--resident-experts` / `--vision` / `--vram-reserve-mib`。

引擎放在任意位置时，启动前设一次环境变量即可，无需改规则代码：

```
export MAYA_QWEN_EXE="$HOME/engines/strata"
export MAYA_QWEN_VISION_EXE="$HOME/engines/strata-vision-hip"   # 可选
```

环境变量既可以是可执行文件本身，也可以是它所在的目录。

### AMD（HIP）平台的构建目录

与源项目一致：AMD 后端的引擎放在 `build-hip/`（CUDA 在 `build/`），配置里有
`"backend": "hip"` 且文件名带 `-hip`；视觉编码器在 `build-vision/bin/`，切过后端时
源项目会把旧目录挪成 `build-vision-hip/`。外挂按同一组信号判断平台、决定优先查找哪个目录：

1. `MAYA_QWEN_BACKEND=hip|amd|rocm`（或 `cuda|nvidia`）——显式覆盖，最高优先；
2. 配置里的 `backend` 字段，或配置名以 `-hip` 结尾；
3. 本机存在 `ROCM_PATH` / `HIP_PATH` 环境变量。

视觉编码器除了 `build-vision[-hip]/bin/`，也会在引擎的 `build[-hip]/` 里找一次。
另一后端的目录仍会作为兜底查找，不会改错平台的二进制。判断只影响**发现目录**，
不调用任何 GPU 工具；显式 `MAYA_QWEN_EXE` / `MAYA_QWEN_VISION_EXE` 始终优先。

## 2. 选一种调用方式（调用即生效）

### 模式二：wrapper（setup 时自动生成就带覆盖）

用 `maya-qwen.py` 代替 `maya.py` 做安装：

```
python maya-qwen.py --model qwen-3.8-flash-next ...
```

它调用原版 `maya.main()`，唯一区别是 `write_config_qwen` 写盘后自动应用规则，
所以生成的 `maya-cyber-frost.json` 就已经是覆盖后的内容，run 脚本随后基于它启动。
配套生成的 `run-maya-cyber-frost.sh`（`.bat`）会被自动改指 `maya-qwen.py`，
所以从 run 脚本启动也带着启动保护（见下一节）。这一步改的是生成物，不是原始代码。

### 为什么启动也要走 wrapper

v1.1.16 把项目从 Strata 改名为 Maya，`maya.py` 用
`OLD_NAMES = {"strata": "maya", "strata-vision": "maya-vision", ...}` 做迁移，而**每次启动**
`server_command()` 都跑一遍：

1. `rename_programs()` 把 `build[-hip]/strata(.exe)` 物理改名成 `maya(.exe)`；
2. `fix_config_names()` 把配置里的 strata 路径改成 maya 路径（旁边有 `maya(.exe)` 时）；
3. 然后写回 json —— 外挂刚写好的 `exe` 就这样被覆盖回去。

本外挂的引擎名正是 `strata`，与这张迁移表撞名。`maya-qwen.py` 把这两个函数替换成空实现
（`noop_rename_programs` / `noop_fix_config_names`）停掉迁移：不挪二进制、不改配置，
原版看到"配置没被改过"也就不再写盘。`fix_config_names` 返回 `False` 正是这个意思。

因此：
- 从 `maya-qwen.py`（或改指它的 run 脚本）启动 → 迁移已停掉，`exe` 稳定保持 strata；
- 从 `maya.py` 启动 → 没有任何包装层，`exe` 会被改回 `maya(.exe)`；
- 需要恢复迁移时，`maya-qwen.py` 里留了 `_original_rename_programs` /
  `_original_fix_config_names` 可以拿回原版实现。

### 模式三：手动后处理（对已有配置改）

```
python tools/qwen_overlay.py apply --dry-run     # 预览，不写盘
python tools/qwen_overlay.py apply               # 实际写入
python tools/qwen_overlay.py apply --config maya-cyber-frost-hip.json
```

只扫描项目根下的 Qwen 配置，其他家族不碰。每次 setup 后跑一次即可。

## 3. 验证

在项目根目录、任意装有项目依赖的 Python 3 环境下执行：

```
python -m unittest tools.test_qwen_overlay -v
python -m unittest tools.test_setup_qwen tools.test_maya_quants
```

测试需要项目的 Python 依赖（`numpy`、`jinja2`、`regex`、`pyyaml`、`tqdm`、`psutil`、
`jsonschema`），与项目 CI 的要求一致；外挂本身只用标准库。

## 4. 已知边界

- 无 GPU / 无 nvcc，本机不验证推理正确性；发现不到规定的可执行文件名时配置保持原样、
  setup 继续，问题要到启动引擎时才暴露；找到路径后也不验证它能否真正启动。
- 改名迁移是在 `maya-qwen.py` 里**全局停掉**的（不区分模型家族）：走这个入口时，
  v1.1.16 之前装的其他家族老配置不会自动从 strata 改名迁移过来。本项目按你的要求
  不需要这层老版本兼容。
- `maya-qwen.py` 的 `_make_config_wrapper` 用 `*args, **kwargs` 透传；
  上游改 `write_config_qwen` 签名时通常无需改。
- 上游若改了 Qwen 配置的文件名，`qwen_overlay.STEMS` 与 `RULES["match"]` 要同步；有测试覆盖会暴露。
