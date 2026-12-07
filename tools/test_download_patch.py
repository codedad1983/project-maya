"""tools/test_download_patch.py - download_patch.py 的 exec 入口测试。

黑盒验证：跑 CLI，拦下 exec 用的命名空间，检查 maya.py 由参数 1 提供、
其余参数原样传给 main、HF 覆盖对它内部函数生效、sys.modules['maya'] 不受影响。
不依赖 download_patch.py 的内部方法名。

    python -m unittest tools.test_download_patch -v
"""
import builtins
import contextlib
import io
import os
import runpy
import subprocess
import sys
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]


def run_entry(argv=None) -> dict:
    """跑 download_patch.py 的 __main__，返回它 exec maya.py 时用的 namespace。"""
    captured = {}
    real_exec = builtins.exec

    def capture_exec(code, g=None, l=None, *a, **kw):
        if isinstance(g, dict) and g.get("__file__") == str(ROOT / "maya.py"):
            captured["ns"] = g                          # 按被加载文件辨认，不依赖入口用的 __name__
        return real_exec(code, g, l, *a, **kw)

    args = argv if argv is not None else [str(ROOT / "maya.py"), "--help"]
    with patch.object(builtins, "exec", side_effect=capture_exec), \
         patch.object(sys, "argv", [str(ROOT / "download_patch.py"), *args]):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                runpy.run_path(str(ROOT / "download_patch.py"), run_name="__main__")
            except SystemExit:
                pass                                  # argparse 的 --help / main 的返回
    return captured["ns"]


class ExecEntry(unittest.TestCase):
    def test_exec_namespace_is_usable(self):
        ns = run_entry()
        self.assertTrue(callable(ns["main"]))
        self.assertEqual(ns["HERE"], ROOT)

    def test_hf_override_reaches_functions_that_use_it(self):
        import inspect
        ns = run_entry()
        self.assertIn("hf-mirror.com", ns["HF"])
        users = [f for f in ns.values() if inspect.isfunction(f) and "HF" in f.__code__.co_names]
        self.assertTrue(users)                       # maya.py 里确实有用到 HF 的函数
        for f in users:
            self.assertIs(f.__globals__, ns)
            self.assertIn("hf-mirror.com", f.__globals__["HF"])

    def test_hf_endpoint_env_override(self):
        with patch.dict(os.environ, {"HF_ENDPOINT": "https://example.org/"}):
            ns = run_entry()
        self.assertEqual(ns["HF"], "https://example.org/{repo}/resolve/{revision}/{path}")

    def test_exec_does_not_patch_imported_maya(self):
        run_entry()
        import maya
        self.assertEqual(maya.HF, "https://huggingface.co/{repo}/resolve/{revision}/{path}")


class ProgramArgument(unittest.TestCase):
    def test_missing_program_exits_with_usage(self):
        out = subprocess.run([sys.executable, str(ROOT / "download_patch.py")],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("usage: download_patch.py <maya.py>", out.stdout + out.stderr)

    def test_program_from_argv1_and_rest_passed_through(self):
        """用一个假的 maya.py：参数 1 决定加载谁，参数 2 等原样进它的 main/argparse。"""
        d = Path(tempfile.mkdtemp(prefix="maya-dl-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        fake = d / "fake_maya.py"
        fake.write_text(
            "import sys\n"
            "HF = 'original'\n"
            "def hf_url():\n"
            "    return HF.format(repo='r', revision='v', path='p')\n"
            "def main():\n"
            "    print('ARGV=' + repr(sys.argv[1:]))\n"
            "    print('HF_URL=' + hf_url())\n"
            "    return 0\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(ROOT / "download_patch.py"), str(fake), "--model", "glm-maya-s"],
            capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ARGV=['--model', 'glm-maya-s']", out.stdout)   # argv1 被消费，其余原样
        self.assertIn("HF_URL=https://hf-mirror.com/r/resolve/v/p", out.stdout)  # 覆盖进了假 maya 的 globals

    def test_missing_key_is_not_created(self):
        """上游没定义 HF 时只覆盖已存在的名字，不凭空造新变量（假 maya.py 会打印自己的 globals）。"""
        d = Path(tempfile.mkdtemp(prefix="maya-dl-nokey-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        fake = d / "fake_maya.py"
        fake.write_text(
            "import sys\n"
            "def main():\n"
            "    print('HAS_HF=' + repr('HF' in globals()))\n"
            "    return 0\n", encoding="utf-8")
        out = subprocess.run([sys.executable, str(ROOT / "download_patch.py"), str(fake)],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("HAS_HF=False", out.stdout)


if __name__ == "__main__":
    unittest.main()
