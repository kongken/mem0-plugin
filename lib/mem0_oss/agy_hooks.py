"""Antigravity CLI(agy)hooks 的适配层:纯翻译,不含业务逻辑。

脱敏、召回、暂存、配对、捕获全部复用 hooks 模块,与其他宿主语义一致。
与 Claude Code 的差异都收敛在这里:

- 没有 UserPromptSubmit。PreInvocation 在**每次调模型之前**都触发(一轮里有
  十次工具调用就触发十一次),所以要自己认出"新的一轮",见 _is_new_turn。
- Stop 的 payload 没有 assistant 文本,得去 transcriptPath 指向的 JSONL 里取,
  见 _final_reply。
- hook 进程的 cwd 是插件目录,作用域必须按 payload 里的 cwd 算。
- 子 agent 有自己的 conversationId,也会触发同一组 hook;它的"用户输入"是父
  agent 写的,既不召回也不捕获。
- 输出是严格解析的 JSON:多一个未知字段整个输出作废,而且只记日志不报错。

键名是 protojson 的 camelCase。protojson 默认省略零值字段,所以每个字段都按
"可能缺失"处理,缺失的 invocationNum 就是 0。
"""

import dataclasses
import hashlib
import json
import os
import time

from . import config as config_mod
from . import hooks, privacy, state

SOURCE = "antigravity"

# 正常答完一轮。取消、出错、撞到上限的回复不完整,不值得写进记忆
_COMPLETED = "NO_TOOL_CALL"

# Stop 触发时最终回复是否已经落盘没有文档保证。已落盘则零等待;没有就短暂重试,
# 上限必须小 —— Stop hook 是同步的,用户在等它
REPLY_WAIT_SECONDS = 1.0
_REPLY_POLL_SECONDS = 0.1


def _str(payload, key):
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _int(value):
    """protojson 把 int64 编码成字符串,int32 编码成数字,两种都认。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _is_subagent(payload):
    root = _str(payload, "rootConversationId")
    return bool(root) and root != _str(payload, "conversationId")


def _cwd(payload):
    cwd = _str(payload, "cwd")
    if cwd:
        return cwd
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str):
        return paths[0]
    return ""


def _scoped_to_cwd(cfg, payload):
    """把 user_id 的作用域改成按 payload 里的 cwd 算。

    没打开工作区时 cwd 为空,这时退到家目录而不是进程 cwd:后者是插件目录,
    如果它是 git clone 出来的,所有无工作区的对话都会写进本插件仓库的作用域。
    """
    return dataclasses.replace(
        cfg,
        user_id=config_mod.scoped_user_id(
            cfg.raw_user_id,
            _cwd(payload) or os.path.expanduser("~"),
            cfg.scope,
            cfg.scope_key_format,
        ),
    )


def _inject(text):
    """只能是这个形状:systemMessage 是嵌套对象,不是字符串。"""
    if not text:
        return None
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def _read_steps(path):
    """逐行读 transcript。最后一行可能正写到一半,解析不了的行跳过。"""
    steps = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    step = json.loads(line)
                except ValueError:
                    continue
                if isinstance(step, dict):
                    steps.append(step)
    except OSError:
        return []
    return steps


def _last_step_index(path):
    steps = _read_steps(path) if path else []
    return _int(steps[-1].get("step_index")) if steps else -1


def _full_content(path, step):
    """transcript.jsonl 会截断长回复并标在 truncated_fields 里,完整内容在同目录
    的 transcript_full.jsonl。取不到就用截断的 —— 半段回复好过没有。"""
    content = step.get("content")
    if "content" in (step.get("truncated_fields") or []):
        full_path = os.path.join(os.path.dirname(path), "transcript_full.jsonl")
        for candidate in _read_steps(full_path):
            if candidate.get("step_index") == step.get("step_index"):
                content = candidate.get("content") or content
                break
    return content if isinstance(content, str) else ""


def _find_reply(path, after_step):
    """最后一条模型回复。必须晚于本轮开始时的最后一步,且不带工具调用 ——
    否则它是上一轮的回复,或者只是本轮中途的一句过场白。"""
    for step in reversed(_read_steps(path)):
        if _int(step.get("step_index")) <= after_step:
            return ""
        if step.get("type") == "PLANNER_RESPONSE":
            if step.get("tool_calls"):
                return ""
            return _full_content(path, step).strip()
    return ""


def _final_reply(path, after_step):
    if not path:
        return ""
    deadline = time.monotonic() + REPLY_WAIT_SECONDS
    while True:
        reply = _find_reply(path, after_step)
        if reply or time.monotonic() >= deadline:
            return reply
        time.sleep(_REPLY_POLL_SECONDS)


def _is_new_turn(cfg, payload, digest):
    """invocationNum 为 0 就是新的一轮。

    只看它不够:旧版 CLI 的文档没说它是否每轮归零,用户也可能在 agent 干活时
    追加输入。所以输入变了同样算新的一轮。没有旧记录时不能这么推断 —— state
    写不进去的话,每次调模型都会重复注入一遍。
    """
    if _int(payload.get("invocationNum")) == 0:
        return True
    seen = state.load(cfg, _str(payload, "conversationId")).get("agy_turn")
    return bool(seen) and seen != digest


def session_start(cfg, payload):
    """认证探活 + 清理陈旧状态。"""
    if _is_subagent(payload):
        return None
    return _inject(
        hooks.session_start(
            _scoped_to_cwd(cfg, payload),
            {"session_id": _str(payload, "conversationId")},
            source=SOURCE,
        )
    )


def pre_invocation(cfg, payload):
    """每轮第一次调模型前:召回并注入,同时暂存脱敏后的输入。"""
    prompt = _str(payload, "lastUserInput")
    if not cfg.enabled or not prompt.strip() or _is_subagent(payload):
        return None

    session_id = _str(payload, "conversationId")
    digest = hashlib.sha256(privacy.redact(prompt).encode("utf-8")).hexdigest()[:16]
    if not _is_new_turn(cfg, payload, digest):
        return None

    state.update(
        cfg,
        session_id,
        agy_turn=digest,
        agy_step=_last_step_index(_str(payload, "transcriptPath")),
    )
    return _inject(
        hooks.user_prompt(
            _scoped_to_cwd(cfg, payload),
            {"session_id": session_id, "prompt": prompt},
            source=SOURCE,
        )
    )


def stop(cfg, payload):
    """轮结束捕获,等价于 Claude Code 的 Stop。纯副作用,无输出。"""
    if not cfg.enabled or not cfg.auto_capture or _is_subagent(payload):
        return None
    if _str(payload, "terminationReason") != _COMPLETED:
        return None

    session_id = _str(payload, "conversationId")
    stored = state.load(cfg, session_id)
    if not stored.get("prompt"):
        return None  # 没有可配对的输入,不必去等 transcript

    after_step = stored.get("agy_step")
    reply = _final_reply(
        _str(payload, "transcriptPath"),
        after_step if isinstance(after_step, int) else -1,
    )
    if not reply:
        config_mod.debug_log(cfg, "agy stop: no final reply in transcript")
        return None

    hooks.stop(
        _scoped_to_cwd(cfg, payload),
        {
            "session_id": session_id,
            "last_assistant_message": reply,
            "cwd": _cwd(payload),
        },
        source=SOURCE,
    )
    return None
