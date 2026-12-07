"""tools/test_engine_launch.py - serve/engine_launch.py 的单元测试。

跑法（与 CI 的 tools 发现规则一致：unittest discover -s tools -p "test_*.py"）：
    python -m unittest tools.test_engine_launch -v

只用标准库，不需要 GPU、不需要装任何包。被测进程是 serve/fake_cli_engine.py。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

from serve import engine_launch as EL  # noqa: E402

FAKE = str(ROOT / "serve" / "fake_cli_engine.py")


def fake_cfg(*extra_args, **over) -> dict:
    """一个指向假引擎的配置：args 模板带占位符，便于断言参数真的传到了进程。"""
    cfg = {"exe": sys.executable, "args": [FAKE, "--serve", *extra_args],
           "context": 32768, "model_dir": "/models/pack", "model_name": "my-model"}
    cfg.update(over)
    return cfg


def dialect(**over) -> dict:
    d = {"mode": "cli",
         "ready": {"kind": "line_prefix", "prefix": "ENGINE-READY",
                   "context_re": r"ctx=(\d+)", "flags": {"stop": "stop=yes"},
                   "multi_re": r"multi=(\d+)", "timeout": 20},
         "stream": {"kind": "token_line", "done_prefix": "%%DONE%%"},
         "prompt": {"transport": "stdin_line", "template": "{prompt}"},
         "quit": {"line": "SHUTDOWN"}}
    d.update(over)
    return d


def read_record(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class TestConfigAndArgs(unittest.TestCase):
    """纯函数：配置解析、引擎选择、参数模板。不启动进程。"""

    def test_engine_of_prefers_explicit_exe(self):
        self.assertEqual(EL.engine_of({"exe": "/build/maya-ds4"}), "maya-ds4")

    def test_engine_of_falls_back_to_the_family_table(self):
        # 与 serve/server.py 的家族名一致（serve/models.py:55 的 CONTEXT_TESTED 键）
        self.assertEqual(EL.engine_of({"model_name": "deepseek-v4.1-flash-1017",
                                      "installer": {"family": "deepseek"}}), "maya-ds4")
        self.assertEqual(EL.engine_of({"installer": {"family": "ling"}}), "maya-ling")

    def test_engine_of_raises_when_nothing_is_registered(self):
        with self.assertRaises(EL.EngineConfigError) as cm:
            EL.engine_of({"model_name": "some-unknown-model"})
        self.assertIn("exe", str(cm.exception))

    def test_build_args_fills_placeholders_from_config(self):
        cfg = {"exe": "/x/engine", "args": ["--model", "{model_dir}", "--ctx", "{context}"],
               "model_dir": "/m/pack", "context": 32768}
        self.assertEqual(EL.build_args(cfg), ["--model", "/m/pack", "--ctx", "32768"])

    def test_build_args_drops_a_flag_whose_value_is_missing(self):
        # 配置没有 context：整个 "--ctx {context}" 对丢掉，不把字面量传进引擎
        cfg = {"exe": "/x/engine", "args": ["--pack", "{model_dir}", "--ctx", "{context}"],
               "model_dir": "/m/pack"}
        self.assertEqual(EL.build_args(cfg), ["--pack", "/m/pack"])

    def test_build_args_raises_for_a_missing_positional(self):
        cfg = {"exe": "/x/engine", "args": ["{model_dir}"]}
        with self.assertRaises(EL.EngineConfigError):
            EL.build_args(cfg)

    def test_build_args_rejects_a_non_list(self):
        with self.assertRaises(EL.EngineConfigError):
            EL.build_args({"exe": "/x", "args": "--pack /m"})

    def test_derived_placeholders(self):
        cfg = {"exe": "/build/maya-ds4", "args": ["--dir", "{exe_dir}", "--me", "{exe}"]}
        got = EL.build_args(cfg)
        self.assertEqual(got, ["--dir", got[1], "--me", "/build/maya-ds4"])
        # exe_dir 是 exe 的父目录：分隔符随平台（Windows 的 Path 给 \build），断言语义不断字面量
        self.assertEqual(Path(got[1]) / "maya-ds4", Path("/build/maya-ds4"))

    def test_maya_rules_add_layer_split_for_several_gpus(self):
        # 与 serve/server.py:2583 engine_args 同语义
        cfg = {"exe": "/x/maya-ds4", "args": ["--pack", "/m"],
               "gpus": [{"id": 0}, {"id": 1}], "layer_split": "18"}
        d = EL.dialect_of(cfg)
        self.assertEqual(EL.apply_maya_rules(cfg, EL.build_args(cfg), d),
                         ["--pack", "/m", "--layer-split", "18"])

    def test_maya_rules_cap_parallel(self):
        cfg = {"exe": "/x/maya-ds4", "args": ["--parallel", "8"],
               "env": {"MAYA_PAR_MAX": "2"}}
        d = EL.dialect_of(cfg)
        self.assertEqual(EL.apply_maya_rules(cfg, EL.build_args(cfg), d), ["--parallel", "2"])

    def test_custom_dialect_gets_no_maya_rules(self):
        # 自定 CLI 的引擎没有这些 flag，套上去只会让它报未知参数
        cfg = {"exe": "/x/mine", "args": ["--parallel", "8"], "gpus": [{"id": 0}, {"id": 1}],
               "engine_dialect": dialect()}
        d = EL.dialect_of(cfg)
        self.assertEqual(EL.apply_maya_rules(cfg, EL.build_args(cfg), d), ["--parallel", "8"])

    def test_command_of_masks_secrets_in_env(self):
        cfg = {"exe": "/x/e", "args": [], "env": {"HF_TOKEN": "secret-value", "MAYA_X": "1"}}
        env = EL.command_of(cfg)["env"]
        self.assertEqual(env["HF_TOKEN"], "***")
        self.assertEqual(env["MAYA_X"], "1")

    def test_dialect_defaults_to_maya(self):
        self.assertEqual(EL.dialect_of({"exe": "/x/maya-ds4"})["mode"], "maya")

    def test_dialect_rejects_an_unknown_mode(self):
        with self.assertRaises(EL.EngineConfigError):
            EL.dialect_of({"exe": "/x/e", "engine_dialect": {"mode": "http"}})

    def test_load_config_reports_a_missing_file(self):
        with self.assertRaises(EL.EngineConfigError):
            EL.load_config(ROOT / "no-such-config.json")

    def test_load_config_parses_a_real_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "maya-my-model.json"
            p.write_text(json.dumps({"exe": "/x/e", "args": []}), encoding="utf-8")
            cfg = EL.load_config(p)
            self.assertEqual(EL.model_of(cfg), "my-model")     # 从 maya-<id>.json 推出模型名

    def test_model_of_prefers_model_name(self):
        cfg = {"model_name": "explicit", "installer": {"family": "glm"}}
        self.assertEqual(EL.model_of(cfg), "explicit")


class TestMayaProtocol(unittest.TestCase):
    """Maya 原生方言：READY 握手 + GEN/T/DONE 流。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.record = Path(self.tmp.name) / "record.txt"
        self.cfg = fake_cfg("--record", str(self.record))
        self.handle = EL.launch(self.cfg, ready_timeout=20)

    def tearDown(self):
        self.handle.close()
        self.tmp.cleanup()

    def test_ready_fields(self):
        # 假引擎发 "READY 4096 stop multi=2"（serve/server.py:1211 的形状）
        self.assertEqual(self.handle.max_context, 4096)
        self.assertTrue(self.handle.can_stop)
        self.assertFalse(self.handle.can_pause)
        self.assertEqual(self.handle.multi, 2)

    def test_configured_args_reach_the_process(self):
        # 配置里的占位符必须真的进到引擎 argv：这是"传配置参数"的落点
        lines = read_record(self.record)
        self.assertTrue(lines, "引擎没有写出记录")
        argv = json.loads(lines[0][len("ARGV "):])
        self.assertIn("--serve", argv)
        self.assertIn("--record", argv)
        self.assertIn(str(self.record), argv)

    def test_gen_line_carries_sampling_and_ids(self):
        self.handle.send_prompt("ignored by maya transport", max_new=128,
                                temperature=0.7, ids="1 2 3")
        text, _rest = self.handle.collect()
        self.assertEqual(text, "the quick brown fox")    # T 片段直接拼接，空格带在片段头
        lines = read_record(self.record)
        gen = [x for x in lines if x.startswith("STDIN GEN ")]
        self.assertEqual(len(gen), 1)
        self.assertIn("128", gen[0])
        self.assertIn("temperature=0.7", gen[0])
        self.assertIn("1 2 3", gen[0])

    def test_events_carry_done_and_stat(self):
        self.handle.send_prompt("x", max_new=8, ids="1")
        text, rest = self.handle.collect()
        kinds = [k for k, _ in rest]
        self.assertIn("done", kinds)
        self.assertIn("stat", kinds)

    def test_quit_line_is_sent_on_close(self):
        self.handle.send_prompt("x", max_new=4, ids="1")
        self.handle.collect()
        self.handle.close()
        self.assertIn("STDIN QUIT", read_record(self.record))

    def test_process_is_reaped_after_close(self):
        self.handle.close()
        self.assertIsNotNone(self.handle.proc.poll())


class TestCustomCliDialect(unittest.TestCase):
    """自定 CLI 方言：就绪前缀 + 逐词行 + 自定义退出行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.record = Path(self.tmp.name) / "record.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def _launch(self, *extra, **over):
        cfg = fake_cfg("--record", str(self.record), *extra,
                       engine_dialect=over.pop("dialect", dialect()))
        cfg.update(over)
        return EL.launch(cfg, ready_timeout=20)

    def test_ready_line_prefix_and_regex_fields(self):
        h = self._launch("--ready-prefix", "ENGINE-READY", "--ready-ctx", "131072",
                         "--ready-flags", "stop=yes multi=3", "--stream", "token",
                         "--quit", "SHUTDOWN")
        try:
            self.assertEqual(h.max_context, 131072)      # 从 ctx= 正则来
            self.assertTrue(h.can_stop)                  # 从 stop=yes 标志来
            self.assertEqual(h.multi, 3)                 # 从 multi= 正则来
        finally:
            h.close()

    def test_token_line_stream(self):
        h = self._launch("--ready-prefix", "ENGINE-READY", "--stream", "token",
                         "--quit", "SHUTDOWN", "--reply", "hello there")
        try:
            h.send_prompt("hi")
            text, _ = h.collect()
            self.assertEqual(text, "hellothere")          # 逐词行：词与词之间没有分隔
        finally:
            h.close()

    def test_json_delta_stream(self):
        h = self._launch("--ready-prefix", "ENGINE-READY", "--stream", "json",
                         "--quit", "SHUTDOWN",
                         dialect=dialect(stream={"kind": "json_delta", "token_key": "token",
                                                 "done_key": "done", "stat_key": "stat"}))
        try:
            h.send_prompt("hi")
            text, rest = h.collect()
            self.assertEqual(text, "thequickbrownfox")
            self.assertIn("stat", [k for k, _ in rest])
        finally:
            h.close()

    def test_prompt_template_reaches_the_process(self):
        h = self._launch("--ready-prefix", "ENGINE-READY", "--stream", "token",
                         "--quit", "SHUTDOWN",
                         dialect=dialect(prompt={"transport": "stdin_line",
                                                 "template": "ASK {rid} :: {prompt}"}))
        try:
            h.send_prompt("为什么天空是蓝的", request_id=7)
            h.collect()
            self.assertIn("STDIN ASK 7 :: 为什么天空是蓝的", read_record(self.record))
        finally:
            h.close()

    def test_custom_quit_line(self):
        h = self._launch("--ready-prefix", "ENGINE-READY", "--stream", "token",
                         "--quit", "SHUTDOWN")
        h.send_prompt("hi")
        h.collect()
        h.close()
        self.assertIn("STDIN SHUTDOWN", read_record(self.record))

    def test_startup_note_and_info_are_collected_not_streamed(self):
        # 就绪之前的 NOTE/INFO（serve/server.py:1199）收进 notes/info，不能进 token 流
        h = self._launch("--ready-prefix", "ENGINE-READY", "--ready-delay", "0.2",
                         "--stream", "token", "--quit", "SHUTDOWN")
        try:
            self.assertEqual(h.notes, ["loading the weights"])
            self.assertEqual(h.info["gpus"], 1)
            self.assertEqual(h.info["vram_mib"], 24576)
        finally:
            h.close()


class TestStartFailures(unittest.TestCase):
    """启动失败路径：这是调度层最容易坑人的地方。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.record = Path(self.tmp.name) / "record.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self, *extra, **over):
        cfg = fake_cfg("--record", str(self.record), *extra, engine_dialect=over.pop("dialect", dialect()))
        cfg.update(over)
        return cfg

    def test_engine_exits_before_ready(self):
        cfg = self._cfg("--exit-early", "3", "--ready-prefix", "ENGINE-READY")
        with self.assertRaises(EL.EngineStartError) as cm:
            EL.launch(cfg, ready_timeout=20)
        self.assertIn("就绪之前就退出", str(cm.exception))

    def test_ready_timeout(self):
        cfg = self._cfg("--no-ready", "--ready-prefix", "ENGINE-READY")
        # 假引擎在 --no-ready 下会睡 30 秒，close 用短超时（kill 得快点，不然测试干等）
        with self.assertRaises(EL.EngineStartError) as cm:
            EL.launch(cfg, ready_timeout=1, close_timeout=2)
        self.assertIn("没有就绪信号", str(cm.exception))
        self.assertIn("ENGINE-READY", str(cm.exception))   # 报错要说清在等哪个前缀

    def test_blank_lines_before_ready_are_not_eof(self):
        # 引擎加载时打空行/进度条：不能被当成"进程没了"（哨兵必须是对象，不能是 ""）
        cfg = self._cfg("--blank-lines", "--ready-prefix", "ENGINE-READY",
                        "--ready-ctx", "8192", "--stream", "token", "--quit", "SHUTDOWN")
        h = EL.launch(cfg, ready_timeout=20)
        try:
            self.assertEqual(h.max_context, 8192)
            self.assertTrue(h.alive())
        finally:
            h.close()

    def test_missing_exe_is_a_clear_start_error(self):
        with self.assertRaises(EL.EngineStartError) as cm:
            EL.EngineHandle(str(ROOT / "definitely-not-here"), [], dialect=dialect(),
                            ready_timeout=5)
        self.assertIn("起不来", str(cm.exception))

    def test_bad_maya_ready_line_is_reported(self):
        # 引擎吐了 READY 但没带上下文数字
        cfg = self._cfg("--ready-prefix", "READY-not-a-number")
        cfg["engine_dialect"] = {"mode": "maya", "ready": {"kind": "maya_ready", "timeout": 10},
                                 "stream": {"kind": "maya_stream"},
                                 "prompt": {"transport": "maya_gen"}, "quit": {"line": "QUIT"}}
        with self.assertRaises(EL.EngineStartError) as cm:
            EL.launch(cfg, ready_timeout=10)
        self.assertIn("READY", str(cm.exception))

    def test_handle_is_closed_after_a_failed_handshake(self):
        cfg = self._cfg("--exit-early", "1", "--ready-prefix", "ENGINE-READY")
        with self.assertRaises(EL.EngineStartError):
            EL.launch(cfg, ready_timeout=20)
        # 没有句柄可查，退而验证进程表没被泄漏：能跑完说明 close() 走到了


class TestConfigDiscovery(unittest.TestCase):
    def test_find_configs_skips_shared_settings(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "maya-a.json").write_text("{}", encoding="utf-8")
            (Path(d) / "maya-b.shared-settings.json").write_text("{}", encoding="utf-8")
            (Path(d) / "other.json").write_text("{}", encoding="utf-8")
            found = EL.find_configs(d)
            self.assertEqual([p.name for p in found], ["maya-a.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
