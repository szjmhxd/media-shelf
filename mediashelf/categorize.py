"""整理结果的分类归档规则（CLI 与 GUI 共用）。

把整理到根目录下的「片名 (年份)」目录归入几个大类：
    电影 / 电视剧 / 动漫 / 综艺 / 电视节目 / 其他

规则：
- 分类优先按原路径所在的分类目录判断（例如原在「动漫」目录里的动画电影仍归动漫）；
  原属剧集类目录但属性是电影（kind == movie）的归「电影」，比如《爱情公寓》大电影。
- 同名跨类型（例如 爱情公寓 既有电视剧又有电影、碧蓝之海 既有动漫又有电影）：
  按最早年份那条的类型归类，建 `<类型>/<片名> Collection/`，
  主类型直接放在 Collection 下，其他类型放到 `Collection/<类型>/` 子目录。
  例：电视剧 2009 早于电影 2018 →
      电视剧/爱情公寓 Collection/爱情公寓 (2009)/...
      电视剧/爱情公寓 Collection/电影/爱情公寓 (2018)/...
"""

from __future__ import annotations

import dataclasses
import os
import re
from collections import Counter
from pathlib import Path

CATEGORY_DIRS = ("电影", "电视剧", "动漫", "综艺", "电视节目", "其他")
TV_LIKE_KINDS = ("tv", "special")

_YEAR_RE = re.compile(r"\s*\((\d{4})\)\s*$")
_COLL_SUFFIX_RE = re.compile(r"\s*Collection$")


def item_base(name: str) -> str:
    """片名目录名去掉年份和 Collection 后缀：`爱情公寓 (2009)` → `爱情公寓`。"""
    base = _COLL_SUFFIX_RE.sub("", name).strip()
    base = _YEAR_RE.sub("", base).strip()
    return base or name


def item_year(name: str, years: list[str] | None = None) -> int:
    """优先取目录名里的年份，其次 meta 年份里最小的；都没有返回 9999。"""
    m = _YEAR_RE.search(name)
    if m:
        return int(m.group(1))
    nums: list[int] = []
    for y in years or []:
        try:
            nums.append(int(str(y)[:4]))
        except (TypeError, ValueError):
            pass
    return min(nums) if nums else 9999


def record_type(record: dict, root: Path | str | None = None) -> str:
    """单条记录应该归到哪个大类。"""
    cat = ""
    raw = record.get("path") or ""
    if root and raw:
        try:
            parts = os.path.relpath(str(raw), str(root)).split(os.sep)
            if len(parts) > 1 and parts[0] in CATEGORY_DIRS:
                cat = parts[0]
        except ValueError:
            pass
    if cat == "动漫":
        return "动漫"
    if cat == "电影":
        return "电影"
    if (record.get("kind") or "") == "movie":
        return "电影"
    if cat:
        return cat
    if (record.get("kind") or "") in TV_LIKE_KINDS:
        return "电视剧"
    return "电影"


def plan_folders(entries: list[tuple[str, str, str]]) -> dict[str, tuple[str, str]]:
    """entries: [(目录名, 分类, 年份字符串)] → {目录名: (目标相对路径, 说明)}。

    同名跨类型自动归入最早年份类型的 Collection；同目录名的多条记录会合并统计。
    """
    agg: dict[str, dict] = {}
    for name, typ, year in entries:
        item = agg.setdefault(name, {"types": Counter(), "years": []})
        item["types"][typ or "其他"] += 1
        if year:
            item["years"].append(str(year))

    items = [
        {
            "name": name,
            "type": d["types"].most_common(1)[0][0],
            "base": item_base(name),
            "year": item_year(name, d["years"]),
        }
        for name, d in agg.items()
    ]

    by_base: dict[str, list[dict]] = {}
    for it in items:
        by_base.setdefault(it["base"], []).append(it)

    out: dict[str, tuple[str, str]] = {}
    for base, group in by_base.items():
        group.sort(key=lambda it: (it["year"], it["name"]))
        if len(group) > 1:
            earliest = group[0]
            top_type = earliest["type"]
            coll = f"{base} Collection"
            for it in group:
                if it["type"] == top_type:
                    dst = f"{top_type}/{coll}/{it['name']}"
                    note = f"同名合集：{base}（最早 {earliest['year']} 为 {top_type}）"
                else:
                    dst = f"{top_type}/{coll}/{it['type']}/{it['name']}"
                    note = f"同名合集：{base}（按最早类型 {top_type} 归类，{it['type']} 子目录）"
                out[it["name"]] = (dst, note)
        else:
            it = group[0]
            out[it["name"]] = (f"{it['type']}/{it['name']}", f"按分类归档到 {it['type']}")
    return out


def _folder_name_from_target(target: str, root: Path | str) -> str:
    try:
        rel = os.path.relpath(str(target), str(root))
    except ValueError:
        return ""
    parts = rel.split(os.sep)
    if len(parts) < 2 or parts[0] in ("..", "."):
        return ""
    return parts[0]


def plan_records(
    records: list[dict],
    root: Path | str,
    only_status: str = "",
) -> dict[str, tuple[str, str]]:
    """根据已经算好 target 的记录生成分类映射 {根目录条目名: (目标相对路径, 说明)}。

    - CLI 的 state：只传 status == "已匹配" 且 target 非空的记录即可（only_status="已匹配"）。
    - GUI 的 _build_plan：organizer.build_plan 之后每条记录都有 target，同样适用。
    """
    root_s = str(root)
    entries: list[tuple[str, str, str]] = []
    for r in records:
        if only_status and r.get("status") != only_status:
            continue
        target = r.get("target")
        if not target:
            continue
        name = _folder_name_from_target(target, root_s)
        if not name or name in CATEGORY_DIRS:
            continue
        year = str((r.get("meta") or {}).get("year") or "")
        entries.append((name, record_type(r, root_s), year))
    return plan_folders(entries)


def apply_to_plan(ops: list, records: list[dict], root: Path | str) -> list:
    """把 build_plan() 生成的 ops 目标路径加上分类/合集前缀，并同步 record['target']。

    只改目标路径，不改操作类型；目标最顶层目录不在映射里的操作保持原样。
    """
    mapping = plan_records(records, root)
    if not mapping:
        return ops
    root_path = Path(root)

    def remap(path: str) -> str:
        if not path:
            return path
        try:
            rel = Path(path).relative_to(root_path)
        except ValueError:
            return path
        parts = rel.parts
        if len(parts) < 2 or parts[0] not in mapping:
            return path
        dst_rel = mapping[parts[0]][0]
        return str(root_path / dst_rel / Path(*parts[1:]))

    new_ops = []
    for op in ops:
        if op.dst:
            dst = remap(op.dst)
            if dst != op.dst:
                op = dataclasses.replace(op, dst=dst)
        new_ops.append(op)
    for r in records:
        t = r.get("target")
        if t:
            r["target"] = remap(t)
    return new_ops