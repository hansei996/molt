"""「让它去把另一台机器叫醒」—— 自然语言那一层的判断。

## 为什么这层值得单独存在

主人 2026-11-27 的要求原话：

> 可以赋予一下鱼一些权利，比如我跟它说，让它去打开我的电脑，
> 它就自动唤醒 windows 机器，自然语言交互，就不用发 /molt 了

所以这里要解决的不是"怎么发魔术封包"（`molt/wake.py` 早就会了），
而是**"人随口说的那句话，指的是哪台机器，以及现在到底该不该叫它"**。

## 三条边界

1. **只能叫醒，不能关掉**。关机要一张会过期的票、要人 confirm，
   这条路一个字节都不碰电源。方向不对称：叫错一次是多等 30 秒，
   关错一次是人正在用的机器黑掉。
2. **已经在跑就不叫**。心跳 25 秒内说明它活着 —— 再发封包没有意义，
   还会让人以为"刚才那次唤醒起作用了"。
3. **有歧义就不猜**。账本里两台 desktop、或者人说的词对不上任何一台，
   就把候选列出来让他选。选错触发不了事故，但会让人不再信任这个入口。

## 与 `/molt machine on` 的关系

同一条路（`POST /wake {"shell": …}`，由账本所在的那台机器发包），
差别只在于"谁决定目标"：命令行由人给编号，这里由模型从人话里解析。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from molt import machines

#: 心跳多新算"它现在就在跑"。与 `molt machine list` / 看门狗同一判据。
ALIVE_SECONDS = 25.0

#: 同一台机器两次唤机之间至少隔多久。60 秒够开机流程走完第一段，
#: 又不至于让人一句"叫醒它"等两分钟才能重试。
COOLDOWN_SECONDS = 60.0

#: 人话里的角色别名。只认能唯一指向一台的；多于一台就报歧义。
ROLE_ALIASES = {
    "desktop": ("电脑", "台式机", "台式", "主机", "windows", "win", "desktop", "pc"),
    "nas": ("nas", "群晖", "服务器", "nas机", "存储"),
    "cloud": ("云", "cloud", "云主机"),
}

STATE_FILENAME = "wake_state.json"


@dataclass
class WakeDecision:
    action: str  # "wake" | "already" | "cooling" | "unknown" | "ambiguous" | "no-mac"
    text: str
    target: str = ""
    candidates: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.action == "wake"


def _age(status: Dict[str, Any], shell: str) -> Optional[float]:
    beat = ((status or {}).get("heartbeats") or {}).get(shell) or {}
    age = beat.get("age_seconds")
    try:
        return float(age)
    except (TypeError, ValueError):
        return None


def target_list(status: Dict[str, Any]) -> List[Dict[str, Any]]:
    """账本里现在有哪些机器。只列出现过的，不编。"""
    status = status or {}
    shells = status.get("shells") or {}
    out: List[Dict[str, Any]] = []
    for name in machines.ordered_shells(shells):
        attrs = shells.get(name) or {}
        age = _age(status, name)
        out.append(
            {
                "name": name,
                "role": str(attrs.get("role") or ""),
                "wake_mac": str(attrs.get("wake_mac") or ""),
                "alive": age is not None and age <= ALIVE_SECONDS,
                "heartbeat_age": age,
                "label": machines.alive_text(age),
            }
        )
    return out


def _by_role(status: Dict[str, Any], text: str) -> List[str]:
    """人说的词如果等于某个角色别名，返回该角色下所有壳的名字。"""
    word = str(text or "").strip().lower()
    if not word:
        return []
    for role, aliases in ROLE_ALIASES.items():
        if word in aliases:
            return [
                str(name)
                for name, attrs in (status.get("shells") or {}).items()
                if str((attrs or {}).get("role") or "").lower() == role
            ]
    return []


def resolve_target(status: Dict[str, Any], text: str) -> Tuple[str, str]:
    """把一句人话落成一台机器。返回 `(壳名, 错误)`；没对上就 `("", 人话)`。"""
    raw = str(text or "").strip()
    if not raw:
        return "", "没说去哪台。"
    shells = (status or {}).get("shells") or {}
    by_role = _by_role(status, raw)
    if len(by_role) == 1:
        return by_role[0], ""
    if len(by_role) > 1:
        return "", "账本里有多台这种机器（{}），你要哪台？".format("、".join(sorted(by_role)))
    name, error = machines.resolve(raw, shells)
    if name:
        return name, ""
    return "", error


def decide(
    status: Dict[str, Any],
    text: str,
    *,
    last_wake_at: Dict[str, float] | None = None,
    now: Optional[float] = None,
) -> WakeDecision:
    """该不该、能不能叫醒。**只判断，不发包。**"""
    moment = float(now if now is not None else time.time())
    target, error = resolve_target(status, text)
    if not target:
        names = [t["name"] for t in target_list(status)]
        return WakeDecision(
            "ambiguous" if "多台" in error else "unknown",
            error or "账本里没有这台机器。",
            candidates=names,
        )

    shells = (status or {}).get("shells") or {}
    attrs = shells.get(target) or {}
    age = _age(status, target)
    if age is not None and age <= ALIVE_SECONDS:
        return WakeDecision(
            "already",
            f"{target} 已经在跑了（心跳 {age:.0f} 秒前），不用叫。",
            target=target,
        )

    mac = str(attrs.get("wake_mac") or "").strip()
    if not mac:
        return WakeDecision(
            "no-mac",
            f"账本里没有 {target} 的 MAC，叫不醒它。先登记一次："
            f"molt declare --shell {target} --wake-mac AA-BB-CC-DD-EE-FF",
            target=target,
        )

    last = float((last_wake_at or {}).get(target) or 0.0)
    waited = moment - last
    if last and waited < COOLDOWN_SECONDS:
        left = int(COOLDOWN_SECONDS - waited)
        return WakeDecision(
            "cooling",
            f"{target} 刚刚才叫过（{int(waited)} 秒前），再等 {left} 秒。",
            target=target,
        )

    return WakeDecision(
        "wake",
        f"发一个魔术封包到 {target}（{mac}）。它开机大约 20–40 秒，"
        "起来之后账本里能看到它的心跳。",
        target=target,
    )


def cooldown_left(
    last: Dict[str, float], key: str, *, seconds: float, now: Optional[float] = None
) -> int:
    """这个动作还要等几秒。0 表示现在就可以做。

    `last` 就是 `WakeState.load()` 出来的那张表 —— 它只是一个"名字 → 时间"的
    字典，唤醒、搬家、关机可以共用同一个文件，靠 key 前缀区分。
    """
    moment = float(now if now is not None else time.time())
    stamp = float((last or {}).get(str(key)) or 0.0)
    if not stamp:
        return 0
    waited = moment - stamp
    if waited >= float(seconds):
        return 0
    return int(float(seconds) - waited)


def power_problem(status: Dict[str, Any], target: str) -> str:
    """这台机器能不能被关。返回 `""` 表示可以。

    唯一的硬不变量在账本那边（`warden.request_power` 也会拒），这里提前拦一次
    只是为了让模型拿到一句能转述给人听的话，而不是一个 HTTP 400。
    """
    attrs = ((status or {}).get("shells") or {}).get(str(target)) or {}
    role = str(attrs.get("role") or "").strip().lower()
    if role == "nas":
        return (
            f"{target} 的 role 是 nas —— 它是账本所在的那台机器。"
            "关掉它之后，别的壳再也读不到鱼在哪，整条链会停在「谁也不知道」上。"
        )
    return ""


class WakeState:
    """记住"最后一次叫某台是什么时候"。原子写，读坏了当没有。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> Dict[str, float]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: Dict[str, float] = {}
        for key, value in data.items():
            try:
                out[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    def mark(self, shell: str, *, now: Optional[float] = None) -> None:
        data = self.load()
        data[str(shell)] = float(now if now is not None else time.time())
        try:
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:  # pragma: no cover - 记不下来不该弄坏一次对话
            pass


def wake(
    status: Dict[str, Any],
    client: Any,
    text: str,
    *,
    state: Optional[WakeState] = None,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    """判断 + 发包。返回 `(是否发出去了, 给主人看的一句话)`。

    调用方（插件工具）负责"有没有被允许"这件事，这里只管做对。
    """
    last = state.load() if state is not None else {}
    decision = decide(status, text, last_wake_at=last, now=now)
    if not decision.ok:
        extra = ""
        if decision.candidates:
            extra = "现在账本里有：" + "、".join(decision.candidates)
        return False, decision.text + (("\n" + extra) if extra else "")

    try:
        client.wake_shell(decision.target)
    except Exception as exc:  # noqa: BLE001 - 叫不醒要把原因原样说出来
        return False, f"叫醒信号没发出去：{exc}"

    if state is not None:
        state.mark(decision.target, now=now)
    return True, decision.text
