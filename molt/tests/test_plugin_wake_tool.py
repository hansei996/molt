"""自然语言唤机那一层的测试。

这一层值得测的不是 HTTP，而是**判断**：

- 人说的「电脑」「nas」「desk」落到账本里的哪一台；
- 已经在跑的时候不重复发（否则"唤醒成功"会变成一种错觉）；
- 没有 MAC 就明说叫不醒，不要发一个注定没人收的包；
- 同一台 60 秒内不重复发（防止一句"叫醒它"被重试六次）；
- 有歧义时把候选列出来，而不是挑一个最像的。

发封包这件事只在最后一个用例里发生，且 client 是假的。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO / "plugin" / "machine_tools.py"


def _load():
    """按文件路径加载 `plugin/machine_tools.py`（插件不在包里，没法 import）。"""
    name = "_molt_machine_tools"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass 解析注解需要它
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


mt = _load()


def _status(*, desktop_alive=False, desk_mac="D8-BB-C1-11-C3-D2"):
    return {
        "shells": {
            "ugreen-776b-8b7896df": {"role": "nas", "wake_mac": ""},
            "desktop-h2kgiao": {"role": "desktop", "wake_mac": desk_mac},
        },
        "heartbeats": {
            "ugreen-776b-8b7896df": {"age_seconds": 3.0},
            "desktop-h2kgiao": {"age_seconds": 2.0 if desktop_alive else 900.0},
        },
    }


class _Client:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def wake_shell(self, shell):
        if self.fail:
            raise RuntimeError(self.fail)
        self.calls.append(shell)
        return {"ok": True}


# -- 解析目标 -----------------------------------------------------------------


def test_a_role_word_finds_the_only_machine_with_that_role():
    assert mt.resolve_target(_status(), "电脑") == ("desktop-h2kgiao", "")
    assert mt.resolve_target(_status(), "nas") == ("ugreen-776b-8b7896df", "")


def test_exact_name_and_unique_prefix_still_work():
    assert mt.resolve_target(_status(), "desktop-h2kgiao")[0] == "desktop-h2kgiao"
    assert mt.resolve_target(_status(), "desk")[0] == "desktop-h2kgiao"


def test_two_machines_with_the_same_role_are_an_ambiguity_not_a_guess():
    status = _status()
    status["shells"]["desktop-second"] = {"role": "desktop", "wake_mac": "AA-BB-CC-DD-EE-FF"}
    name, error = mt.resolve_target(status, "电脑")
    assert name == ""
    assert "多台" in error


def test_an_unknown_word_lists_what_the_ledger_actually_has():
    decision = mt.decide(_status(), "客厅那台游戏机")
    assert decision.action == "unknown"
    assert "desktop-h2kgiao" in decision.candidates


# -- 判断 ---------------------------------------------------------------------


def test_a_machine_that_is_already_up_is_not_woken_again():
    decision = mt.decide(_status(desktop_alive=True), "电脑")
    assert decision.action == "already"
    assert "已经在跑" in decision.text


def test_without_a_mac_it_says_it_cannot_wake_instead_of_firing_blindly():
    decision = mt.decide(_status(desk_mac=""), "电脑")
    assert decision.action == "no-mac"
    assert "molt declare" in decision.text


def test_the_cooldown_stops_repeat_packets():
    decision = mt.decide(_status(), "电脑", last_wake_at={"desktop-h2kgiao": 1_000.0}, now=1_030.0)
    assert decision.action == "cooling"
    assert "再等" in decision.text


def test_after_the_cooldown_it_is_willing_again():
    decision = mt.decide(_status(), "电脑", last_wake_at={"desktop-h2kgiao": 1_000.0}, now=1_070.0)
    assert decision.action == "wake"


# -- 真的发（client 是假的） ---------------------------------------------------


def test_wake_sends_exactly_one_packet_and_remembers_when(tmp_path):
    client = _Client()
    state = mt.WakeState(tmp_path / "wake_state.json")
    sent, text = mt.wake(_status(), client, "电脑", state=state, now=1_000.0)
    assert sent is True
    assert client.calls == ["desktop-h2kgiao"]
    assert state.load()["desktop-h2kgiao"] == 1_000.0
    assert json.loads((tmp_path / "wake_state.json").read_text(encoding="utf-8"))


def test_the_second_call_within_a_minute_does_not_send_again(tmp_path):
    client = _Client()
    state = mt.WakeState(tmp_path / "wake_state.json")
    mt.wake(_status(), client, "电脑", state=state, now=1_000.0)
    sent, text = mt.wake(_status(), client, "电脑", state=state, now=1_010.0)
    assert sent is False
    assert client.calls == ["desktop-h2kgiao"]
    assert "刚刚才叫过" in text


def test_a_broken_client_is_reported_not_swallowed(tmp_path):
    sent, text = mt.wake(
        _status(), _Client(fail="账本 502"), "电脑", state=mt.WakeState(tmp_path / "s.json")
    )
    assert sent is False
    assert "502" in text


# -- 工具注册面 ---------------------------------------------------------------


def test_the_tool_is_registered_with_a_parseable_docstring():
    source = (REPO / "plugin" / "main.py").read_text(encoding="utf-8")
    assert '@filter.llm_tool(name="molt_wake_machine")' in source
    start = source.index('@filter.llm_tool(name="molt_wake_machine")')
    doc = source[start : start + 4000]
    assert "Args:" in doc
    assert "target(string):" in doc
    # 只叫醒，不关机：这个工具的说明里不能出现"关机由它做"这类承诺。
    assert "不会关机" in doc


def test_state_file_name_is_the_one_the_plugin_uses():
    assert mt.STATE_FILENAME == "wake_state.json"

# -- 另外两件：搬家与关机 -------------------------------------------------------


def test_power_problem_refuses_the_ledger_host():
    assert mt.power_problem(_status(), "ugreen-776b-8b7896df")
    assert mt.power_problem(_status(), "desktop-h2kgiao") == ""


def test_cooldown_left_counts_down_then_releases():
    assert mt.cooldown_left({}, "migrate", seconds=300.0, now=1000.0) == 0
    assert mt.cooldown_left({"migrate": 900.0}, "migrate", seconds=300.0, now=1000.0) == 200
    assert mt.cooldown_left({"migrate": 900.0}, "migrate", seconds=300.0, now=1200.0) == 0


def test_the_three_tools_are_registered_and_parseable():
    source = (REPO / "plugin" / "main.py").read_text(encoding="utf-8")
    for name in ("molt_wake_machine", "molt_migrate_now", "molt_shutdown_shell"):
        marker = f'@filter.llm_tool(name="{name}")'
        assert marker in source
        start = source.index(marker)
        doc = source[start : start + 4200]
        assert "Args:" in doc, name
        assert "target(string):" in doc, name


def test_the_migrate_tool_goes_through_confirm_not_a_shortcut():
    source = (REPO / "plugin" / "main.py").read_text(encoding="utf-8")
    start = source.index('@filter.llm_tool(name="molt_migrate_now")')
    block = source[start : start + 6000]
    assert 'self._mover.handle("confirm")' in block
    # 不给它绕开"叫不醒就不搬"的机会：这个工具里不该直接起子进程。
    assert "run_plan(" not in block
    assert "Popen(" not in block

