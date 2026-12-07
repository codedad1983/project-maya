"""tools/test_pack_patch.py - pack_patch.py 的 exec 转发入口测试。

黑盒验证：用假程序跑 CLI，拦下 exec 用的命名空间，确认参数 1 是被加载的程序、
其余参数原样进它的 main、exec 的命名空间就是程序函数的真实 globals、main 被调用。
再冒烟验证 tools/qwen/ 下四个真实工具的 --help。

    python -m unittest tools.test_pack_patch -v
"""
import builtins
import contextlib
import io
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

TOOLS = ("iq_pack.py", "mtp_fetch.py", "mtp_pack.py", "mtp_rt.py")


class ExecEntry(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="maya-pack-patch-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = self.d / "fake_tool.py"
        self.fake.write_text(
            "import sys\n"
            "VALUE = 'original'\n"
            "def main():\n"
            "    print('ARGV=' + repr(sys.argv[1:]))\n"
            "    print('NAME=' + repr(__name__))\n"
            "    print('FILE=' + __file__)\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit('the __main__ guard must not run')\n",
            encoding="utf-8")

    def run_entry(self, args):
        """跑 pack_patch.py 的 __main__，返回 (stdout, exec 用的 namespace)。"""
        captured = {}
        real_exec = builtins.exec

        def capture_exec(code, g=None, l=None, *a, **kw):
            if isinstance(g, dict) and g.get("__file__") == str(self.fake):
                captured["ns"] = g                      # 按被加载文件辨认，不依赖入口用的 __name__
            return real_exec(code, g, l, *a, **kw)

        out = io.StringIO()
        with patch.object(builtins, "exec", side_effect=capture_exec), \
             patch.object(sys, "argv", [str(ROOT / "pack_patch.py"), str(self.fake), *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    runpy.run_path(str(ROOT / "pack_patch.py"), run_name="__main__")
                except SystemExit:
                    pass
        return out.getvalue(), captured["ns"]

    def test_program_is_execd_and_main_called(self):
        out, ns = self.run_entry(["--out", "x"])
        self.assertIn("ARGV=['--out', 'x']", out)          # 参数 1 被消费，其余原样透传
        self.assertIn("NAME=''", out)                       # 非 __main__，没触发目标自己的 __main__ 块
        self.assertIn("FILE=" + str(self.fake), out)
        self.assertTrue(callable(ns["main"]))
        self.assertEqual(ns["VALUE"], "original")

    def test_exec_namespace_is_the_programs_real_globals(self):
        _, ns = self.run_entry([])
        self.assertIs(ns["main"].__globals__, ns)          # runpy.run_path 返回的是副本，exec 不是
        self.assertNotIn("fake_tool", sys.modules)         # 不注册进 sys.modules

    def test_source_uses_exec_not_runpy(self):
        src = (ROOT / "pack_patch.py").read_text(encoding="utf-8")
        self.assertNotIn("runpy", src)
        self.assertIn("exec(compile(", src)


class RealTools(unittest.TestCase):
    def test_missing_program_exits_with_usage(self):
        out = subprocess.run([sys.executable, str(ROOT / "pack_patch.py")],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("usage: pack_patch.py <program>", out.stdout + out.stderr)

    def test_qwen_helpers_help_through_runner(self):
        for name in TOOLS:
            with self.subTest(tool=name):
                out = subprocess.run([sys.executable, str(ROOT / "pack_patch.py"), name, "--help"],
                                     capture_output=True, text=True, cwd=ROOT)
                self.assertEqual(out.returncode, 0, out.stderr[:500])
                self.assertIn("usage:", out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
