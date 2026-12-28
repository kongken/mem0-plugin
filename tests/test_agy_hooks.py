import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

from mem0_oss import agy_hooks, cli, config, state
from tests.fake_server import FakeMem0Server
from tests.test_config import make_git_repo
from tests.test_cursor_hooks import _wait_for_capture

LONG_PROMPT = "一条足够长的用户输入,确保会触发召回检索"
OTHER_PROMPT = "另一条足够长的用户输入,同样会触发召回检索"


def injected_text(result):
    """顺带钉死输出形状:agy 严格解析,多一个字段整个输出就作废。"""
    assert set(result) == {"injectSteps"}, result
    (step,) = result["injectSteps"]
    assert set(step) == {"systemMessage"}, step
    assert set(step["systemMessage"]) == {"systemMessage"}, step
    return step["systemMessage"]["systemMessage"]


class AgyHookTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server = FakeMem0Server().start()
        self.addCleanup(self.server.stop)
        self.transcript = os.path.join(self.tmp, "transcript.jsonl")
        # 断言"不捕获"的用例不该每个都真等满一秒
        patcher = mock.patch.object(agy_hooks, "REPLY_WAIT_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_cfg(self, **overrides):
        env = {
            "MEM0_BASE_URL": self.server.base_url,
            "MEM0_API_KEY": "m0sk_test",
            "MEM0_USER_ID": "alice",
            "MEM0_STATE_DIR": os.path.join(self.tmp, "state"),
        }
        env.update(overrides)
        return config.load(env=env, cwd="/tmp/plugin-dir")

    def payload(self, **overrides):
        data = {
            "conversationId": "c1",
            "rootConversationId": "c1",
            "workspacePaths": ["/tmp/proj"],
            "cwd": "/tmp/proj",
            "transcriptPath": self.transcript,
            "lastUserInput": LONG_PROMPT,
        }
        data.update(overrides)
        return {key: value for key, value in data.items() if value is not None}

    def stop_payload(self, **overrides):
        overrides.setdefault("terminationReason", "NO_TOOL_CALL")
        return self.payload(**overrides)

    def write_steps(self, *steps, name="transcript.jsonl"):
        with open(os.path.join(self.tmp, name), "a", encoding="utf-8") as handle:
            for step in steps:
                handle.write(json.dumps(step, ensure_ascii=False) + "\n")

    def searches(self):
        return [r for r in self.server.requests if r["path"] == "/search"]

    def assert_not_captured(self):
        self.assertIsNone(_wait_for_capture(self.server, timeout=0.5))


def user_step(index):
    return {"step_index": index, "type": "USER_INPUT", "content": "<USER_REQUEST>"}


def reply_step(index, text, **extra):
    return dict({"step_index": index, "type": "PLANNER_RESPONSE", "content": text}, **extra)


class TestPreInvocation(AgyHookTestCase):
    def setUp(self):
        super().setUp()
        self.server.set_response(
            "POST", "/search", 200, {"results": [{"id": "1", "memory": "喜欢 vim"}]}
        )

    def test_recalls_as_a_nested_system_message(self):
        got = agy_hooks.pre_invocation(self.make_cfg(), self.payload(invocationNum=0))
        self.assertIn("Recalled Memories", injected_text(got))
        self.assertIn("喜欢 vim", injected_text(got))

    def test_missing_invocation_num_means_zero(self):
        # protojson 默认省略零值字段
        self.assertIsNotNone(agy_hooks.pre_invocation(self.make_cfg(), self.payload()))

    def test_follow_up_model_calls_do_not_recall_again(self):
        cfg = self.make_cfg()
        agy_hooks.pre_invocation(cfg, self.payload())
        # 字符串形式:protojson 对 int64 的编码
        for num in (1, "2"):
            self.assertIsNone(
                agy_hooks.pre_invocation(cfg, self.payload(invocationNum=num)), num
            )
        self.assertEqual(len(self.searches()), 1)

    def test_changed_input_is_a_new_turn_even_when_counter_does_not_reset(self):
        cfg = self.make_cfg()
        agy_hooks.pre_invocation(cfg, self.payload())
        got = agy_hooks.pre_invocation(
            cfg, self.payload(invocationNum=3, lastUserInput=OTHER_PROMPT)
        )
        self.assertIsNotNone(got)
        self.assertEqual(state.load(cfg, "c1")["prompt"], OTHER_PROMPT)

    def test_same_input_in_the_next_turn_recalls_again(self):
        cfg = self.make_cfg()
        agy_hooks.pre_invocation(cfg, self.payload())
        self.assertIsNotNone(agy_hooks.pre_invocation(cfg, self.payload()))

    def test_unwritable_state_does_not_inject_on_every_model_call(self):
        blocker = os.path.join(self.tmp, "file")
        with open(blocker, "w", encoding="utf-8"):
            pass
        cfg = self.make_cfg(MEM0_STATE_DIR=os.path.join(blocker, "state"))
        self.assertIsNotNone(agy_hooks.pre_invocation(cfg, self.payload()))
        self.assertIsNone(agy_hooks.pre_invocation(cfg, self.payload(invocationNum=1)))

    def test_scope_comes_from_payload_cwd(self):
        repo = make_git_repo(self, [("origin", "git@github.com:org/repo.git")])
        agy_hooks.pre_invocation(self.make_cfg(), self.payload(cwd=repo))
        agy_hooks.pre_invocation(
            self.make_cfg(), self.payload(cwd="", workspacePaths=[repo])
        )
        self.assertEqual(
            [r["body"]["filters"]["user_id"] for r in self.searches()],
            ["alice:project:github.com/org/repo"] * 2,
        )

    def test_without_workspace_scope_is_home_not_the_plugin_dir(self):
        cfg = self.make_cfg()
        with mock.patch.dict(os.environ, {"HOME": self.tmp, "USERPROFILE": self.tmp}):
            agy_hooks.pre_invocation(cfg, self.payload(cwd="", workspacePaths=[]))
        expected = config.scoped_user_id("alice", self.tmp, "project", "raw")
        got = self.searches()[0]["body"]["filters"]["user_id"]
        self.assertEqual(got, expected)
        self.assertNotEqual(got, cfg.user_id)

    def test_stash_and_query_are_redacted(self):
        cfg = self.make_cfg()
        agy_hooks.pre_invocation(
            cfg, self.payload(lastUserInput="api_key=supersecret123 " + LONG_PROMPT)
        )
        self.assertNotIn("supersecret123", json.dumps(state.load(cfg, "c1")))
        self.assertNotIn("supersecret123", json.dumps(self.searches()[0]["body"]))

    def test_silent_for_subagents_empty_input_and_disabled_plugin(self):
        cases = [
            (self.make_cfg(), self.payload(conversationId="child")),
            (self.make_cfg(), self.payload(lastUserInput=" ")),
            (self.make_cfg(), self.payload(lastUserInput=None)),
            (self.make_cfg(MEM0_BASE_URL=""), self.payload()),
        ]
        for cfg, payload in cases:
            self.assertIsNone(agy_hooks.pre_invocation(cfg, payload))
        self.assertEqual(self.searches(), [])

    def test_missing_root_conversation_id_is_not_a_subagent(self):
        got = agy_hooks.pre_invocation(
            self.make_cfg(), self.payload(rootConversationId=None)
        )
        self.assertIsNotNone(got)


class TestStop(AgyHookTestCase):
    def start_turn(self, cfg, **overrides):
        self.write_steps(user_step(0))
        agy_hooks.pre_invocation(cfg, self.payload(**overrides))

    def captured_reply(self):
        req = _wait_for_capture(self.server)
        self.assertIsNotNone(req, "capture 子进程没有把记忆写到服务端")
        return req["body"]["messages"][1]["content"]

    def test_pairs_input_with_final_reply(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(
            reply_step(1, "我先看看", tool_calls=[{"name": "run_command"}]),
            {"step_index": 2, "type": "GENERIC", "content": "工具输出"},
            reply_step(3, "最终回复"),
            {"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "x"},
        )
        self.assertIsNone(agy_hooks.stop(cfg, self.stop_payload()))
        body = _wait_for_capture(self.server)["body"]
        self.assertEqual(
            [(m["role"], m["content"]) for m in body["messages"]],
            [("user", LONG_PROMPT), ("assistant", "最终回复")],
        )
        self.assertEqual(body["metadata"]["source"], "antigravity")
        self.assertEqual(body["metadata"]["cwd"], "/tmp/proj")
        self.assertNotIn("prompt", state.load(cfg, "c1"))

    def test_recall_and_capture_share_the_same_scope(self):
        repo = make_git_repo(self, [("origin", "git@github.com:org/repo.git")])
        cfg = self.make_cfg()
        self.start_turn(cfg, cwd=repo)
        self.write_steps(reply_step(1, "答"))
        agy_hooks.stop(cfg, self.stop_payload(cwd=repo))
        capture = _wait_for_capture(self.server)
        self.assertEqual(
            capture["body"]["user_id"], self.searches()[0]["body"]["filters"]["user_id"]
        )

    def test_truncated_reply_is_read_from_the_full_transcript(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(
            reply_step(1, "开头<truncated 9 bytes>", truncated_fields=["content"])
        )
        self.write_steps(
            user_step(0), reply_step(1, "开头中间结尾"), name="transcript_full.jsonl"
        )
        agy_hooks.stop(cfg, self.stop_payload())
        self.assertEqual(self.captured_reply(), "开头中间结尾")

    def test_truncated_reply_is_kept_when_full_transcript_is_missing(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(reply_step(1, "开头", truncated_fields=["content"]))
        agy_hooks.stop(cfg, self.stop_payload())
        self.assertEqual(self.captured_reply(), "开头")

    def test_waits_for_a_reply_that_is_flushed_late(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)

        def flush_later():
            time.sleep(0.2)
            self.write_steps(reply_step(1, "迟到的回复"))

        writer = threading.Thread(target=flush_later)
        with mock.patch.object(agy_hooks, "REPLY_WAIT_SECONDS", 5.0):
            writer.start()
            agy_hooks.stop(cfg, self.stop_payload())
        writer.join()
        self.assertEqual(self.captured_reply(), "迟到的回复")

    def test_never_pairs_with_the_previous_turns_reply(self):
        # 本轮的步骤一条都还没落盘时,文件末尾就是上一轮的回复
        cfg = self.make_cfg()
        self.write_steps(user_step(0), reply_step(1, "上一轮的回复"))
        agy_hooks.pre_invocation(cfg, self.payload())
        agy_hooks.stop(cfg, self.stop_payload())
        self.assert_not_captured()

    def test_half_written_last_line_is_ignored(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(reply_step(1, "最终回复"))
        with open(self.transcript, "a", encoding="utf-8") as handle:
            handle.write('{"step_index": 2, "type": "PLANN')
        agy_hooks.stop(cfg, self.stop_payload())
        self.assertEqual(self.captured_reply(), "最终回复")

    def test_no_capture_when_last_response_is_a_tool_call(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(reply_step(1, "我先看看", tool_calls=[{"name": "x"}]))
        agy_hooks.stop(cfg, self.stop_payload())
        self.assert_not_captured()

    def test_no_capture_for_incomplete_turns_or_subagents(self):
        cfg = self.make_cfg()
        self.start_turn(cfg)
        self.write_steps(reply_step(1, "半截回复"))
        for overrides in (
            {"terminationReason": "USER_CANCELED"},
            {"terminationReason": "ERROR"},
            {"terminationReason": ""},
            {"conversationId": "child"},
        ):
            agy_hooks.stop(cfg, self.stop_payload(**overrides))
        agy_hooks.stop(self.make_cfg(MEM0_AUTO_CAPTURE="0"), self.stop_payload())
        self.assert_not_captured()

    def test_no_capture_without_a_readable_transcript(self):
        cfg = self.make_cfg()
        agy_hooks.pre_invocation(cfg, self.payload())
        agy_hooks.stop(cfg, self.stop_payload(transcriptPath=None))
        agy_hooks.stop(cfg, self.stop_payload())  # 路径在,文件不存在
        self.assert_not_captured()

    def test_returns_without_waiting_when_there_is_nothing_to_pair(self):
        with mock.patch.object(agy_hooks, "REPLY_WAIT_SECONDS", 30.0):
            started = time.monotonic()
            agy_hooks.stop(self.make_cfg(), self.stop_payload())
        self.assertLess(time.monotonic() - started, 5)


class TestSessionStart(AgyHookTestCase):
    def test_quiet_when_probe_succeeds(self):
        self.assertIsNone(agy_hooks.session_start(self.make_cfg(), self.payload()))

    def test_auth_failure_warns_once(self):
        self.server.set_response("GET", "/memories", 401, {"detail": "nope"})
        cfg = self.make_cfg()
        first = agy_hooks.session_start(cfg, self.payload())
        self.assertIn("m0sk_", injected_text(first))
        self.assertIsNone(agy_hooks.session_start(cfg, self.payload()))

    def test_subagent_does_not_probe(self):
        agy_hooks.session_start(self.make_cfg(), self.payload(conversationId="child"))
        self.assertEqual(self.server.requests, [])


class TestAgyHookCli(unittest.TestCase):
    """走 cli.main → config_mod.load(),隔离理由同 TestPiHookCli。"""

    NO_OPINION = {"session-start": {}, "pre-invocation": {}, "stop": {"decision": ""}}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("MEM0_")}
        clean["MEM0_STATE_DIR"] = self.tmp
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, argv, stdin_text):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(argv)
        self.assertEqual(len(out.getvalue().splitlines()), 1, "stdout 必须恰好一行 JSON")
        return code, json.loads(out.getvalue())

    def test_always_emits_valid_json(self):
        # 空 stdout 会被 agy 记成解析失败,所以垃圾输入、插件停用都要有输出
        for event, expected in self.NO_OPINION.items():
            for stdin_text in ("", "not json", "[]", '{"conversationId":"c1"}'):
                self.assertEqual(
                    self._run(["agy-hook", event], stdin_text), (0, expected), event
                )

    def test_unknown_event_exits_zero(self):
        self.assertEqual(self._run(["agy-hook", "no-such-event"], ""), (0, {}))

    def test_swallows_base_exception_from_handler(self):
        def boom(cfg, payload):
            raise SystemExit(3)

        for event, expected in self.NO_OPINION.items():
            with mock.patch.dict(cli._AGY_HANDLERS, {event: boom}):
                self.assertEqual(self._run(["agy-hook", event], "{}"), (0, expected))

    def test_pre_invocation_emits_recall(self):
        server = FakeMem0Server().start()
        self.addCleanup(server.stop)
        server.set_response("POST", "/search", 200, {"results": [{"id": "1", "memory": "记忆甲"}]})
        os.environ["MEM0_BASE_URL"] = server.base_url
        code, out = self._run(
            ["agy-hook", "pre-invocation"],
            json.dumps({"conversationId": "c1", "cwd": self.tmp, "lastUserInput": LONG_PROMPT}),
        )
        self.assertEqual(code, 0)
        self.assertIn("记忆甲", injected_text(out))


if __name__ == "__main__":
    unittest.main()
