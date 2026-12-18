"""扫描 → 生成整理计划。计划是纯数据，执行与预览共用同一份。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import naming
from . import nfo as nfo_mod

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".iso", ".mov", ".wmv", ".rmvb", ".flv"}
SUB_EXTS = {".ass", ".srt", ".ssa", ".sub", ".sup", ".vtt"}


@dataclass
class Op:
    kind: str  # move / write_nfo / download / mkdir
    src: str = ""
    dst: str = ""
    note: str = ""
    payload: dict = field(default_factory=dict)
    # 属于哪一个源视频。预览界面按它把同一部片的改名/nfo/图片合并成一行。
    owner: str = ""

    def as_row(self) -> dict[str, str]:
        return {
            "操作": OP_LABEL.get(self.kind, self.kind),
            "源": self.src,
            "目标": self.dst,
            "备注": self.note,
        }


OP_LABEL = {
    "move": "移动/改名",
    "write_nfo": "写入 nfo",
    "download": "下载图片",
    "mkdir": "新建目录",
}


def scan(root: Path, recursive: bool = True, max_depth: int = 6, progress=None) -> list[Path]:
    """找出所有视频文件，跳过回收站、隐藏目录和 @eaDir 这类系统目录。

    progress(dirs_seen, files_found, current_dir) 可选：每扫 25 个目录回调一次，
    供 CLI 心跳日志显示进度（网络盘/慢盘上纯等待很难看出程序是否在跑）。
    """
    skip = {"@eadir", "$recycle.bin", "system volume information", ".git", "node_modules"}
    results: list[Path] = []

    if recursive:
        stack = [(root, 0)]
        dirs_seen = 0
        while stack:
            current, depth = stack.pop()
            if depth > max_depth:
                continue
            dirs_seen += 1
            if progress is not None and (dirs_seen == 1 or dirs_seen % 25 == 0):
                progress(dirs_seen, len(results), str(current))
            try:
                entries = list(current.iterdir())
            except OSError:
                continue
            for entry in entries:
                name_lower = entry.name.lower()
                if name_lower in skip or entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    stack.append((entry, depth + 1))
                elif entry.suffix.lower() in VIDEO_EXTS:
                    results.append(entry)
        if progress is not None:
            progress(dirs_seen, len(results), str(root))
    else:
        try:
            for entry in root.iterdir():
                if entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                    results.append(entry)
        except OSError:
            pass

    return sorted(results)


def sidecars(video: Path) -> list[Path]:
    """同目录下与视频同名的字幕/图片文件。"""
    stem = video.stem
    out: list[Path] = []
    try:
        for entry in video.parent.iterdir():
            if not entry.is_file() or entry == video:
                continue
            if entry.stem == stem and entry.suffix.lower() in SUB_EXTS:
                out.append(entry)
            elif entry.name.startswith(stem + ".") and entry.suffix.lower() in SUB_EXTS:
                out.append(entry)
    except OSError:
        pass
    return sorted(out)


def _collection_dir(name: str, collection_id, suffix: str, cache: dict[str, str]) -> str:
    """一个系列只能有一个目录。

    先按 TMDB 的 collection id 匹配，id 缺失时退回归一化片名；
    两者都命中不了才新建。否则同一系列会因为 TMDB 返回
    「海扁王（系列）」和「海扁王 Collection」两种写法拆成两个文件夹。
    """
    keys = [f"id:{collection_id}"] if collection_id else []
    keys.append(f"name:{name.lower()}")
    for key in keys:
        if key in cache:
            return cache[key]
    folder = f"{name} {suffix}".strip()
    for key in keys:
        cache[key] = folder
    return folder


def build_plan(
    records: list[dict],
    root: Path,
    template: str,
    folder_template: str,
    organize: bool = True,
    group_collections: bool = True,
    collection_suffix: str = "Collection",
    write_nfo: bool = True,
    download_images: bool = True,
    ep_template: str = "",
    special_template: str = "",
) -> list[Op]:
    """按记录生成计划。

    改名不依赖联网元数据：片名和年份可以从文件名就地解析，所以即使一部都没识别，
    也能把库整理成「片名 (年份)/片名 (年份).mkv」。nfo 与海报必须有元数据才会生成。
    """
    ops: list[Op] = []
    taken: dict[str, str] = {}
    # 综艺的加更/花絮/先导篇没有 TMDB 集条目，统一归 Season 00（Specials），
    # 按播出日期排序编 S00E01..n，保证每次运行编号稳定
    specials = [r for r in records if r.get("checked", True) and r.get("kind") == "special"]
    specials.sort(key=lambda r: (naming.parse_air_date(r.get("name") or r["path"]), r["path"]))
    for idx, rec in enumerate(specials, 1):
        rec["season"] = 0
        rec["episode"] = idx
        meta = rec.get("meta") or {}
        raw_title = (
            rec.get("ep_title")
            or naming.parse_variety(rec.get("name") or rec["path"]).get("title")
            or ""
        )
        # 重复执行时 ep_title 里可能已经带着「剧名.S00E01.」前缀，剥掉防叠加
        rec["ep_title"] = naming.clean_special_title(
            raw_title, str(meta.get("cn") or meta.get("en") or "")
        )
    # collection_id / 归一化名 → 目录名。同一系列只允许一个目录。
    collection_dirs: dict[str, str] = {}
    # 剧集的 tvshow.nfo 和海报按剧去重，同一部剧只写一次
    tvshow_written: set[str] = set()

    for record in records:
        if not record.get("checked", True):
            continue
        meta = record.get("meta") or {}
        has_meta = bool(meta.get("cn") or meta.get("en"))

        video = Path(record["path"])
        is_tv = record.get("kind") in ("tv", "special")
        is_special = record.get("kind") == "special"
        # special 的 season 是 0（Season 00/Specials），不能被 or 1 吃掉；
        # 视频目录和 nfo 路径共用这一个值（v0.3.3 前 nfo 单独 or 1，写成 S01E0X.nfo）
        season_no = 0 if is_special else int(record.get("season") or 1)

        # 剧集用 SxxExx 模板，综艺特别篇用带标题的 S00E 模板，电影用普通模板
        if is_special:
            active_template = special_template or "{cn}.S{season}E{episode}.{ep_title}"
        else:
            active_template = ep_template if (is_tv and ep_template) else template
        filename = naming.render_filename(record, active_template)
        if not filename:
            continue

        if organize:
            folder_name = naming.render_folder(record, folder_template)
            if is_tv:
                # 剧集标准结构：剧名 (年)/Season 01/剧名 - S01E01.mkv
                target_dir = root / folder_name / f"Season {season_no:02d}"
            else:
                target_dir = root / folder_name
                collection = naming.normalize_collection(meta.get("collection") or "")
                if group_collections and collection:
                    target_dir = (
                        root
                        / _collection_dir(
                            collection,
                            meta.get("collection_id"),
                            collection_suffix,
                            collection_dirs,
                        )
                        / folder_name
                    )
        else:
            target_dir = video.parent

        target = target_dir / filename
        record["target"] = str(target)

        key = str(target).lower()
        if key in taken:
            ops.append(
                Op("move", str(video), "", f"跳过：与 {taken[key]} 目标同名", owner=str(video))
            )
            record["status"] = "目标重名"
            continue
        taken[key] = str(video)

        note = "改名/归档" if has_meta else "改名/归档（未识别，片名取自文件名）"
        if str(video) != str(target):
            ops.append(Op("move", str(video), str(target), note, owner=str(video)))
            for extra in sidecars(video):
                suffix = extra.name[len(video.stem) :]
                ops.append(
                    Op(
                        "move",
                        str(extra),
                        str(target_dir / f"{Path(filename).stem}{suffix}"),
                        "字幕跟随",
                        owner=str(video),
                    )
                )

        if write_nfo and has_meta:
            if is_tv:
                episode_no = int(record.get("episode") or 0)
                ops.append(
                    Op(
                        "write_nfo",
                        "",
                        str(target_dir / f"S{season_no:02d}E{episode_no:02d}.nfo"),
                        f"{meta.get('cn')} S{season_no:02d}E{episode_no:02d}",
                        {
                            "meta": meta,
                            "kind": "tv_special" if is_special else "tv_episode",
                            "season": season_no,
                            "episode": episode_no,
                            "ep_title": record.get("ep_title") or meta.get("ep_title") or "",
                        },
                        owner=str(video),
                    )
                )
                # 剧根的 tvshow.nfo 和海报：整部剧只写一次
                show_key = str(meta.get("tmdbid") or meta.get("cn") or folder_name)
                if show_key not in tvshow_written:
                    tvshow_written.add(show_key)
                    show_dir = target_dir.parent
                    ops.append(
                        Op(
                            "write_nfo",
                            "",
                            str(show_dir / nfo_mod.TVSHOW_NAME),
                            f"{meta.get('cn')} ({meta.get('year', '')})",
                            {"meta": meta, "kind": "tv_show"},
                            owner=str(video),
                        )
                    )
                    if download_images:
                        if meta.get("poster"):
                            ops.append(
                                Op(
                                    "download",
                                    meta["poster"],
                                    str(show_dir / "poster.jpg"),
                                    "海报",
                                    owner=str(video),
                                )
                            )
                        if meta.get("backdrop"):
                            ops.append(
                                Op(
                                    "download",
                                    meta["backdrop"],
                                    str(show_dir / "fanart.jpg"),
                                    "背景图",
                                    owner=str(video),
                                )
                            )
            else:
                ops.append(
                    Op(
                        "write_nfo",
                        "",
                        str(target_dir / nfo_mod.NFO_NAME),
                        f"{meta.get('cn') or meta.get('en')} ({meta.get('year', '')})",
                        {"meta": meta},
                        owner=str(video),
                    )
                )
                if download_images:
                    if meta.get("poster"):
                        ops.append(
                            Op(
                                "download",
                                meta["poster"],
                                str(target_dir / "poster.jpg"),
                                "海报",
                                owner=str(video),
                            )
                        )
                    if meta.get("backdrop"):
                        ops.append(
                            Op(
                                "download",
                                meta["backdrop"],
                                str(target_dir / "fanart.jpg"),
                                "背景图",
                                owner=str(video),
                            )
                        )

    return ops


def plan_summary(ops: list[Op]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for op in ops:
        summary[op.kind] = summary.get(op.kind, 0) + 1
    return summary
