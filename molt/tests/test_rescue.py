"""鱼搁浅救援：判断要保守，动作要有次序。

这里钉住三件事，每一条都对应一次真实取舍：

1. **不该动的时候不动** —— 鱼在这台、有租约、那台还活着、手上没备份，四种都返回 False。
2. **动的时候次序对** —— 停容器 → recover → 起容器。顺序换了就会在活着的数据上覆盖。
3. **动完要留痕** —— 写 `fish-rescued`（或 `fish-rescue-failed`），并把"记忆退回多久"说出来。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List

import pytest

from molt import rescue
from molt.daemon import nightwatch


# ------------------------------------------------------------------ 夹具


def _status(
    *,
    consumed_by: str = "win-box",
    generation: int = 42,
    heartbeat_age: float | None = 900.0,
    holder: str | None = None,
    shell_for_beat: str = "win-box",
) -> Dict[str, Any]:
    beats: Dict[str, Any] = {}
    if heartbeat_age is not None:
        beats[shell_for_beat] = {"age_seconds": heartbeat_age, "note": "agent"}
    return {
        "current_epoch": 44,
        "latest_generation": {
            "generation": generation,
            "consumed_by": consumed_by,
            "target_shell": consumed_by,
        },
        "lease": {"holder": holder, "state": "no-lease" if holder is None else "held"},
        "heartbeats": beats,
    }


def _backup(name: str = "backup-20261118T092315-win-box.tar.gz", size: int = 12_000_000) -> Dict[str, Any]:
    return {"name": name, "bytes": size, "created_at": time.time() - 600}


# ------------------------------------------------------- plan_rescue 的四种"不动"


def test_it_does_not_move_when_the_fish_is_already_here() -> None:
    plan = rescue.plan_rescue(_status(consumed_by="nas-box"), shell="nas-box", backups=[_backup()])
    assert plan.should is False
    assert "已经在这台" in plan.reason


def test_it_does_not_move_without_a_handoff_yet() -> None:
    status = _status(consumed_by="")
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[_backup()])
    assert plan.should is False
    assert "没有可接的鱼" in plan.reason


def test_it_does_not_jump_a_live_lease() -> None:
    status = _status(holder="win-box")
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[_backup()])
    assert plan.should is False
    assert "租约" in plan.reason


def test_it_does_not_move_while_the_other_shell_still_has_a_heartbeat() -> None:
    status = _status(heartbeat_age=60.0)
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[_backup()], stranded_seconds=600)
    assert plan.should is False
    assert "还活着" in plan.reason


def test_it_refuses_to_move_without_a_backup() -> None:
    status = _status(heartbeat_age=None)
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[])
    assert plan.should is False
    assert "空手" in plan.reason


# ---------------------------------------------------------- 该动的时候：算得对


def test_it_takes_over_when_the_shell_is_silent_and_a_backup_exists() -> None:
    status = _status(heartbeat_age=1200.0)
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[_backup()])
    assert plan.should is True
    assert plan.who == "win-box"
    assert plan.generation == 42
    assert plan.backup_name.endswith("win-box.tar.gz")
    assert plan.rpo_seconds >= 600
    assert "可以把鱼接回来" in plan.reason


def test_a_missing_heartbeat_counts_as_silent_not_as_alive() -> None:
    status = _status(heartbeat_age=None)
    plan = rescue.plan_rescue(status, shell="nas-box", backups=[_backup()])
    assert plan.should is True
    assert "没有心跳记录" in plan.reason


def test_backups_are_filtered_by_shell_and_size() -> None:
    items = [
        _backup("backup-20261118T092315-win-box.tar.gz"),
        _backup("backup-20261117T092315-nas-box.tar.gz"),
        _backup("backup-20261116T092315-win-box.tar.gz", size=10),
        {"name": "somebody-else.tar.gz", "bytes": 12_000_000},
    ]
    got = rescue.backups_for(items, "win-box")
    assert [b["name"] for b in got] == ["backup-20261118T092315-win-box.tar.gz"]


def test_the_announcement_says_how_much_memory_may_be_lost() -> None:
    plan = rescue.plan_rescue(_status(), shell="nas-box", backups=[_backup()])
    text = rescue.announce_text(plan, shell="nas-box")
    assert "win-box" in text
    assert "备份" in text
    assert "分钟" in text


# --------------------------------------------------------- nightwatch：真动手的次序


class FakeWarden:
    def __init__(self, status: Dict[str, Any], backups: List[Dict[str, Any]]) -> None:
        self._status = status
        self._backups = backups
        self.alerts: List[Dict[str, Any]] = []

    def status(self) -> Dict[str, Any]:
        return self._status

    def backups(self) -> List[Dict[str, Any]]:
        return self._backups

    def alert(self, kind: str, message: str, *, shell: str = "", detail: Any = None) -> bool:
        self.alerts.append({"kind": kind, "message": message, "shell": shell, "detail": detail})
        return True


class FakeRunner:
    def __init__(self, codes: Dict[str, int] | None = None) -> None:
        self.calls: List[List[str]] = []
        self.codes = codes or {}

    def __call__(self, argv: List[str], timeout: float):  # noqa: ANN001 - 测试替身
        self.calls.append(list(argv))
        for key, code in self.codes.items():
            if key in argv:
                return code, f"{key} -> {code}"
        return 0, "ok"


def _settings(**over: Any) -> nightwatch.Settings:
    base = dict(
        shell="nas-box",
        container="astrbot",
        warden_url="http://127.0.0.1:6186",
        warden_token="tok",
        log_path="",
        execute=True,
        rescue_enabled=True,
        data_dir="/AstrBot/data",
        python="python3",
    )
    base.update(over)
    return nightwatch.Settings(**base)


def _container(running: bool = False) -> Dict[str, Any]:
    return {"running": running, "status": "exited", "exit_code": 0, "finished_at": "t"}


def test_rescue_stops_then_recovers_then_starts() -> None:
    warden = FakeWarden(_status(heartbeat_age=1200.0), [_backup()])
    runner = FakeRunner()
    alerts = nightwatch.run_once(
        _settings(),
        client=warden,
        state={},
        inspector=lambda name: _container(False),
        runner=runner,
        quiet=True,
    )
    kinds = [a.kind for a in alerts]
    assert "fish-stranded" in kinds
    assert [c[0] for c in runner.calls] == ["docker", "python3", "docker"]
    assert runner.calls[0][:2] == ["docker", "stop"]
    assert "recover" in runner.calls[1] and "--backup" in runner.calls[1]
    assert runner.calls[1][-4:] == ["--warden-url", "http://127.0.0.1:6186", "--warden-token", "tok"]
    assert runner.calls[2][:2] == ["docker", "start"]
    assert [a["kind"] for a in warden.alerts][-1] == "fish-rescued"
    assert "备份" in warden.alerts[-1]["message"]


def test_rescue_is_skipped_during_the_cooldown() -> None:
    warden = FakeWarden(_status(heartbeat_age=1200.0), [_backup()])
    runner = FakeRunner()
    nightwatch.run_once(
        _settings(),
        client=warden,
        state={"last_rescue_at": time.time()},
        inspector=lambda name: _container(False),
        runner=runner,
        quiet=True,
    )
    assert runner.calls == []
    assert "fish-rescued" not in [a["kind"] for a in warden.alerts]


def test_a_failed_recover_is_reported_and_not_marked_as_success() -> None:
    warden = FakeWarden(_status(heartbeat_age=1200.0), [_backup()])
    runner = FakeRunner({"recover": 2})
    state: Dict[str, Any] = {}
    nightwatch.run_once(
        _settings(),
        client=warden,
        state=state,
        inspector=lambda name: _container(False),
        runner=runner,
        quiet=True,
    )
    assert [c[0] for c in runner.calls] == ["docker", "python3"]  # 没有 start
    assert [a["kind"] for a in warden.alerts][-1] == "fish-rescue-failed"
    assert "recover" in warden.alerts[-1]["message"]
    assert float(state.get("last_rescue_at") or 0) == 0.0
    assert float(state.get("last_rescue_attempt_at") or 0) > 0


def test_it_never_rescues_over_a_running_container() -> None:
    warden = FakeWarden(_status(heartbeat_age=1200.0), [_backup()])
    runner = FakeRunner()
    alerts = nightwatch.run_once(
        _settings(),
        client=warden,
        state={},
        inspector=lambda name: _container(True),
        runner=runner,
        quiet=True,
    )
    assert runner.calls == []
    assert "fish-stranded" not in [a.kind for a in alerts]
    assert "possible-double" in [a.kind for a in alerts]
