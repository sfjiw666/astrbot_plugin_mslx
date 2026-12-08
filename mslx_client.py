"""MSLX 桥接 API 客户端与格式化工具。

负责与 mslx-plugin-astrbot-bridge 的 REST API 通信：
- 统一鉴权（X-Bridge-Token）
- 错误归一化（BridgeError）
- 服务器名称模糊解析
- 面向聊天展示的格式化输出
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import aiohttp

# 实例状态码 -> (文案, emoji)
STATUS_TEXT = {
    0: ("未启动", "⚪"),
    1: ("启动中", "🟡"),
    2: ("运行中", "🟢"),
    3: ("停止中", "🟠"),
    4: ("重启中", "🔄"),
}


class BridgeError(Exception):
    """桥接 API 调用异常。status 为 HTTP 状态码（网络异常时为 0）。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class MslxClient:
    """MSLX 桥接 API 客户端（aiohttp 异步实现）。"""

    def __init__(self, base_url: str, token: str, timeout: int = 30):
        base = (base_url or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "http://" + base
        self._base = base
        self._token = (token or "").strip()
        self._timeout = aiohttp.ClientTimeout(total=max(5, int(timeout)))
        self._session: Optional[aiohttp.ClientSession] = None

    # ---------- 生命周期 ----------

    async def ensure_session(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------- 基础请求 ----------

    @property
    def configured(self) -> bool:
        return bool(self._base and self._token)

    async def _request(self, method: str, path: str, payload: Any = None,
                       extra_timeout: int = 0) -> dict:
        if not self.configured:
            raise BridgeError("尚未配置 MSLX 面板地址或桥接令牌，请先在插件配置中填写")
        await self.ensure_session()

        url = self._base + path
        headers = {"X-Bridge-Token": self._token}
        timeout = self._timeout
        if extra_timeout > 0:
            timeout = aiohttp.ClientTimeout(total=max(self._timeout.total or 30, extra_timeout))

        try:
            async with self._session.request(
                method, url, headers=headers, json=payload, timeout=timeout
            ) as resp:
                text = await resp.text()
                try:
                    body = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    body = {}
                if resp.status != 200:
                    message = body.get("message") if isinstance(body, dict) else None
                    raise BridgeError(message or f"HTTP {resp.status}", status=resp.status)
                return body if isinstance(body, dict) else {"code": 200, "data": body}
        except aiohttp.ClientError as e:
            raise BridgeError(f"无法连接 MSLX（{e}），请检查面板地址与网络", status=0) from e
        except asyncio.TimeoutError as e:
            raise BridgeError("请求超时，请检查网络或调大超时时间", status=0) from e

    async def get(self, path: str, extra_timeout: int = 0) -> dict:
        return await self._request("GET", path, extra_timeout=extra_timeout)

    async def post(self, path: str, payload: Any = None, extra_timeout: int = 0) -> dict:
        return await self._request("POST", path, payload=payload, extra_timeout=extra_timeout)

    async def delete(self, path: str, extra_timeout: int = 0) -> dict:
        return await self._request("DELETE", path, extra_timeout=extra_timeout)

    # ---------- 业务 API ----------

    async def ping(self) -> dict:
        return (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/ping")).get("data") or {}

    async def host(self) -> dict:
        return (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/host")).get("data") or {}

    async def list_servers(self) -> list:
        data = (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers")).get("data")
        return data if isinstance(data, list) else []

    async def server_detail(self, server_id: int) -> dict:
        data = (
            await self.get(f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}")
        ).get("data")
        return data or {}

    async def server_logs(self, server_id: int, lines: int = 50) -> dict:
        return (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/logs?lines={int(lines)}"
            )
        ).get("data") or {}

    async def start(self, server_id: int, wait_seconds: int = 0, skip_eula: bool = False) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/start",
            {"skip_eula": skip_eula, "wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "启动指令已下发"

    async def stop(self, server_id: int, wait_seconds: int = 0) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/stop",
            {"wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "停止指令已下发"

    async def restart(self, server_id: int, wait_seconds: int = 0) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/restart",
            {"wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "重启指令已下发"

    async def kill(self, server_id: int) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/kill"
        )
        return body.get("message") or "已强制终止"

    async def send_command(self, server_id: int, command: str) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/command",
            {"command": command},
        )
        return body.get("message") or "指令已发送"

    async def create_server(self, payload: dict) -> dict:
        body = await self.post(
            "/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers", payload
        )
        return body.get("data") or {}

    async def delete_server(self, server_id: int, delete_files: bool = False) -> str:
        body = await self.delete(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}"
            f"?deleteFiles={'true' if delete_files else 'false'}"
        )
        return body.get("message") or "实例已删除"

    async def events(self, since_id: int = 0) -> dict:
        return (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/events?sinceId={int(since_id)}"
            )
        ).get("data") or {}


# ---------- 名称解析 ----------


async def resolve_server(client: MslxClient, name: str) -> Any:
    """按名称/ID 模糊解析实例。

    匹配成功返回实例 dict；无法唯一确定时抛出带候选列表的 BridgeError。
    """
    servers = await client.list_servers()
    if not servers:
        raise BridgeError("MSLX 上还没有任何服务器实例")

    query = (name or "").strip()
    if not query:
        raise BridgeError("请指定服务器名称，例如：生存服。当前有：" + format_server_names(servers))

    # 1. 精确 ID
    if query.isdigit():
        for s in servers:
            if str(s.get("id")) == query:
                return s

    lowered = query.lower()

    # 2. 精确名称（忽略大小写）
    exact = [s for s in servers if str(s.get("name", "")).lower() == lowered]
    if len(exact) == 1:
        return exact[0]

    # 3. 子串匹配（名称与标签）
    fuzzy = [
        s
        for s in servers
        if lowered in str(s.get("name", "")).lower()
        or any(lowered in str(t).lower() for t in s.get("tags", []) or [])
    ]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        raise BridgeError(
            "匹配到多个实例，请更具体一些：" + format_server_names(fuzzy)
        )
    raise BridgeError("没有找到匹配的实例。当前有：" + format_server_names(servers))


# ---------- 格式化 ----------


def format_server_names(servers: list) -> str:
    return "、".join(f"{s.get('name')}(ID:{s.get('id')})" for s in servers)


def status_label(status: Any) -> str:
    try:
        text, icon = STATUS_TEXT.get(int(status), ("未知", "❓"))
    except (TypeError, ValueError):
        return "未知 ❓"
    return f"{icon} {text}"


def format_uptime(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "未知"
    if total <= 0:
        return "-"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes and not days:
        parts.append(f"{minutes}分钟")
    return "".join(parts) or "刚刚"


def format_servers(servers: list) -> str:
    if not servers:
        return "📭 MSLX 上还没有任何服务器实例。"
    lines = ["📋 MSLX 实例列表："]
    running = 0
    for s in servers:
        is_running = bool(s.get("running"))
        if is_running:
            running += 1
        players = s.get("onlinePlayers") or 0
        player_text = f" · 👤{players}" if is_running else ""
        uptime = (
            f" · 已运行 {format_uptime(s.get('uptimeSeconds'))}" if is_running else ""
        )
        lines.append(
            f"  {status_label(s.get('status'))} {s.get('name')} (ID:{s.get('id')})"
            f"{uptime}{player_text}"
        )
    lines.append(f"\n共 {len(servers)} 个实例，其中 {running} 个运行中。")
    return "\n".join(lines)


def format_server_detail(d: dict) -> str:
    if not d:
        return "未获取到实例信息。"
    running = bool(d.get("running"))
    lines = [
        f"🖥 {d.get('name')} (ID:{d.get('id')})",
        f"状态：{status_label(d.get('status'))}",
        f"核心：{d.get('core') or '-'}",
    ]
    if d.get("tags"):
        lines.append(f"标签：{'、'.join(d.get('tags'))}")
    mem = []
    if d.get("minMemoryMb"):
        mem.append(f"最{int(d['minMemoryMb'])}MB")
    if d.get("maxMemoryMb"):
        mem.append(f"最{int(d['maxMemoryMb'])}MB")
    if mem:
        lines.append(f"内存：{' / '.join(mem)}")
    lines.append(f"EULA：{'已同意' if d.get('eulaAgreed') else '未同意（首次启动前需要同意）'}")
    if running:
        lines.append(f"已运行：{format_uptime(d.get('uptimeSeconds'))}")
        players = d.get("players") or []
        if players:
            lines.append(f"在线玩家({len(players)})：{'、'.join(players)}")
        else:
            lines.append("在线玩家：无")
    else:
        lines.append(f"目录：{d.get('base_dir') or d.get('base') or '-'}")
    return "\n".join(lines)


def format_logs(data: dict) -> str:
    logs = data.get("logs") or []
    name = data.get("name", "")
    if not logs:
        return f"📭 实例 [{name}] 暂无控制台日志。"
    lines = [f"📜 实例 [{name}] 最近 {len(logs)} 行日志：", "─────────────"]
    lines.extend(str(l) for l in logs)
    return "\n".join(lines)


def format_events(events: list) -> list:
    """将桥接事件格式化为多条聊天消息（每个事件一条）。"""
    icons = {
        "server_started": "🟢 开服",
        "server_stopped": "🔴 停服",
        "server_crashed": "💥 崩溃",
    }
    messages = []
    for e in events:
        icon = icons.get(e.get("type"), "📢 事件")
        messages.append(f"【MSLX 通知】{icon} {e.get('message', '')}（{e.get('time', '')}）")
    return messages
