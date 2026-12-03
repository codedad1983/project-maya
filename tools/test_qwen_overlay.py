"""tools/test_qwen_overlay.py - tools/qwen_overlay.py 与 maya-qwen.py 的测试。

这里验证：规则内嵌在 qwen_overlay.py 的 RULES 里、
只在 Qwen 的两个 config 上生效、
exe/args/env/vision 的覆盖语义、坏规则不破坏配置、CLI 的 dry-run、
以及 wrapper 确实在 write_config_qwen 写盘后应用了规则。

    python -m unittest tools.test_qwen_overlay -v
"""
import importlib.util
import json
import shutil
import sys
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import qwen_overlay as O  # noqa: E402


_WRAPPER_CACHE = {}


def load_wrapper():
    """maya-qwen.py 文件名带连字符，按路径加载成模块；全测试共享一份。"""
    if "m" not in _WRAPPER_CACHE:
        spec = importlib.util.spec_from_file_location("maya_qwen_under_test", ROOT / "maya-qwen.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _WRAPPER_CACHE["m"] = m
    return _WRAPPER_CACHE["m"]


def fresh_maya():
    """加载一份未覆盖的 maya.py，供测试上游函数的原始行为。"""
    spec = importlib.util.spec_from_file_location("maya_clean_for_test", ROOT / "maya.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


RULES = {"match": ["maya-cyber-frost", "maya-qwen-ud-iq2_xs"],
         "exe": "D:/my/maya-qwen.exe",
         "env": {"MY_TOKEN": "secret"},
         "args": {"canonical": [{"flag": "--pack"}, {"flag": "--native"},
                                {"flag": "--kv", "default": "q8_0"},
                                {"flag": "--spec", "default": "8"},
                                {"flag": "--my-flag", "default": "v"}]},
         "vision": {"exe": "D:/my/vision.exe"}}


def cfg_sample():
    return {"exe": str(ROOT / "build" / "maya"),
            "args": ["--pack", "/m", "--native", "/m/x.gguf", "--kv", "int8",
                     "--ple-io", "mmap", "--max-context", "65536", "--vision"],
            "env": {"MAYA_THREADS": "8"},
            "vision": {"exe": str(ROOT / "build-vision" / "bin" / "maya-vision")}}


class Apply(unittest.TestCase):
    def test_replaces_exe_env_vision_and_canonical_args(self):
        new, changes = O.apply(cfg_sample(), "maya-cyber-frost", RULES)
        self.assertEqual(new["exe"], "D:/my/maya-qwen.exe")
        self.assertEqual(new["vision"]["exe"], "D:/my/vision.exe")
        self.assertEqual(new["env"], {"MAYA_THREADS": "8", "MY_TOKEN": "secret"})
        # 重叠的 --kv 保留原值 int8，缺失的 --spec/--my-flag 补上，清单外的参数删除
        self.assertEqual(new["args"], ["--pack", "/m", "--native", "/m/x.gguf", "--kv", "int8",
                                       "--spec", "8", "--my-flag", "v"])
        self.assertEqual(len(changes), 4)

    def test_hip_suffix_matches_the_same_base_stem(self):
        new, changes = O.apply(cfg_sample(), "maya-cyber-frost-hip", RULES)
        self.assertTrue(changes)
        self.assertEqual(new["exe"], "D:/my/maya-qwen.exe")

    def test_other_families_are_untouched(self):
        for stem in ("maya-ds4", "maya-hy4-flash", "maya-inkling-2-mini", "maya-cyber-frost-extra"):
            with self.subTest(stem=stem):
                cfg = cfg_sample()
                new, changes = O.apply(cfg, stem, RULES)
                self.assertEqual(changes, [])
                self.assertEqual(new, cfg)

    def test_placeholders(self):
        rules = {"exe": "{ROOT}/engines/{stem}.exe"}
        new, _ = O.apply({"exe": "old"}, "maya-cyber-frost-hip", rules)
        self.assertEqual(new["exe"], str(ROOT / "engines" / "maya-cyber-frost-hip.exe"))

    def test_apply_does_not_mutate_input(self):
        cfg = cfg_sample()
        O.apply(cfg, "maya-cyber-frost", RULES)
        self.assertEqual(cfg, cfg_sample())

    def test_idempotent(self):
        first, _ = O.apply(cfg_sample(), "maya-cyber-frost", RULES)
        second, changes = O.apply(first, "maya-cyber-frost", RULES)
        self.assertEqual(second, first)
        self.assertEqual(changes, [])

    def test_change_log_shows_old_and_new_env_value(self):
        _, changes = O.apply({"args": [], "env": {"K": "old"}}, "maya-cyber-frost",
                             {"env": {"K": "new"}})
        self.assertIn("env.K: 'old' -> 'new'", changes)

    def test_env_bool_values_become_on_off(self):
        new, _ = O.apply({"args": []}, "maya-cyber-frost", {"env": {"B": False, "C": True}})
        self.assertEqual(new["env"], {"B": "off", "C": "on"})
        self.assertEqual(new["args"], [])


class EngineDiscovery(unittest.TestCase):
    """引擎目录程序化发现：环境变量 → 项目 build → PATH；不写死绝对路径。"""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.env_keys = (O.ENGINE_ENV, O.VISION_ENV, O.BACKEND_ENV, "ROCM_PATH", "HIP_PATH", "PATH")
        self.saved = {k: os.environ.get(k) for k in self.env_keys}
        for k in self.env_keys[:-1]:                 # 平台信号也要清掉，测试才能跨机器复现
            os.environ.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_explicit_env_exe_wins(self):
        exe = self.d / O.ENGINE_NAMES[0]
        exe.touch()
        with patch.dict(os.environ, {O.ENGINE_ENV: str(exe), O.VISION_ENV: ""}):
            self.assertEqual(O.engine_exe(), str(exe))

    def test_env_may_point_to_directory(self):
        exe = self.d / O.ENGINE_NAMES[-1]
        exe.touch()
        with patch.dict(os.environ, {O.ENGINE_ENV: str(self.d)}):
            self.assertEqual(O.engine_exe(), str(exe))

    def test_project_build_is_discovered_without_env(self):
        fake_root = self.d / "proj"
        exe = fake_root / "build" / O.ENGINE_NAMES[-1]
        exe.parent.mkdir(parents=True)
        exe.touch()
        with patch.object(O, "ROOT", fake_root), \
                patch.dict(os.environ, {O.ENGINE_ENV: "", "PATH": ""}):
            self.assertEqual(O.engine_exe(), str(exe))

    def test_path_is_last_resort(self):
        # shutil.which 在 Windows 依赖 PATHEXT，故用带 .exe 的名字
        exe = self.d / O.ENGINE_NAMES[0]
        exe.touch()
        with patch.dict(os.environ, {O.ENGINE_ENV: "", "PATH": str(self.d)}), \
                patch.object(O, "ROOT", self.d / "no-such-root"):
            self.assertEqual(O.engine_exe(), str(exe.resolve()))

    def test_unresolved_engine_leaves_exe_untouched(self):
        with patch.dict(os.environ, {O.ENGINE_ENV: "", "PATH": ""}), \
                patch.object(O, "ROOT", self.d / "no-such-root"):
            self.assertIsNone(O.engine_exe())
            cfg = cfg_sample()
            new, changes = O.apply(cfg, "maya-cyber-frost", {"exe": "{ENGINE}"})
            self.assertEqual(new, cfg)
            self.assertEqual(changes, [])

    def test_unresolved_engine_is_ok_when_config_has_no_exe(self):
        with patch.dict(os.environ, {O.ENGINE_ENV: "", "PATH": ""}), \
                patch.object(O, "ROOT", self.d / "no-such-root"):
            new, changes = O.apply({"args": []}, "maya-cyber-frost", {"exe": "{ENGINE}"})
            self.assertEqual(new, {"args": []})
            self.assertEqual(changes, [])

    def test_engine_placeholder_uses_discovered_exe(self):
        exe = self.d / O.ENGINE_NAMES[-1]
        exe.touch()
        with patch.dict(os.environ, {O.ENGINE_ENV: str(exe)}):
            new, changes = O.apply({"exe": "old"}, "maya-cyber-frost", {"exe": "{ENGINE}"})
        self.assertEqual(new["exe"], str(exe))
        self.assertEqual(len(changes), 1)


class PlatformDirs(unittest.TestCase):
    """AMD(HIP) 平台目录名参照源项目：build-hip / build，视觉 build-vision-hip/bin。"""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.env_keys = (O.ENGINE_ENV, O.VISION_ENV, O.BACKEND_ENV, "ROCM_PATH", "HIP_PATH", "PATH")
        self.saved = {k: os.environ.get(k) for k in self.env_keys}
        for k in self.env_keys[:-1]:                 # 清掉显式路径与平台信号（PATH 在用例里按需清空）
            os.environ.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _touch(self, rel: Path) -> Path:
        p = self.d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
        return p

    def test_hip_config_selects_build_hip(self):
        exe = self._touch(Path("build-hip") / O.ENGINE_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.engine_exe({"backend": "hip"}, "maya-cyber-frost"), str(exe))

    def test_cuda_config_selects_build(self):
        exe = self._touch(Path("build") / O.ENGINE_NAMES[-1])
        self._touch(Path("build-hip") / O.ENGINE_NAMES[-1])   # 两个都在时 CUDA 必须用 build
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.engine_exe({}, "maya-cyber-frost"), str(exe))

    def test_hip_filename_suffix_selects_build_hip(self):
        exe = self._touch(Path("build-hip") / O.ENGINE_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.engine_exe({}, "maya-cyber-frost-hip"), str(exe))

    def test_rocm_env_signals_amd(self):
        exe = self._touch(Path("build-hip") / O.ENGINE_NAMES[-1])
        with patch.object(O, "ROOT", self.d), \
                patch.dict(os.environ, {"ROCM_PATH": "/rocm", "PATH": ""}):
            self.assertTrue(O.is_hip())
            self.assertEqual(O.engine_exe(), str(exe))

    def test_explicit_backend_overrides_rocm_env(self):
        exe = self._touch(Path("build") / O.ENGINE_NAMES[-1])
        with patch.object(O, "ROOT", self.d), \
                patch.dict(os.environ, {"ROCM_PATH": "/rocm", O.BACKEND_ENV: "cuda", "PATH": ""}):
            self.assertFalse(O.is_hip({"backend": "hip"}, "maya-cyber-frost-hip"))
            self.assertEqual(O.engine_exe(), str(exe))

    def test_hip_vision_selects_build_vision_hip(self):
        exe = self._touch(Path("build-vision-hip") / "bin" / O.VISION_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.vision_exe({"backend": "hip"}), str(exe))

    def test_vision_falls_back_to_hip_engine_build_dir(self):
        exe = self._touch(Path("build-hip") / O.VISION_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.vision_exe({"backend": "hip"}), str(exe))

    def test_vision_falls_back_to_cuda_engine_build_dir(self):
        exe = self._touch(Path("build") / O.VISION_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(O.vision_exe({}), str(exe))

    def test_apply_uses_config_backend_for_placeholders(self):
        self._touch(Path("build-hip") / O.ENGINE_NAMES[-1])
        with patch.object(O, "ROOT", self.d), patch.dict(os.environ, {"PATH": ""}):
            new, changes = O.apply({"exe": "old", "backend": "hip"}, "maya-cyber-frost",
                                   {"exe": "{ENGINE}"})
        self.assertEqual(new["exe"], str(self.d / "build-hip" / O.ENGINE_NAMES[-1]))
        self.assertEqual(len(changes), 1)


class RulesAndFiles(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        # 默认 RULES 会把 exe / vision.exe 换成发现到的 Strata 可执行文件；
        # 这里造一对可发现的假二进制，让用例不依赖本机是否真的装了 Strata。
        self.engine = self.d / O.ENGINE_NAMES[-1]
        self.vision = self.d / O.VISION_NAMES[-1]
        self.engine.touch()
        self.vision.touch()
        env = patch.dict(os.environ, {O.ENGINE_ENV: str(self.engine),
                                      O.VISION_ENV: str(self.vision)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_rules_are_embedded_no_json_file(self):
        self.assertIsInstance(O.RULES, dict)
        self.assertFalse((ROOT / "tools" / "qwen-overlay.json").exists())

    def test_load_rules_returns_the_rules(self):
        self.assertIs(O.load_rules(), O.RULES)
        self.assertEqual(O.load_rules({}), {})

    def test_non_dict_rules_raise_overlay_error(self):
        for bad in (None, "bad", []):
            with self.subTest(bad=bad), patch.object(O, "RULES", bad):
                with self.assertRaises(O.OverlayError):
                    O.load_rules()

    def test_default_rules_apply_without_explicit_rules(self):
        cfg = self.d / "maya-cyber-frost.json"
        cfg.write_text(json.dumps(cfg_sample()), encoding="utf-8")
        self.assertTrue(O.apply_file(cfg))          # 不传 rules，用模块内嵌 RULES 即可生效
        self.assertIn("--spec-min-p", json.loads(cfg.read_text())["args"])

    def test_default_args_match_attachment_flag_set(self):
        # 与 Strata 生成的 strata-swift-iq3_s.json 一致：重叠保留原值、缺失补齐、多余删除，
        # 顺序按 setup。附件里的机器专属路径绝不写进规则。
        new, _ = O.apply(cfg_sample(), "maya-cyber-frost", O.RULES)
        self.assertEqual(new["args"],
                         ["--pack", "/m", "--native", "/m/x.gguf", "--expert-cache", "auto",
                          "--prefill", "auto", "--spec", "4", "--spec-min-p", "0.5",
                          "--max-context", "65536", "--kv", "int8", "--resident-experts",
                          "--vision", "--vram-reserve-mib", "700"])
        self.assertEqual(new["env"], cfg_sample()["env"])   # 示例占位 env 已删除

    def test_canonical_keeps_overlapping_values_untouched(self):
        cfg = cfg_sample()
        cfg["args"] = ["--pack", "my/pack", "--native", "my/q.gguf", "--spec", "8",
                       "--kv", "q8_0", "--max-context", "131072", "--vram-reserve-mib", "1024"]
        new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertIn(["--spec", "8"], [new["args"][i:i + 2]
                                        for i in range(len(new["args"]) - 1)])
        self.assertIn("--kv", new["args"])
        self.assertEqual(new["args"][new["args"].index("--kv") + 1], "q8_0")
        self.assertEqual(new["args"][new["args"].index("--max-context") + 1], "131072")
        self.assertEqual(new["args"][new["args"].index("--vram-reserve-mib") + 1], "1024")

    def test_canonical_drops_extras_and_adds_missing(self):
        cfg = cfg_sample()
        cfg["args"] = ["--pack", "/m", "--kv", "int8", "--kv-resident", "32768",
                       "--resident-budget-gib", "20", "--mmap-experts", "--ple-io", "ram",
                       "--mtp-max-t", "1", "--vision"]
        new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        for extra in ("--kv-resident", "--resident-budget-gib", "--mmap-experts",
                      "--ple-io", "--mtp-max-t"):
            self.assertNotIn(extra, new["args"])
        self.assertIn("--spec-min-p", new["args"])
        self.assertIn("--resident-experts", new["args"])
        self.assertIn("--vram-reserve-mib", new["args"])

    def test_canonical_never_invents_paths(self):
        new, _ = O.apply({"args": ["--kv", "int8"]}, "maya-cyber-frost", O.RULES)
        for path_flag in ("--pack", "--native", "--ple-gguf", "--expert-profile", "--mtp"):
            self.assertNotIn(path_flag, new["args"])

    def test_canonical_drops_duplicate_flags_and_is_idempotent(self):
        cfg = {"args": ["--kv", "int8", "--kv", "q8_0", "--vision", "--vision"],
               "vision": {"exe": "old"}}
        first, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertEqual(first["args"].count("--kv"), 1)
        self.assertEqual(first["args"].count("--vision"), 1)
        second, changes = O.apply(first, "maya-cyber-frost", O.RULES)
        self.assertEqual(second, first)
        self.assertEqual(changes, [])

    def test_missing_engine_keeps_original_exe(self):
        with patch.dict(os.environ, {O.ENGINE_ENV: str(self.d / "no-engine")}):
            new, changes = O.apply(cfg_sample(), "maya-cyber-frost", O.RULES)
        self.assertEqual(new["exe"], cfg_sample()["exe"])
        self.assertFalse(any(c.startswith("exe:") for c in changes))
        self.assertIn("--spec-min-p", new["args"])   # exe 不动，args 照常收敛

    def test_missing_vision_binary_keeps_original_vision_exe(self):
        with patch.dict(os.environ, {O.VISION_ENV: str(self.d / "no-vision")}):
            new, changes = O.apply(cfg_sample(), "maya-cyber-frost", O.RULES)
        self.assertEqual(new["vision"]["exe"], cfg_sample()["vision"]["exe"])
        self.assertFalse(any(c.startswith("vision.exe:") for c in changes))

    def test_no_exe_is_not_added(self):
        cfg = {"args": ["--kv", "int8"]}
        new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertNotIn("exe", new)

    def test_no_vision_exe_is_not_added(self):
        cfg = {"args": ["--vision"], "vision": {"mmproj": "m.gguf"}}
        new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertNotIn("exe", new["vision"])

    def test_vision_flag_is_independent_of_vision_section(self):
        # --vision 只看原配置 args：有就原样保留，与 vision 段和 vision 二进制都无关
        cfg = {"exe": cfg_sample()["exe"], "args": ["--pack", "/m", "--vision"]}
        with patch.dict(os.environ, {O.VISION_ENV: str(self.d / "no-vision")}):
            new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertNotIn("vision", new)
        self.assertIn("--vision", new["args"])

    def test_vision_flag_is_not_added_when_absent(self):
        cfg = {"exe": cfg_sample()["exe"], "args": ["--pack", "/m"],
               "vision": {"exe": "old"}}
        new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertNotIn("--vision", new["args"])
        self.assertEqual(new["vision"]["exe"], str(self.vision))

    def test_vision_section_without_exe_keeps_vision_flag_and_needs_no_vision_binary(self):
        cfg = {"exe": cfg_sample()["exe"], "args": ["--vision"], "vision": {"mmproj": "m.gguf"}}
        with patch.dict(os.environ, {O.VISION_ENV: str(self.d / "no-vision")}):
            new, _ = O.apply(cfg, "maya-cyber-frost", O.RULES)
        self.assertIn("--vision", new["args"])
        self.assertNotIn("exe", new["vision"])

    def test_cli_reports_overlay_error(self):
        with patch.object(O, "apply_file", side_effect=O.OverlayError("bad rules")), \
                patch.object(O, "configs", return_value=[Path("maya-cyber-frost.json")]):
            self.assertEqual(O.main(["apply"]), 1)

    def test_bad_match_raises_overlay_error(self):
        with patch.object(O, "RULES", {"match": "maya-cyber-frost"}):
            with self.assertRaises(O.OverlayError):
                O.load_rules()

    def test_apply_file_writes_only_matching_config(self):
        with patch.object(O, "RULES", RULES):
            cfg = self.d / "maya-cyber-frost.json"
            cfg.write_text(json.dumps(cfg_sample()), encoding="utf-8")
            other = self.d / "maya-ds4.json"
            other.write_text(json.dumps(cfg_sample()), encoding="utf-8")

            self.assertTrue(O.apply_file(cfg))
            self.assertEqual(json.loads(cfg.read_text())["exe"], "D:/my/maya-qwen.exe")
            self.assertEqual(O.apply_file(other), [])
            self.assertEqual(json.loads(other.read_text())["exe"], cfg_sample()["exe"])

    def test_dry_run_does_not_write(self):
        with patch.object(O, "RULES", RULES):
            cfg = self.d / "maya-cyber-frost.json"
            cfg.write_text(json.dumps(cfg_sample()), encoding="utf-8")
            changes = O.apply_file(cfg, dry_run=True)
            self.assertTrue(changes)
            self.assertEqual(json.loads(cfg.read_text()), cfg_sample())

    def test_broken_json_is_left_untouched(self):
        with patch.object(O, "RULES", RULES):
            cfg = self.d / "maya-cyber-frost.json"
            cfg.write_text("{not json", encoding="utf-8")
            self.assertEqual(O.apply_file(cfg), [])
            self.assertEqual(cfg.read_text(), "{not json")

    def test_configs_only_lists_qwen_stems(self):
        for name in ("maya-cyber-frost.json", "maya-cyber-frost-hip.json",
                     "maya-qwen-ud-iq2_xs.json", "maya-ds4.json"):
            (self.d / name).write_text("{}", encoding="utf-8")
        got = {p.name for p in O.configs(self.d)}
        self.assertEqual(got, {"maya-cyber-frost.json", "maya-cyber-frost-hip.json",
                               "maya-qwen-ud-iq2_xs.json"})

    def test_cli_apply_and_dry_run(self):
        with patch.object(O, "RULES", RULES):
            cfg = self.d / "maya-cyber-frost.json"
            cfg.write_text(json.dumps(cfg_sample()), encoding="utf-8")
            self.assertEqual(O.main(["apply", "--config", str(cfg), "--dry-run"]), 0)
            self.assertEqual(json.loads(cfg.read_text()), cfg_sample())
            self.assertEqual(O.main(["apply", "--config", str(cfg)]), 0)
        self.assertEqual(json.loads(cfg.read_text())["exe"], "D:/my/maya-qwen.exe")


class MigrationDisabled(unittest.TestCase):
    """maya.py v1.1.16 的 Strata→Maya 改名迁移会在每次启动覆盖 exe：wrapper 把两个函数换成空实现。"""

    def setUp(self):
        self.m = load_wrapper()
        self.maya = self.m.maya
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.build = self.d / "build"
        self.build.mkdir()

    def test_all_three_are_overwritten(self):
        self.assertIs(self.maya.rename_programs, self.m.noop_rename_programs)
        self.assertIs(self.maya.fix_config_names, self.m.noop_fix_config_names)
        self.assertIs(self.maya.write_config_qwen, self.m.write_config_qwen)
        # 上游实现在覆盖前存成模块变量，供覆盖版直接调用
        original = self.m.maya_write_config_qwen
        self.assertEqual(original.__name__, "write_config_qwen")
        self.assertIsNot(original, self.maya.write_config_qwen)

    def test_write_config_qwen_calls_the_saved_upstream_directly(self):
        calls = []
        cfg_path = Path("x.json")

        def upstream(*args, **kwargs):
            calls.append((args, kwargs))
            return cfg_path

        with patch.object(self.m, "maya_write_config_qwen", upstream), \
                patch.object(self.m.O, "apply_file", return_value=[]):
            self.assertIs(self.m.write_config_qwen("a", b=2), cfg_path)
        self.assertEqual(calls, [(("a",), {"b": 2})])       # 参数原样透传
        self.assertIs(self.maya.write_config_qwen, self.m.write_config_qwen)

    def test_noops_replace_maya_functions(self):
        self.assertIs(self.maya.rename_programs, self.m.noop_rename_programs)
        self.assertIs(self.maya.fix_config_names, self.m.noop_fix_config_names)
        self.assertIsNot(self.maya.rename_programs, fresh_maya().rename_programs)
        self.assertIsNot(self.maya.fix_config_names, fresh_maya().fix_config_names)

    def test_rename_programs_noop_moves_nothing(self):
        engine = self.build / "strata.exe"
        engine.write_text("binary", encoding="utf-8")
        (self.build / "strata-ds4.exe").write_text("binary", encoding="utf-8")
        with patch.object(self.maya, "ROOT", self.d), \
                patch.object(self.maya, "VBUILD", self.d / "build-vision"):
            self.assertIsNone(self.maya.rename_programs())
        self.assertTrue(engine.is_file())                        # 没被改名
        self.assertTrue((self.build / "strata-ds4.exe").is_file())
        self.assertFalse((self.build / "maya.exe").exists())     # 也没生成 maya.exe

    def test_fix_config_names_noop_keeps_the_strata_path(self):
        engine = self.build / "strata.exe"
        engine.write_text("binary", encoding="utf-8")
        (self.build / "maya.exe").write_text("binary", encoding="utf-8")   # 原版会命中这一对
        cfg = {"exe": str(engine), "vision": {"exe": str(engine)}, "args": []}
        with patch.object(self.maya, "ROOT", self.d):
            self.assertFalse(self.maya.fix_config_names(cfg))    # False：原版因而不写盘
        self.assertEqual(cfg["exe"], str(engine))
        self.assertEqual(cfg["vision"]["exe"], str(engine))

    def test_original_would_have_renamed_it(self):
        # 空实现确实在起作用：未覆盖的原版同样条件下会把 strata.exe 改成 maya.exe
        engine = self.build / "strata.exe"
        engine.write_text("binary", encoding="utf-8")
        (self.build / "maya.exe").write_text("binary", encoding="utf-8")
        cfg = {"exe": str(engine), "args": []}
        clean = fresh_maya()
        with patch.object(clean, "ROOT", self.d):
            self.assertTrue(clean.fix_config_names(cfg))
        self.assertEqual(cfg["exe"], str(self.build / "maya.exe"))


class RunScriptRepoint(unittest.TestCase):
    """run 脚本改指 maya-qwen.py：否则从脚本启动时没有任何包装层，改名迁移照样覆盖 exe。"""

    def setUp(self):
        self.m = load_wrapper()
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def test_switches_the_script_to_the_wrapper(self):
        script = self.d / "run-maya-cyber-frost.bat"
        script.write_text(f'@echo off\r\ncd /d "{self.d}"\r\n"C:/py.exe" "{self.d / "maya.py"}" '
                          f'--config x.json\r\n', encoding="utf-8")
        with patch.object(self.m, "ROOT", self.d):
            note = self.m.repoint_run_script(self.d / "maya-cyber-frost.json")
        self.assertIn("maya-qwen.py", script.read_text(encoding="utf-8"))
        self.assertIn("maya-qwen.py", note)

    def test_is_idempotent(self):
        script = self.d / "run-maya-cyber-frost.bat"
        script.write_text(f'"C:/py.exe" "{self.d / "maya-qwen.py"}" --config x.json\r\n', encoding="utf-8")
        with patch.object(self.m, "ROOT", self.d):
            note = self.m.repoint_run_script(self.d / "maya-cyber-frost.json")
        self.assertIn("已经通过", note)

    def test_the_sh_script_too(self):
        script = self.d / "run-maya-cyber-frost.sh"
        script.write_text("#!/bin/sh\nexec \"python\" \"" + str(self.d / "maya.py") + '\" --config x.json\n',
                          encoding="utf-8")
        with patch.object(self.m, "ROOT", self.d):
            self.m.repoint_run_script(self.d / "maya-cyber-frost.json")
        self.assertIn("maya-qwen.py", script.read_text(encoding="utf-8"))

    def test_without_a_script(self):
        with patch.object(self.m, "ROOT", self.d):
            self.assertIsNone(self.m.repoint_run_script(self.d / "maya-cyber-frost.json"))

    def test_setup_wrapper_applies_rules_and_repoints_the_script(self):
        cfg_path = self.d / "maya-cyber-frost.json"
        cfg_path.write_text(json.dumps(cfg_sample()), encoding="utf-8")
        script = self.d / "run-maya-cyber-frost.bat"
        script.write_text(f'"C:/py.exe" "{self.d / "maya.py"}" --config x.json\r\n', encoding="utf-8")
        with patch.object(self.m, "maya_write_config_qwen", lambda *a, **kw: cfg_path), \
                patch.object(self.m.O, "apply_file", return_value=["exe: replaced"]) as applied, \
                patch.object(self.m, "ROOT", self.d):
            self.assertEqual(self.m.write_config_qwen("a"), cfg_path)
        applied.assert_called_once_with(cfg_path)
        self.assertIn("maya-qwen.py", script.read_text(encoding="utf-8"))


class Wrapper(unittest.TestCase):
    def test_wrapper_overlay_error_does_not_break_setup(self):
        m = load_wrapper()
        cfg_path = Path("x.json")
        with patch.object(m, "maya_write_config_qwen", lambda *a, **kw: cfg_path), \
                patch.object(m.O, "apply_file", side_effect=m.O.OverlayError("bad rules")):
            self.assertEqual(m.write_config_qwen(), cfg_path)

    def test_wrapper_overlay_failure_does_not_break_setup(self):
        m = load_wrapper()
        cfg_path = Path("maya-cyber-frost.json")
        with patch.object(m, "maya_write_config_qwen", lambda *a, **kw: cfg_path), \
                patch.object(m.O, "apply_file", side_effect=RuntimeError("rules broke")):
            self.assertEqual(m.write_config_qwen(), cfg_path)


if __name__ == "__main__":
    unittest.main()
