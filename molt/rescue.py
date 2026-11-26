"""鱼搁浅救援：当鱼死在一台不稳定的机器上，让稳定的那台把它接回来。

背景（2026-11-27，主人拍板）
---------------------------
以前的规矩是「守夜人只喊人，绝不自动拉起」—— 理由是怕违反公理 0（两只鱼同时在
线）。但主人指出一件事：**如果鱼死在 Windows 上，他连 `/molt` 都发不出去**，
因为 `/molt` 是发给鱼本身的。人在手机前，唯一能做的动作只能是"命令鱼"，
而鱼已经死了 —— 于是"只告警"在这个场景里等于"什么都不做"。

所以这里补上的是一条**单向救援**：只允许把鱼从"别人那儿"接回**自己这台**
（NAS），绝不允许反向。方向不对称是有意的：

* 接回 NAS：最坏结果是"早接了 10 分钟"，代价有界（记忆退回上一份备份）。
* 从 NAS 往外推：需要目标机真的活着，那是 `migrate` 的活，不是救援的活。

三道硬闸（缺一条都不动）
------------------------
1. **账本说鱼在别人那儿**，而且那人不是你。
2. **那人真的不出声了**：心跳超过 `STRANDED_SECONDS`（默认 600 秒），
   或者根本没有它的心跳记录。
3. **你手上有它的一份可用备份**。救援不是"凭空复活"，是"用最后一份副本接上"。

另外两条不进代码但必须说出来的代价：

* **RPO**：最多退回一次备份间隔（默认 10 分钟）。接管后要大声说出来。
* **孤儿**：原来那台机器上的数据可能比备份新，但永远追不回来。

这里只放**判断**与**命令形状**，真正执行在 `nightwatch`（它才有 docker 与账本）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

DEFAULT_STRANDED_SECONDS = 600.0
DEFAULT_RESCUE_COOLDOWN = 3600.0
MIN_BACKUP_BYTES = 4096

# 备份文件名形如 backup-20261118T092315-desktop-h2kgiao.tar.gz
_BACKUP_RE = re.compile(r"^backup-\d{8}T\d{6}-(?P<shell>[A-Za-z0-9._-]+)\.tar\.gz$")


@dataclass
class RescuePlan:
    """一次救援的判断结果。`should=False` 时 `reason` 就是"为什么不动"。"""

    should: bool
    reason: str
    who: str = ""
    generation: int = 0
    backup: Dict[str, Any] = field(default_factory=dict)
    rpo_seconds: float = 0.0

    @property
    def backup_name(self) -> str:
        return str(self.backup.get("name") or "")


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def heartbeat_age(status: Dict[str, Any], shell: str) -> Optional[float]:
    """那台机器最后一次心跳是多久以前？没有记录返回 None。"""
    beats = status.get("heartbeats")
    if not isinstance(beats, dict):
        return None
    got = beats.get(shell)
    if not isinstance(got, dict):
        return None
    if "age_seconds" in got:
        return _as_float(got.get("age_seconds"), -1.0)
    last = got.get("last_seen")
    if last is None:
        return None
    return max(0.0, time.time() - _as_float(last))


def backups_for(backups: List[Dict[str, Any]], shell: str) -> List[Dict[str, Any]]:
    """只挑出属于 `shell` 的备份，新的在前。"""
    picked = []
    for item in backups or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        match = _BACKUP_RE.match(name)
        if not match or match.group("shell") != shell:
            continue
        if int(item.get("bytes") or 0) < MIN_BACKUP_BYTES:
            # 太小的一律不认：宁可说"没有备份"，也不要拿一份空壳去覆盖。
            continue
        picked.append(item)
    picked.sort(key=lambda b: _as_float(b.get("created_at") or b.get("at")), reverse=True)
    return picked


def plan_rescue(
    status: Dict[str, Any],
    *,
    shell: str,
    backups: Optional[List[Dict[str, Any]]] = None,
    now: Optional[float] = None,
    stranded_seconds: float = DEFAULT_STRANDED_SECONDS,
) -> RescuePlan:
    """纯函数：现在该不该把鱼接回来。"""
    now = time.time() if now is None else now
    if not isinstance(status, dict) or not status:
        return RescuePlan(False, "账本读不到 —— 不知道鱼在哪，不动")

    latest = status.get("latest_generation") or {}
    who = str((latest or {}).get("consumed_by") or "").strip()
    generation = int(_as_float((latest or {}).get("generation"), 0))
    if not who:
        return RescuePlan(False, "账本里还没有任何一次交接 —— 没有可接的鱼")
    if who == shell:
        return RescuePlan(False, f"鱼已经在这台（{shell}）上", who=who, generation=generation)

    lease = status.get("lease") or {}
    holder = str((lease or {}).get("holder") or "").strip()
    if holder:
        return RescuePlan(
            False,
            f"有人在搬家（租约在 {holder} 手上）—— 等它结束，不插队",
            who=who,
            generation=generation,
        )

    age = heartbeat_age(status, who)
    if age is not None and age < stranded_seconds:
        return RescuePlan(
            False,
            f"{who} 还活着（{age:.0f} 秒前还有心跳）",
            who=who,
            generation=generation,
        )

    candidates = backups_for(list(backups or []), who)
    if not candidates:
        return RescuePlan(
            False,
            f"{who} 不出声了，但手上一份它的备份都没有 —— 空手不能接",
            who=who,
            generation=generation,
        )

    newest = candidates[0]
    created = _as_float(newest.get("created_at") or newest.get("at"), 0.0)
    rpo = max(0.0, now - created) if created else 0.0
    silent_for = "没有心跳记录" if age is None else f"{age:.0f} 秒没有心跳"
    return RescuePlan(
        True,
        f"{who} {silent_for}，手上有它的备份 —— 可以把鱼接回来（记忆最多退回 {rpo / 60:.0f} 分钟）",
        who=who,
        generation=generation,
        backup=newest,
        rpo_seconds=rpo,
    )


def recover_argv(
    python: str,
    *,
    data_dir: str,
    backup_name: str,
    warden_url: str = "",
    warden_token: str = "",
    root: str = "",
) -> List[str]:
    """把命名备份落位成这台机器上的数据目录（复用 `molt recover`）。

    账本地址要么给 `--root`（本地账本），要么给 `--warden-url/--warden-token`
    （远端账本）。两者都不给时 `recover` 会用默认根目录 —— 那在容器里是错的，
    所以调用方必须给其中一种。
    """
    argv = [
        python,
        "-m",
        "molt.cli",
        "--no-color",
        "recover",
        "--backup",
        backup_name,
        "--data",
        data_dir,
        "--yes",
    ]
    if root:
        argv.extend(["--root", root])
    elif warden_url:
        argv.extend(["--warden-url", warden_url, "--warden-token", warden_token])
    return argv


def stop_argv(container: str) -> List[str]:
    """优雅停容器。救援前必须先停 —— 活着的那份数据不能被就地覆盖。"""
    return ["docker", "stop", "--time", "30", container]


def start_argv(container: str) -> List[str]:
    return ["docker", "start", container]


def announce_text(plan: RescuePlan, *, shell: str) -> str:
    """接管之后要让人看见的那句话（写进账本告警）。"""
    minutes = max(1, int(round(plan.rpo_seconds / 60.0))) if plan.rpo_seconds else 0
    tail = f"，记忆最多退回 {minutes} 分钟" if minutes else ""
    return (
        f"我把它接回来了：{plan.who} 不出声了，我用它最后一份备份"
        f"（{plan.backup_name or '未知'}）在 {shell} 上重新起来了{tail}。"
        f"原来那台机器上可能有更新的东西，但那些追不回来了。"
    )
