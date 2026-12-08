"""tools/test_maya_qwen.py - maya_patch.py 入口的测试。

验证：参数 1 指定的脚本被 exec 进独立命名空间（覆盖写在它自己的 globals 里，
不动 sys.modules['maya']）、strata 引擎/视觉编码器的程序化发现（环境变量 → 项目构建目录
→ PATH，不写死绝对路径）、rename_programs / fix_config_names 空实现且 write_config_qwen
保持上游原样、run 脚本指向 maya_patch.py、以及 qwen_config() 一次写出最终配置。

    python -m unittest tools.test_maya_qwen -v
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]


_WRAPPER_CACHE = {}
_PATCHED_QUANTS = {}


def load_wrapper():
    """maya_patch.py 文件名带连字符，按路径加载成模块；全测试共享一份。"""
    if "m" not in _WRAPPER_CACHE:
        import maya_quants
        for name in ("MODEL", "SHOWN"):
            _PATCHED_QUANTS[name] = getattr(maya_quants, name).copy()
        spec = importlib.util.spec_from_file_location("maya_qwen_under_test", ROOT / "maya_patch.py")
        m = importlib.util.module_from_spec(spec)
        # wrapper 顶层无条件消费参数 1，末尾也无条件 sys.exit(main())：
        # 测试只取它定义的函数，用 --help 让 argparse 提前退出，吞掉 SystemExit 即可。
        argv = [str(ROOT / "maya_patch.py"), str(ROOT / "maya.py"), "--help"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            try:
                spec.loader.exec_module(m)
            except SystemExit:
                pass
        _WRAPPER_CACHE["m"] = m
    return _WRAPPER_CACHE["m"]


def tearDownModule():
    """Qwen 显示名是进程级 maya_quants 的改名：本模块跑完后还原，别影响其他测试模块。

    exec 模式下 maya.py 的函数覆盖发生在 wrapper 自己的 MAYA_NS 里，sys.modules['maya']
    没被改过，不需要（也不应该）在这里还原它的函数/HF。
    """
    import maya_quants
    for name, value in _PATCHED_QUANTS.items():
        getattr(maya_quants, name).clear()
        getattr(maya_quants, name).update(value)
    _PATCHED_QUANTS.clear()
    _WRAPPER_CACHE.clear()


def fresh_maya():
    """加载一份未覆盖的 maya.py，供测试上游函数的原始行为。"""
    spec = importlib.util.spec_from_file_location("maya_clean_for_test", ROOT / "maya.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class EngineDiscovery(unittest.TestCase):
    """引擎目录程序化发现：环境变量 → 项目 build → PATH；不写死绝对路径。"""

    def setUp(self):
        self.m = load_wrapper()
        self.d = Path(tempfile.mkdtemp())
        self.env_keys = (self.m.ENGINE_ENV, self.m.VISION_ENV, self.m.BACKEND_ENV,
                         "ROCM_PATH", "HIP_PATH", "PATH")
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
        exe = self.d / self.m.ENGINE_NAMES[0]
        exe.touch()
        with patch.dict(os.environ, {self.m.ENGINE_ENV: str(exe), self.m.VISION_ENV: ""}):
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_env_may_point_to_directory(self):
        exe = self.d / self.m.ENGINE_NAMES[-1]
        exe.touch()
        with patch.dict(os.environ, {self.m.ENGINE_ENV: str(self.d)}):
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_project_build_is_discovered_without_env(self):
        fake_root = self.d / "proj"
        exe = fake_root / "build" / self.m.ENGINE_NAMES[-1]
        exe.parent.mkdir(parents=True)
        exe.touch()
        with patch.object(self.m, "ROOT", fake_root), \
                patch.dict(os.environ, {self.m.ENGINE_ENV: "", "PATH": ""}):
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_path_is_last_resort(self):
        # shutil.which 在 Windows 依赖 PATHEXT，故用带 .exe 的名字
        exe = self.d / self.m.ENGINE_NAMES[0]
        exe.touch()
        with patch.dict(os.environ, {self.m.ENGINE_ENV: "", "PATH": str(self.d)}), \
                patch.object(self.m, "ROOT", self.d / "no-such-root"):
            self.assertEqual(self.m.find_engine(), str(exe.resolve()))

    def test_unresolved_engine_returns_none(self):
        with patch.dict(os.environ, {self.m.ENGINE_ENV: "", "PATH": ""}), \
                patch.object(self.m, "ROOT", self.d / "no-such-root"):
            self.assertIsNone(self.m.find_engine())


class PlatformDirs(unittest.TestCase):
    """AMD(HIP) 平台目录名参照源项目：build-hip / build，视觉 build-vision-hip/bin。"""

    def setUp(self):
        self.m = load_wrapper()
        self.d = Path(tempfile.mkdtemp())
        self.env_keys = (self.m.ENGINE_ENV, self.m.VISION_ENV, self.m.BACKEND_ENV,
                         "ROCM_PATH", "HIP_PATH", "PATH")
        self.saved = {k: os.environ.get(k) for k in self.env_keys}
        for k in self.env_keys[:-1]:                 # 清掉显式路径与平台信号（PATH 按需清空）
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

    def test_backend_env_hip_selects_build_hip(self):
        exe = self._touch(Path("build-hip") / self.m.ENGINE_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {self.m.BACKEND_ENV: "hip", "PATH": ""}):
            self.assertTrue(self.m.is_hip())
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_cuda_selects_build_even_with_build_hip(self):
        exe = self._touch(Path("build") / self.m.ENGINE_NAMES[-1])
        self._touch(Path("build-hip") / self.m.ENGINE_NAMES[-1])   # 两个都在时 CUDA 必须用 build
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {self.m.BACKEND_ENV: "cuda", "PATH": ""}):
            self.assertFalse(self.m.is_hip())
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_rocm_env_signals_amd(self):
        exe = self._touch(Path("build-hip") / self.m.ENGINE_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {"ROCM_PATH": "/rocm", "PATH": ""}):
            self.assertTrue(self.m.is_hip())
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_explicit_backend_overrides_rocm_env(self):
        exe = self._touch(Path("build") / self.m.ENGINE_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {"ROCM_PATH": "/rocm", self.m.BACKEND_ENV: "cuda",
                                        "PATH": ""}):
            self.assertFalse(self.m.is_hip())
            self.assertEqual(self.m.find_engine(), str(exe))

    def test_hip_vision_selects_build_vision_hip(self):
        exe = self._touch(Path("build-vision-hip") / "bin" / self.m.VISION_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {self.m.BACKEND_ENV: "hip", "PATH": ""}):
            self.assertEqual(self.m.find_vision_engine(), str(exe))

    def test_vision_falls_back_to_hip_engine_build_dir(self):
        exe = self._touch(Path("build-hip") / self.m.VISION_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {self.m.BACKEND_ENV: "hip", "PATH": ""}):
            self.assertEqual(self.m.find_vision_engine(), str(exe))

    def test_vision_falls_back_to_cuda_engine_build_dir(self):
        exe = self._touch(Path("build") / self.m.VISION_NAMES[-1])
        with patch.object(self.m, "ROOT", self.d), \
                patch.dict(os.environ, {self.m.BACKEND_ENV: "cuda", "PATH": ""}):
            self.assertEqual(self.m.find_vision_engine(), str(exe))


class ExecNamespace(unittest.TestCase):
    """exec 加载的隔离性：覆盖落在 maya.py 函数自己的 globals 里，不动 import maya 的调用方。"""

    def setUp(self):
        self.m = load_wrapper()

    def test_namespace_is_not_registered_as_maya_module(self):
        import sys
        import maya
        self.assertIsNot(sys.modules.get("maya"), self.m.MAYA_NS)
        self.assertIs(sys.modules["maya"], maya)

    def test_maya_module_functions_are_left_alone(self):
        import maya
        clean = fresh_maya()
        self.assertEqual(maya.rename_programs.__code__, clean.rename_programs.__code__)
        self.assertIsNot(maya.rename_programs, self.m.rename_programs)
        self.assertIsNot(maya.set_up_qwen, self.m.set_up_qwen)
        self.assertIsNot(maya.server_command, self.m.server_command)
        self.assertNotEqual(maya.QWEN, self.m.MAYA_NS["QWEN"])

    def test_overrides_reach_maya_py_globals(self):
        ns = self.m.MAYA_NS
        for name in ("rename_programs", "fix_config_names", "set_up_qwen", "server_command"):
            with self.subTest(name=name):
                self.assertIs(ns[name], getattr(self.m, name))
        self.assertEqual(ns["QWEN"], "Qwen-3.8-Flash-Next")
        self.assertEqual(ns["HF"], "https://hf-mirror.com/{repo}/resolve/{revision}/{path}")

    def test_helpers_come_from_exec_namespace(self):
        for name in ("choose", "keep_args", "mem_gb", "parse_env", "read_json",
                     "sha256_checked", "sha256_ok", "write_run_script"):
            with self.subTest(name=name):
                self.assertIs(getattr(self.m, "maya_" + name), self.m.MAYA_NS[name])

    def test_exec_does_not_run_maya_main_block(self):
        self.assertEqual(self.m.MAYA_NS["__name__"], "")   # 不是 "__main__"
        self.assertTrue(callable(self.m.MAYA_NS["main"]))

    def test_Q_in_namespace_is_the_shared_quants_module(self):
        import maya_quants
        self.assertIs(self.m.MAYA_NS["Q"], maya_quants)
        self.assertEqual(self.m.MAYA_NS["Q"].MODEL["qwen"], "Qwen-3.8-Flash-Next")


class MigrationDisabled(unittest.TestCase):
    """入口把 rename_programs / fix_config_names 换成空实现：启动时不改写配置里的 strata exe。"""

    def setUp(self):
        self.m = load_wrapper()
        self.ns = self.m.MAYA_NS       # exec 加载的 maya.py globals
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.build = self.d / "build"
        self.build.mkdir()

    def test_overwrites_are_in_place(self):
        self.assertIs(self.ns["rename_programs"], self.m.rename_programs)
        self.assertIs(self.ns["fix_config_names"], self.m.fix_config_names)
        self.assertIs(self.ns["set_up_qwen"], self.m.set_up_qwen)
        self.assertIs(self.ns["server_command"], self.m.server_command)

    def test_write_config_qwen_is_left_alone(self):
        # write_config_qwen 保持 exec 命名空间里的上游原样：入口整体替换了 set_up_qwen，
        # 那条路径不可达；配置由 qwen_config() 写全。
        self.assertEqual(self.ns["write_config_qwen"].__module__, self.ns["__name__"])
        self.assertFalse(hasattr(self.m, "write_config_qwen"))
        self.assertTrue(callable(self.m.qwen_config))

    def test_noops_replace_maya_functions(self):
        self.assertIs(self.ns["rename_programs"], self.m.rename_programs)
        self.assertIs(self.ns["fix_config_names"], self.m.fix_config_names)
        clean = fresh_maya()
        self.assertIsNot(self.ns["rename_programs"], clean.rename_programs)
        self.assertIsNot(self.ns["fix_config_names"], clean.fix_config_names)

    def test_rename_programs_noop_moves_nothing(self):
        engine = self.build / "strata.exe"
        engine.write_text("binary", encoding="utf-8")
        (self.build / "strata-ds4.exe").write_text("binary", encoding="utf-8")
        self.assertIsNone(self.m.rename_programs())
        self.assertTrue(engine.is_file())                        # 没被改名
        self.assertTrue((self.build / "strata-ds4.exe").is_file())
        self.assertFalse((self.build / "maya.exe").exists())     # 也没生成 maya.exe

    def test_fix_config_names_noop_keeps_the_strata_path(self):
        engine = self.build / "strata.exe"
        engine.write_text("binary", encoding="utf-8")
        (self.build / "maya.exe").write_text("binary", encoding="utf-8")   # 原版会命中这一对
        cfg = {"exe": str(engine), "vision": {"exe": str(engine)}, "args": []}
        self.assertFalse(self.m.fix_config_names(cfg))           # False：原版因而不写盘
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
    """run 脚本改指 maya_patch.py：否则从脚本启动时没有任何包装层，改名迁移照样覆盖 exe。"""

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
        text = script.read_text(encoding="utf-8")
        self.assertIn("maya_patch.py", text)
        # 参数 1 必须补上 maya.py；wrapper 路径取自 __file__（项目根），不受 patch 的 ROOT 影响
        self.assertIn(f'"{ROOT / "maya_patch.py"}" "{self.d / "maya.py"}"', text)
        self.assertIn("maya_patch.py", note)

    def test_is_idempotent(self):
        script = self.d / "run-maya-cyber-frost.bat"
        already = f'"C:/py.exe" "{ROOT / "maya_patch.py"}" "{self.d / "maya.py"}" --config x.json\n'
        script.write_text(already, encoding="utf-8")
        with patch.object(self.m, "ROOT", self.d):
            note = self.m.repoint_run_script(self.d / "maya-cyber-frost.json")
        self.assertIn("已经通过", note)
        self.assertEqual(script.read_text(encoding="utf-8"), already)   # 幂等：不重复插入 maya.py

    def test_the_sh_script_too(self):
        script = self.d / "run-maya-cyber-frost.sh"
        script.write_text("#!/bin/sh\nexec \"python\" \"" + str(self.d / "maya.py") + '\" --config x.json\n',
                          encoding="utf-8")
        with patch.object(self.m, "ROOT", self.d):
            self.m.repoint_run_script(self.d / "maya-cyber-frost.json")
        text = script.read_text(encoding="utf-8")
        self.assertIn("maya_patch.py", text)
        self.assertIn(f'"{self.d / "maya.py"}"', text)   # sh 脚本同样带参数 1

    def test_without_a_script(self):
        with patch.object(self.m, "ROOT", self.d):
            self.assertIsNone(self.m.repoint_run_script(self.d / "maya-cyber-frost.json"))

    def test_qwen_config_writes_the_final_config_and_repoints_the_script(self):
        # 流程：qwen_config() 一次写全配置（没有"写盘后应用规则"这一步），run 脚本改指 maya_patch.py
        script = self.d / "run-maya-qwen-gyro-Gyro-S.bat"
        script.write_text(f'"C:/py.exe" "{self.d / "maya.py"}" --config x.json\r\n', encoding="utf-8")
        exe = self.d / "build" / "strata.exe"

        def fake_run_script(cfg_path, port):
            self.assertEqual(cfg_path.name, "maya-qwen-gyro-Gyro-S.json")
            self.assertEqual(port, 8080)
            return script

        args_ns = SimpleNamespace(port=8080, host=None, api_key=None, env=None)
        with patch.object(self.m, "ROOT", self.d), \
                patch.object(self.m, "find_engine", lambda: str(exe)), \
                patch.object(self.m, "maya_write_run_script", fake_run_script):
            out = self.m.qwen_config(args_ns, "gyro", self.m.FAMILIES["gyro"], "Gyro-S", self.d,
                                     self.d / "pack", [self.d / "g.gguf"], 65536, self.d,
                                     None, None, False, [0])

        self.assertEqual(out, self.d / "maya-qwen-gyro-Gyro-S.json")
        cfg = self.m.N.env_in(json.loads(out.read_text(encoding="utf-8")))
        self.assertEqual(cfg["exe"], str(exe))
        self.assertEqual(cfg["gpu"], [0])   # 传入的 gpu_indices=[0] 原样写入
        self.assertIn("--pack", cfg["args"])
        self.assertIn(str(self.d / "pack"), cfg["args"])
        self.assertIn("--max-context", cfg["args"])
        self.assertEqual(cfg["installer"]["family"], "gyro")
        self.assertEqual(cfg["installer"]["qwen_quant"], "Gyro-S")
        self.assertNotIn("quant", cfg["installer"])
        self.assertIn("maya_patch.py", script.read_text(encoding="utf-8"))   # 脚本经 maya_patch.py 启动

    def test_qwen_config_defaults_gpu_to_zero_when_no_gpu_detected(self):
        # HIP 路径上 S.gpus() 只看 NVIDIA，返回空；生成的 json 仍须带一个非空 "gpu" 字段。
        with patch.object(self.m, "ROOT", self.d), \
                patch.object(self.m, "find_engine", lambda: str(self.d / "strata")):
            out = self.m.qwen_config(SimpleNamespace(port=None, host=None, api_key=None, env=None),
                                     "gyro", self.m.FAMILIES["gyro"], "Gyro-S", self.d,
                                     self.d / "pack", [self.d / "g.gguf"], 65536, self.d,
                                     None, None, True, [])
        cfg = self.m.N.env_in(json.loads(out.read_text(encoding="utf-8")))
        self.assertEqual(cfg["gpu"], [0])
        self.assertEqual(cfg["backend"], "hip")
        self.assertNotIn("--gpu", cfg["args"])   # 只兜底 gpu 字段，不往 args 里塞引擎参数


class EntryArgument(unittest.TestCase):
    """参数 1 提供要 exec 的 maya.py，参数 2 等原样传给它的 argparse。"""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="maya-qwen-entry-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def _fake_maya(self, name="fake_maya.py"):
        """最小 maya.py：提供 wrapper 顶层要取的助手名 + 覆盖用的 key，main 回显 argv。"""
        p = self.d / name
        helpers = ("choose keep_args mem_gb parse_env read_json sha256_checked "
                   "sha256_ok write_run_script rename_programs fix_config_names "
                   "set_up_qwen server_command")
        p.write_text(
            "import sys\n"
            + "\n".join(f"{n} = lambda *a, **k: None" for n in helpers.split()) + "\n"
            + 'HF = "original"\nQWEN = "original"\n'
            + "class Q:\n MODEL = {'qwen': 'old'}\n SHOWN = {'qwen': 'old'}\n"
            + 'def main():\n    print("ARGV=" + repr(sys.argv[1:]))\n'
            + '    print("HF=" + HF)\n    print("QWEN=" + QWEN)\n'
            + '    print("MODEL=" + Q.MODEL["qwen"])\n    return 0\n', encoding="utf-8")
        return p

    def test_missing_program_exits_with_usage(self):
        out = subprocess.run([sys.executable, str(ROOT / "maya_patch.py")],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("usage: maya_patch.py <program.py>", out.stdout + out.stderr)

    def test_program_from_argv1_and_rest_passed_through(self):
        fake = self._fake_maya()
        out = subprocess.run(
            [sys.executable, str(ROOT / "maya_patch.py"), str(fake), "--setup", "--port", "1234"],
            capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ARGV=['--setup', '--port', '1234']", out.stdout)  # argv1 被消费，其余原样
        self.assertIn("HF=https://hf-mirror.com/{repo}/resolve/{revision}/{path}", out.stdout)
        self.assertIn("QWEN=Qwen-3.8-Flash-Next", out.stdout)
        self.assertIn("MODEL=Qwen-3.8-Flash-Next", out.stdout)   # 覆盖仍落在参数 1 的那份 ns


class QwenToolDispatch(unittest.TestCase):
    """外部工具一律经根目录 pack_patch.py 转发到 tools/qwen/ 下的同名程序。"""

    TOOLS = ("iq_pack.py", "mtp_fetch.py", "mtp_pack.py", "mtp_rt.py")

    def setUp(self):
        self.m = load_wrapper()

    def test_qwen_tool_builds_patch_runner_command(self):
        for name in self.TOOLS:
            with self.subTest(tool=name):
                argv = self.m.qwen_tool(name, "--out", "x")
                self.assertEqual(argv[0], sys.executable)
                self.assertEqual(argv[1], str(ROOT / "pack_patch.py"))
                self.assertEqual(argv[2:], [name, "--out", "x"])
                self.assertTrue((ROOT / "tools" / "qwen" / name).is_file())

    def test_wrapper_does_not_launch_top_level_tools(self):
        src = (ROOT / "maya_patch.py").read_text(encoding="utf-8")
        for name in self.TOOLS:
            with self.subTest(tool=name):
                self.assertNotIn(f'"tools" / "{name}"', src)


class ServerChildQuants(unittest.TestCase):
    """server_command 让子进程直接跑本入口（参数 1 是 serve/server.py），注入
    StrataEngine 与 Qwen 名字；父进程里量化表改名由 exec 的 namespace 完成。"""

    def setUp(self):
        self.m = load_wrapper()

    def test_server_command_prepends_patch_without_touching_env(self):
        upstream = (sys.executable, str(ROOT / "serve" / "server.py"), "--engine", "maya")
        with patch.object(self.m, "maya_server_command", return_value=(upstream, {"A": "1"}, {"label": "x"})) as orig:
            cmd, env, info = self.m.server_command(Path("c.json"), SimpleNamespace())
        orig.assert_called_once()
        self.assertEqual(cmd, [sys.executable, str(ROOT / "maya_patch.py"),
                               str(ROOT / "serve" / "server.py"), "--engine", "maya"])
        self.assertEqual(env, {"A": "1"})
        self.assertEqual(info, {"label": "x"})

    def test_patch_quants_lives_in_wrapper_not_pack_patch(self):
        src = (ROOT / "pack_patch.py").read_text(encoding="utf-8")
        self.assertNotIn("patch_quants", src)       # pack_patch 只补路径、转发工具，不改名
        wrapper = (ROOT / "maya_patch.py").read_text(encoding="utf-8")
        self.assertIn('MAYA_NS["Q"].MODEL["qwen"]', wrapper)   # 改名定义在入口 wrapper 的 exec 命名空间
        self.assertIn('MAYA_NS["Q"].SHOWN["qwen"]', wrapper)
        self.assertNotIn("import maya_quants", wrapper)        # 改名走 exec 命名空间里的共享 Q
        self.assertFalse((ROOT / "engine_launch.py").exists())  # 子进程入口是 wrapper 自身

    def test_patch_quants_sets_the_same_names_in_a_fresh_process(self):
        d = Path(tempfile.mkdtemp(prefix="maya-qwen-quants-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        probe = d / "probe.py"
        probe.write_text("import sys\n"
                         f"sys.path.insert(0, {str(ROOT / 'tools')!r})\n"
                         "import maya_quants\n"
                         "maya_quants.MODEL['qwen'] = 'Qwen-3.8-Flash-Next'\n"
                         "maya_quants.SHOWN['qwen'] = 'Qwen-3.8-Flash-Next'\n"
                         "print(maya_quants.MODEL['qwen'], '|', maya_quants.SHOWN['qwen'])\n", encoding="utf-8")
        out = subprocess.run([sys.executable, str(probe)], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "Qwen-3.8-Flash-Next | Qwen-3.8-Flash-Next")

    def test_wrapper_renames_quants_in_parent_process(self):
        import maya_quants
        self.m = load_wrapper()                    # 加载即执行父进程改名
        self.assertEqual(maya_quants.MODEL["qwen"], "Qwen-3.8-Flash-Next")
        self.assertEqual(maya_quants.SHOWN["qwen"], "Qwen-3.8-Flash-Next")


class ArtifactPlacement(unittest.TestCase):
    """MTP 跟 pack 走、mmproj 在 models 根跨家族共享（附件 setup.py 的放置规则）。"""

    def setUp(self):
        self.m = load_wrapper()
        self.d = Path(tempfile.mkdtemp(prefix="maya-qwen-place-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def test_mtp_runtime_lives_under_pack(self):
        pack = self.d / "Q2_0" / "pack"
        rt = pack / "mtp" / "rt"
        rt.mkdir(parents=True)
        (rt / "experts.bin").write_bytes(b"x")
        with patch.object(self.m.S, "run", side_effect=AssertionError("已建好就不该再跑工具")):
            got = self.m.fetch_mtp_layer(SimpleNamespace(), pack, True)
        self.assertEqual(got, rt)
        self.assertFalse((self.d / "data" / "mtp").exists())          # 产物只落在 pack 下

    def test_mmproj_is_shared_at_models_root(self):
        models = self.d / "models"
        models.mkdir()
        fam = self.m.FAMILIES["qwen"]
        mm = fam["mmproj"]
        _, sha = self.m.REPO_PIN_MAP[fam["mmproj_hf"]][mm]
        dst = models / mm
        dst.write_bytes(b"shared")
        (models / self.m.VERIFIED).write_text(json.dumps({mm: sha}), encoding="utf-8")
        with patch.object(self.m, "download_pinned", side_effect=AssertionError("已核验就不该下载")):
            out = self.m.qwen_vision(SimpleNamespace(no_vision=False), fam, models / "Q2_0",
                                     models / "Q2_0" / "a.gguf", "vision-exe", models)
        self.assertEqual(out["mmproj"], str(dst))                    # 与家族目录平级，不在 <模型>/vision/

    def test_existing_mmproj_copy_is_reused_by_hardlink(self):
        models = self.d / "models"
        fam = self.m.FAMILIES["gyro"]
        mm = fam["mmproj"]
        size, sha = self.m.REPO_PIN_MAP[fam["mmproj_hf"]][mm]
        old = models / "Gyro-M" / "vision" / mm                       # 家族 vision 目录下的副本
        old.parent.mkdir(parents=True)
        with old.open("wb") as f:                                     # 稀疏文件：逻辑大小对，不真占 900 MB
            f.truncate(size)
        (old.parent / self.m.VERIFIED).write_text(json.dumps({mm: sha}), encoding="utf-8")
        with patch.object(self.m, "download_pinned", side_effect=AssertionError("同 sha 副本不该重下")):
            out = self.m.qwen_vision(SimpleNamespace(no_vision=False), fam, models / "Gyro-M",
                                     models / "Gyro-M" / "g.gguf", "vision-exe", models)
        self.assertEqual(out["mmproj"], str(models / mm))
        self.assertEqual((models / mm).stat().st_size, size)
        self.assertEqual((models / mm).stat().st_ino, old.stat().st_ino)   # 硬链接，一份数据


class PackSourcesFormat(unittest.TestCase):
    """sources.json 的 files 必须是 [{name,size,mtime_ns}] 列表：maya.pack_stale() 按这个格式读，
    写成 {路径: 大小} 字典会让启动时的 server_command() 崩在 r.get()。"""

    def setUp(self):
        self.m = load_wrapper()
        self.d = Path(tempfile.mkdtemp(prefix="maya-qwen-sources-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.gguf = self.d / "IQ3_S-00001-of-00002.gguf"
        self.gguf.write_bytes(b"gguf")
        self.pack = self.d / "pack"
        for name in self.m.PACK_FILES:
            p = self.pack / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}", encoding="utf-8")

    def _run_setup_again(self):
        """已建好的 pack：不该重建；这里 mock 掉工具调用，只让它核对/迁移记账。"""
        with patch.object(self.m, "S") as s:
            s.source_hash.return_value = "HASH"
            s.run.side_effect = AssertionError("pack 已建好不该重建工具")
            self.m.qwen_pack(SimpleNamespace(), self.m.FAMILIES["qwen"], "Q2_0", self.d, [self.gguf])

    def test_new_format_is_accepted_by_maya_pack_stale(self):
        (self.pack / self.m.PACK_SOURCES).write_text(json.dumps(
            {"files": self.m.pack_source_records([self.gguf]), "tools": ["HASH"]}), encoding="utf-8")
        self._run_setup_again()
        self.assertIsNone(self.m.MAYA_NS["pack_stale"](self.pack, [self.gguf]))

    def test_old_dict_format_is_migrated_without_rebuilding(self):
        (self.pack / self.m.PACK_SOURCES).write_text(json.dumps(
            {"files": {str(self.gguf): self.gguf.stat().st_size}, "tools": ["HASH"]}), encoding="utf-8")
        self._run_setup_again()
        rec = json.loads((self.pack / self.m.PACK_SOURCES).read_text(encoding="utf-8"))
        self.assertIsInstance(rec["files"], list)
        self.assertEqual(rec["files"][0]["name"], self.gguf.name)
        self.assertIsNone(self.m.MAYA_NS["pack_stale"](self.pack, [self.gguf]))

    def test_fresh_pack_writes_list_records(self):
        with patch.object(self.m, "S") as s:
            s.source_hash.return_value = "HASH"
            self.m.qwen_pack(SimpleNamespace(), self.m.FAMILIES["qwen"], "Q2_0", self.d, [self.gguf])
            s.run.assert_called_once()
        rec = json.loads((self.pack / self.m.PACK_SOURCES).read_text(encoding="utf-8"))
        self.assertIsInstance(rec["files"], list)
        self.assertIsNone(self.m.MAYA_NS["pack_stale"](self.pack, [self.gguf]))


class EnginePatch(unittest.TestCase):
    """wrapper 注入的 StrataEngine：READY 后 subprocess 调清理脚本，按 pid 去重。"""

    def setUp(self):
        self.run_calls = []
        fake_run = lambda cmd, **kw: self.run_calls.append((cmd, kw)) or SimpleNamespace(returncode=0, stderr="")

        # 让 wrapper 子类的 super().__init__ 不真去 spawn 引擎：patch 真实基类的 __init__
        import serve.server as real_server
        self.base = real_server.StrataEngine
        self._init_patcher = patch.object(self.base, "__init__", lambda self, *a, **k: None)
        self._init_patcher.start()
        self.addCleanup(self._init_patcher.stop)
        self._run_patcher = patch("subprocess.run", side_effect=fake_run)
        self._run_patcher.start()
        self.addCleanup(self._run_patcher.stop)

    def _load_child(self):
        """模拟子进程：参数 1 是一个最小 server 脚本（定义 StrataEngine + main），
        避免 exec 真实 server.py 受其他测试 import 状态污染；截掉末尾 main 调用拿 ns。"""
        d = Path(tempfile.mkdtemp(prefix="maya-qwen-engine-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        program = d / "server.py"
        program.write_text("class StrataEngine:\n    def __init__(self, *a, **k):\n        pass\n\n\n"
                           "def main():\n    return 0\n", encoding="utf-8")

        source = (ROOT / "maya_patch.py").read_text(encoding="utf-8")
        source = source.replace('sys.exit(MAYA_NS["main"]())', 'pass', 1)
        ns = {"__name__": "__main__", "__file__": str(ROOT / "maya_patch.py")}
        argv = [str(ROOT / "maya_patch.py"), str(program)]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            exec(compile(source, str(ROOT / "maya_patch.py"), "exec"), ns)
        return ns

    def test_clean_after_super_and_dedup_by_pid(self):
        ns = self._load_child()
        mns = ns["MAYA_NS"]
        self.assertIs(mns["StrataEngine"], ns["StrataEngine"])   # 注入 exec 命名空间生效
        e = ns["StrataEngine"].__new__(ns["StrataEngine"])
        pid = 4242
        e.proc = SimpleNamespace(pid=pid)
        ns["StrataEngine"].__init__(e)
        ns["StrataEngine"].__init__(e)       # 同 pid 再进一次（reserve_short 递归）
        self.assertEqual(len(self.run_calls), 1)
        cmd, kw = self.run_calls[0]
        self.assertEqual(cmd, [sys.executable, str(ROOT / "tools" / "working_set_clear.py"), str(pid)])
        self.assertTrue(kw["capture_output"])
        self.assertIn("timeout", kw)

        e.proc = SimpleNamespace(pid=9999)   # restart 换了进程
        ns["StrataEngine"].__init__(e)
        self.assertEqual(len(self.run_calls), 2)
        self.assertEqual(self.run_calls[1][0], [sys.executable, str(ROOT / "tools" / "working_set_clear.py"), "9999"])


if __name__ == "__main__":
    unittest.main()
