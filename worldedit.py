"""创世神（WorldEdit / FAWE）建筑联动工具。

负责：
- 坐标 / 方块图案 / 原理图名称校验
- 区域操作、几何形状、简易小屋的命令序列生成
- 创世神联动结果格式化（供指令与 LLM 工具使用）

说明：WorldEdit 命令默认以控制台身份执行，控制台会话没有玩家位置，
因此所有操作都显式使用 //pos1 //pos2 选区与 //placement pos1 放置点；
世界上下文由 MSLX 桥接端自动执行 //world <世界名>。
"""

from __future__ import annotations

import re
from typing import Any

COORD_LIMIT = 30_000_000

_PATTERN_RE = re.compile(r"^[A-Za-z0-9_:\-\.\[\]=,%+*/#!$@&^~]+$")
_INT_RE = re.compile(r"^-?\d+$")
_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")
_SCHEM_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class WorldEditError(ValueError):
    """创世神参数/命令校验错误。"""


# ==================== 校验/解析 ====================


def parse_coords(text: Any, label: str = "坐标") -> tuple[int, int, int]:
    raw = str(text or "").strip()
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 3 or any(not _INT_RE.match(p) for p in parts):
        raise WorldEditError(
            f"{label}格式应为 x,y,z 的整数坐标，例如 100,64,100（收到：{text!r}）"
        )
    vals = tuple(int(p) for p in parts)
    for v in vals:
        if abs(v) > COORD_LIMIT:
            raise WorldEditError(f"{label}数值超出范围（±{COORD_LIMIT}）")
    return vals  # type: ignore[return-value]


def validate_pattern(text: Any, label: str = "方块图案") -> str:
    s = str(text or "").strip()
    if not s:
        raise WorldEditError(
            f"缺少{label}，例如 stone、oak_planks、50%stone,50%cobblestone、oak_stairs[facing=north]"
        )
    if len(s) > 150:
        raise WorldEditError(f"{label}过长（最多 150 字符）")
    if not _PATTERN_RE.match(s):
        raise WorldEditError(f"{label}格式不合法：{s!r}（不能包含空格、引号或控制字符）")
    return s


def validate_schematic(name: Any) -> str:
    s = str(name or "").strip()
    if s.lower().endswith(".schem"):
        s = s[:-6]
    if not _SCHEM_RE.match(s):
        raise WorldEditError(
            "原理图名称只能包含字母、数字、下划线和连字符（1-64 字符），例如 my_house"
        )
    return s


def _parse_positive(text: Any, label: str) -> tuple[str, float]:
    s = str(text or "").strip()
    if not _NUM_RE.match(s):
        raise WorldEditError(f"{label}必须是正数，例如 10 或 10.5（收到：{text!r}）")
    val = float(s)
    if val <= 0:
        raise WorldEditError(f"{label}必须大于 0")
    return s, val


def _parse_int(text: Any, label: str, default: int = 1, min_v: int = 1, max_v: int = 50) -> int:
    if text is None or str(text).strip() == "":
        return default
    try:
        val = int(float(str(text).strip()))
    except (TypeError, ValueError) as e:
        raise WorldEditError(f"{label}必须是整数（收到：{text!r}）") from e
    if val < min_v or val > max_v:
        raise WorldEditError(f"{label}必须在 {min_v}~{max_v} 之间")
    return val


def _pos_str(p: tuple[int, int, int]) -> str:
    return f"{p[0]} {p[1]} {p[2]}"


def _cuboid_volume(p1: tuple[int, int, int], p2: tuple[int, int, int]) -> int:
    return (
        (abs(p2[0] - p1[0]) + 1)
        * (abs(p2[1] - p1[1]) + 1)
        * (abs(p2[2] - p1[2]) + 1)
    )


def _check_volume(p1, p2, max_blocks: int) -> int:
    volume = _cuboid_volume(p1, p2)
    if volume > max_blocks:
        raise WorldEditError(
            f"选区体积 {volume} 方块超过上限 {max_blocks}，请缩小范围或让管理员调大「worldedit_max_blocks」"
        )
    return volume


def _select(p1: tuple[int, int, int], p2: tuple[int, int, int]) -> list[str]:
    return [f"//pos1 {_pos_str(p1)}", f"//pos2 {_pos_str(p2)}"]


def _place_at(p: tuple[int, int, int]) -> list[str]:
    # 控制台会话无玩家位置：把选区主点与放置点都设为该坐标
    return [f"//pos1 {_pos_str(p)}", "//placement pos1"]


# ==================== 命令序列生成 ====================


def build_region_commands(
    action: str,
    *,
    pos1: Any = "",
    pos2: Any = "",
    blocks: Any = "",
    replace_from: Any = "",
    target: Any = "",
    schematic: Any = "",
    times: Any = 1,
    ignore_air: bool = False,
    command: Any = "",
    max_blocks: int = 100000,
) -> tuple[list[str], int]:
    """返回 (WorldEdit 命令列表, 建议等待毫秒数)。"""
    act = str(action or "").strip().lower()

    if act in ("set", "walls", "faces", "overlay", "replace", "hollow", "copy", "cut", "save"):
        p1 = parse_coords(pos1, "pos1")
        p2 = parse_coords(pos2, "pos2")
        _check_volume(p1, p2, max_blocks)

        if act == "set":
            return _select(p1, p2) + [f"//set {validate_pattern(blocks)}"], 400
        if act == "walls":
            return _select(p1, p2) + [f"//walls {validate_pattern(blocks)}"], 400
        if act == "faces":
            return _select(p1, p2) + [f"//faces {validate_pattern(blocks)}"], 400
        if act == "overlay":
            return _select(p1, p2) + [f"//overlay {validate_pattern(blocks)}"], 400
        if act == "replace":
            old = validate_pattern(replace_from, "被替换的原方块")
            new = validate_pattern(blocks, "新方块")
            return _select(p1, p2) + [f"//replace {old} {new}"], 400
        if act == "hollow":
            return _select(p1, p2) + ["//hollow"], 400
        if act == "copy":
            return _select(p1, p2) + ["//copy"], 400
        if act == "cut":
            return _select(p1, p2) + ["//cut"], 400
        if act == "save":
            name = validate_schematic(schematic)
            return _select(p1, p2) + ["//copy", f"//schem save {name}"], 900

    if act == "paste":
        tgt = parse_coords(target or pos1, "目标坐标")
        paste_cmd = "//paste -a" if ignore_air else "//paste"
        return _place_at(tgt) + [paste_cmd], 500

    if act == "load":
        name = validate_schematic(schematic)
        return [f"//schem load {name}"], 900

    if act in ("undo", "redo"):
        n = _parse_int(times, "次数", default=1, max_v=50)
        return [f"//{act} {n}"], 400

    if act == "run":
        raw = str(command or "").strip()
        if (
            not raw.startswith("//")
            or len(raw) < 3
            or len(raw) > 500
            or any(ord(c) < 32 for c in raw)
        ):
            raise WorldEditError("run 命令必须以 // 开头、长度不超过 500 且不能包含换行/控制字符")
        return [raw], 400

    raise WorldEditError(
        f"不支持的操作 {action!r}；支持：set/replace/walls/faces/hollow/overlay/copy/cut/paste/save/load/undo/redo/run"
    )


def build_shape_commands(
    shape: str,
    *,
    blocks: Any,
    center: Any,
    radius: Any = "",
    height: Any = 1,
    max_radius: int = 64,
) -> tuple[list[str], int]:
    shp = str(shape or "").strip().lower()
    pat = validate_pattern(blocks)
    c = parse_coords(center, "中心坐标")

    if shp in ("sphere", "hsphere"):
        rtxt, rval = _parse_positive(radius, "半径")
        if rval > max_radius:
            raise WorldEditError(f"半径 {rval:g} 超过上限 {max_radius}")
        return _place_at(c) + [f"//{shp} {pat} {rtxt}"], 600

    if shp in ("cyl", "hcyl", "cone"):
        rad_raw = str(radius or "").strip()
        parts = [p.strip() for p in rad_raw.split(",")]
        if len(parts) not in (1, 2):
            raise WorldEditError("圆柱/圆锥半径格式应为 半径 或 半径1,半径2，例如 10 或 10,8")
        norm_parts = []
        for part in parts:
            rtxt, rval = _parse_positive(part, "半径")
            if rval > max_radius:
                raise WorldEditError(f"半径 {rval:g} 超过上限 {max_radius}")
            norm_parts.append(rtxt)
        h = _parse_int(height, "高度", default=1, min_v=1, max_v=256)
        return _place_at(c) + [f"//{shp} {pat} {','.join(norm_parts)} {h}"], 600

    if shp in ("pyramid", "hpyramid"):
        rtxt, rval = _parse_positive(radius, "底边尺寸")
        if rval > max_radius:
            raise WorldEditError(f"底边尺寸 {rval:g} 超过上限 {max_radius}")
        if rval != int(rval):
            raise WorldEditError("金字塔底边尺寸必须是整数")
        return _place_at(c) + [f"//{shp} {pat} {int(rval)}"], 600

    raise WorldEditError(
        f"不支持的形状 {shape!r}；支持：sphere/hsphere/cyl/hcyl/pyramid/hpyramid/cone"
    )


def build_house_commands(
    *,
    corner1: Any,
    corner2: Any,
    wall_blocks: Any,
    roof_blocks: Any = "",
    floor_blocks: Any = "",
    door_side: Any = "auto",
    max_blocks: int = 100000,
) -> tuple[list[str], int]:
    c1 = parse_coords(corner1, "corner1")
    c2 = parse_coords(corner2, "corner2")
    x1, x2 = sorted((c1[0], c2[0]))
    y1, y2 = sorted((c1[1], c2[1]))
    z1, z2 = sorted((c1[2], c2[2]))

    if x2 - x1 + 1 < 3 or z2 - z1 + 1 < 3:
        raise WorldEditError("房屋底面至少需要 3x3 格（x、z 方向跨度至少 3）")
    if y2 - y1 + 1 < 3:
        raise WorldEditError("房屋高度至少需要 3 层（corner2 的 y 至少比 corner1 高 2 格）")

    volume = (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1)
    if volume > max_blocks:
        raise WorldEditError(
            f"房屋体积 {volume} 方块超过上限 {max_blocks}，请缩小范围或让管理员调大「worldedit_max_blocks」"
        )

    wall = validate_pattern(wall_blocks, "墙体方块")
    roof = validate_pattern(roof_blocks, "屋顶方块") if str(roof_blocks or "").strip() else wall
    floor = validate_pattern(floor_blocks, "地板方块") if str(floor_blocks or "").strip() else wall

    side = str(door_side or "auto").strip().lower()
    if side in ("", "auto"):
        side = "south"
    if side not in ("north", "south", "east", "west"):
        raise WorldEditError("door_side 只能是 north/south/east/west/auto")

    xm = (x1 + x2) // 2
    zm = (z1 + z2) // 2
    if side == "north":
        dx, dz = xm, z1
    elif side == "south":
        dx, dz = xm, z2
    elif side == "west":
        dx, dz = x1, zm
    else:
        dx, dz = x2, zm

    commands: list[str] = []
    # 四周墙壁（y1..y2）
    commands += _select((x1, y1, z1), (x2, y2, z2))
    commands.append(f"//walls {wall}")
    # 地板（y1 整层）
    commands += _select((x1, y1, z1), (x2, y1, z2))
    commands.append(f"//set {floor}")
    # 平屋顶（y2+1 整层）
    commands += _select((x1, y2 + 1, z1), (x2, y2 + 1, z2))
    commands.append(f"//set {roof}")
    # 门洞（墙中间 1x2 挖空）
    commands += _select((dx, y1 + 1, dz), (dx, y1 + 1, dz))
    commands.append("//set air")
    commands += _select((dx, y1 + 2, dz), (dx, y1 + 2, dz))
    commands.append("//set air")
    return commands, 700


# ==================== 格式化 ====================


def format_worldedit_info(server: dict, data: dict) -> str:
    name = server.get("name") or data.get("name") or "-"
    lines = [
        f"⛏ 创世神（WorldEdit）状态 - 实例 [{name}]",
        f"运行状态：{'🟢 运行中' if data.get('running') else '⚪ 未运行'}",
        f"默认世界：{data.get('world') or '-'}",
        (
            "插件检测：✅ 检测到 WorldEdit/FAWE 插件文件"
            if data.get("worldEditInstalled")
            else "插件检测：⚠️ 未在 plugins/mods 目录检测到 WorldEdit/FAWE 插件文件"
        ),
        "说明：创世神建筑操作仅管理员可用，所有操作以控制台身份执行并显式设置选区坐标。",
    ]
    return "\n".join(lines)


def format_worldedit_result(server: dict, data: dict) -> str:
    name = server.get("name") or "-"
    world = data.get("world") or "-"
    executed = data.get("executed") or []
    logs = data.get("logs") or []

    lines = [f"⛏ 创世神操作已提交（实例 [{name}]，世界 {world}）"]
    if not data.get("worldEditInstalled", True):
        lines.append(
            "⚠️ 未在实例 plugins/mods 目录检测到 WorldEdit/FAWE 插件文件；"
            "如果服务器确实已安装创世神插件可忽略，若日志提示未知命令请检查安装情况。"
        )
    if executed:
        lines.append(f"已执行 {len(executed)} 条命令：")
        for cmd in executed[:15]:
            lines.append(f"  {cmd}")
        if len(executed) > 15:
            lines.append(f"  … 共 {len(executed)} 条")
    if logs:
        lines.append("控制台输出：")
        for line in logs[-25:]:
            lines.append(f"  {line}")
    else:
        lines.append("控制台输出：无（可能已成功执行但服务器未输出信息，或输出有延迟；可在游戏内确认）")
    lines.append("如需撤回，可执行撤销（undo）。")
    return "\n".join(lines)


WORLDEDIT_HELP = """⛏ 创世神（WorldEdit）建筑操作（仅管理员可用）

用法：/mslx we <操作> <服务器> ...

基础选区操作：
  set <服务器> <x1,y1,z1> <x2,y2,z2> <方块>          选区填充
  walls <服务器> <x1,y1,z1> <x2,y2,z2> <方块>        选区四周生成墙
  faces <服务器> <x1,y1,z1> <x2,y2,z2> <方块>        选区六面生成外壳
  hollow <服务器> <x1,y1,z1> <x2,y2,z2>              选区内部挖空
  overlay <服务器> <x1,y1,z1> <x2,y2,z2> <方块>      选区顶层覆盖
  replace <服务器> <x1,y1,z1> <x2,y2,z2> <原方块> <新方块>  替换方块

建筑与形状：
  house <服务器> <角1> <角2> <墙方块> [屋顶方块] [地板方块] [门方向]
  sphere/hsphere <服务器> <中心> <半径> <方块>
  cyl/hcyl <服务器> <中心> <半径> <高度> <方块>
  pyramid/hpyramid <服务器> <中心> <底边尺寸> <方块>
  cone <服务器> <中心> <半径> <高度> <方块>

复制/原理图：
  copy <服务器> <角1> <角2>                          复制选区到剪贴板
  cut <服务器> <角1> <角2>                           剪切选区到剪贴板
  paste <服务器> <目标坐标> [-a]                     粘贴剪贴板（-a 跳过空气）
  save <服务器> <角1> <角2> <原理图名>               保存选区为原理图
  load <服务器> <原理图名>                           加载原理图到剪贴板

历史与高级：
  undo/redo <服务器> [次数]
  run <服务器> <//命令...>                           直接执行一条 WorldEdit 命令
  status <服务器>                                    查看世界与创世神插件状态

示例：
  /mslx we house 生存服 100,64,100 110,70,110 oak_planks oak_stairs stone_bricks
  /mslx we sphere 生存服 100,70,100 8 glass
  /mslx we load 生存服 my_house 然后 /mslx we paste 生存服 120,64,120 -a
"""
