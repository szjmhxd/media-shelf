"""MediaShelf 命令行版本（不依赖 PySide6）。

用法：
    python -m mediashelf.cli scan   <目录> [--no-probe]
    python -m mediashelf.cli identify
    python -m mediashelf.cli plan   [--preset 简洁]
    python -m mediashelf.cli apply  --yes
    python -m mediashelf.cli undo
    python -m mediashelf.cli config --show

扫描结果（含识别元数据）保存在 --state 指定的 JSON 文件里（默认 mediashelf_state.json），
后续 identify / plan / apply 都基于这份状态，可反复中断、续跑、预览。
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass

from . import apply as apply_mod
from . import categorize as categorize_mod
from . import cleanup as cleanup_mod
from . import config as cfg
from . import identify as identify_mod
from . import naming, organizer
from .probe import AudioTrack, ProbeResult, probe

STATE_VERSION = 1
DEFAULT_STATE = "mediashelf_state.json"
DEFAULT_LOG_INTERVAL = 5.0


def _log_interval(args) -> float:
    """心跳日志间隔（秒）：--log-interval > 环境变量 MEDIASHELF_LOG_INTERVAL > 默认 5；0 关闭。"""
    value = getattr(args, "log_interval", None)
    if value is None:
        value = os.environ.get("MEDIASHELF_LOG_INTERVAL", "")
    try:
        return max(0.0, float(value)) if value != "" and value is not None else DEFAULT_LOG_INTERVAL
    except ValueError:
        return DEFAULT_LOG_INTERVAL


class Heartbeat:
    """每隔 interval 秒把 describe() 打到 stderr，告诉用户长任务还在跑。interval<=0 不启动。"""

    def __init__(self, interval: float, describe) -> None:
        self.interval = float(interval or 0)
        self.describe = describe
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        if self.interval > 0:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
        return False

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                line = self.describe()
            except Exception:  # noqa: BLE001 - 心跳线程不能把主流程搞挂
                line = None
            if line:
                print(line, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ 状态文件
def _probe_to_dict(result: ProbeResult | None) -> dict | None:
    if result is None:
        return None
    data = dataclasses.asdict(result)
    data["_res"] = result.res
    data["_codec"] = result.codec
    data["_audio"] = result.best_audio
    return data


def _probe_from_dict(data: dict | None) -> ProbeResult | None:
    if not data:
        return None
    raw = dict(data)
    tracks = [AudioTrack(**t) for t in raw.pop("audio", []) or []]
    raw.pop("subs", None)
    for key in ("_res", "_codec", "_audio"):
        raw.pop(key, None)
    fields = {f.name for f in dataclasses.fields(ProbeResult)}
    clean = {k: v for k, v in raw.items() if k in fields}
    return ProbeResult(audio=tracks, **clean)


def save_state(path: Path, root: str, records: list[dict]) -> None:
    payload = {
        "version": STATE_VERSION,
        "root": root,
        "updated": datetime.now().isoformat(timespec="seconds"),
        "records": [_record_to_json(r) for r in records],
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _record_to_json(record: dict) -> dict:
    out = dict(record)
    out["probe"] = _probe_to_dict(record.get("probe"))
    return out


def load_state(path: Path) -> tuple[str, list[dict]]:
    if not path.exists():
        raise SystemExit(f"找不到状态文件 {path}，先运行 scan。")
    data = json.loads(path.read_text(encoding="utf-8"))
    records = []
    for raw in data.get("records") or []:
        item = dict(raw)
        item["probe"] = _probe_from_dict(raw.get("probe"))
        records.append(item)
    return data.get("root", ""), records


# ------------------------------------------------------------------ 公共
def _make_config() -> cfg.Config:
    return cfg.Config()


def _system_proxy() -> str:
    """读 Windows 系统代理（Internet 选项），环境变量里有其他代理时 requests 不会用它。"""
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return ""
    if not enabled or not server:
        return ""
    server = str(server).strip()
    if "=" in server:  # "http=127.0.0.1:7897;https=127.0.0.1:7897"
        parts = dict(p.split("=", 1) for p in server.split(";") if "=" in p)
        server = parts.get("https") or parts.get("http") or ""
    if not server:
        return ""
    return server if server.startswith("http") else f"http://{server}"


def _apply_proxy(client, proxy: str) -> None:
    if proxy:
        client.session.proxies = {"http": proxy, "https": proxy}
        client.session.trust_env = False


def _make_client(args, config: cfg.Config, need: bool = True):
    key = (
        getattr(args, "tmdb_key", "")
        or os.environ.get("MEDIASHELF_TMDB_KEY", "")
        or config.get("tmdb_key", "")
    )
    language = getattr(args, "language", "") or config.get("language", "zh-CN") or "zh-CN"
    proxy = getattr(args, "proxy", "") or os.environ.get("MEDIASHELF_PROXY", "") or _system_proxy()
    if key and not getattr(args, "wiki", False):
        from .tmdb import TMDBClient

        client = TMDBClient(key, language)
        _apply_proxy(client, proxy)
        return client
    if not need:
        return None
    from .wiki import WikiProvider

    client = WikiProvider(language)
    _apply_proxy(client, proxy)  # type: ignore[attr-defined]
    print("未配置 TMDB Key，改用 Wikidata（命中率低，建议申请 TMDB Key）", file=sys.stderr)
    return client


def _status_counts(records: list[dict]) -> Counter:
    return Counter(str(r.get("status") or "待识别") for r in records)


def _print_status_counts(records: list[dict]) -> None:
    counts = _status_counts(records)
    total = len(records)
    parts = "，".join(f"{k} {v}" for k, v in counts.most_common())
    print(f"共 {total} 条：{parts}")


# ------------------------------------------------------------------ scan
def cmd_scan(args) -> int:
    root = Path(args.root)
    if not root.exists():
        print(f"目录不存在：{root}", file=sys.stderr)
        return 2
    state = Path(args.state)
    interval = _log_interval(args)
    t0 = time.time()
    print(f"开始扫描 {root} …", file=sys.stderr, flush=True)

    # 第一段：枚举目录（网络盘/慢盘可能要几十秒，靠心跳日志证明还活着）
    scan_stats = {"dirs": 0, "files": 0, "cur": ""}

    def scan_progress(dirs_seen: int, files_found: int, current: str) -> None:
        scan_stats["dirs"] = dirs_seen
        scan_stats["files"] = files_found
        scan_stats["cur"] = Path(current).name or current

    with Heartbeat(
        interval,
        lambda: (
            f"  枚举目录中：已扫 {scan_stats['dirs']} 个目录，找到 {scan_stats['files']} 个视频，"
            f"当前：{scan_stats['cur']}（已用 {time.time() - t0:.0f}s）"
        ),
    ):
        files = organizer.scan(
            root, recursive=not args.no_recursive, max_depth=args.max_depth, progress=scan_progress
        )
    print(f"找到 {len(files)} 个视频文件，用时 {time.time() - t0:.1f}s", file=sys.stderr, flush=True)
    kinds = identify_mod.classify_media(files)

    records: list[dict] = []
    t_meta = time.time()
    for index, video in enumerate(files, 1):
        if index == 1 or index % 200 == 0 or (interval <= 0 and time.time() - t_meta > 5):
            print(f"  读取文件信息 {index}/{len(files)}", file=sys.stderr, flush=True)
        try:
            size = video.stat().st_size
        except OSError:
            size = 0
        info = kinds.get(str(video)) or {}
        records.append(
            {
                "path": str(video),
                "name": video.name,
                "size": size,
                "probe": None,
                "meta": {},
                "source": "",
                "group": naming.detect_group(video.name)
                or naming.detect_group(video.parent.name),
                "edition": naming.detect_edition(video.name),
                "kind": info.get("kind", "movie"),
                "season": info.get("season", 0),
                "episode": info.get("episode", 0),
                "checked": True,
                "status": "待识别",
                "target": "",
            }
        )

    if not args.no_probe:
        config = _make_config()
        ffprobe = args.ffprobe or cfg.find_ffprobe(config.get("ffprobe", ""))
        if not ffprobe:
            print("没有找到 ffprobe，可用 --ffprobe 指定，或用 --no-probe 跳过探测", file=sys.stderr)
            return 2
        print(f"ffprobe：{ffprobe}，并发 {args.workers} 路，开始探测…", file=sys.stderr, flush=True)
        probe_stats = {"done": 0, "total": len(records), "name": ""}
        t_probe = time.time()
        done = 0
        last_save = time.time()
        with Heartbeat(
            interval,
            lambda: f"  探测中 {probe_stats['done']}/{probe_stats['total']}（已用 {time.time() - t_probe:.0f}s）{probe_stats['name']}",
        ):
            with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 16))) as pool:
                futures = {
                    pool.submit(probe, Path(rec["path"]), ffprobe): rec for rec in records
                }
                for future in as_completed(futures):
                    rec = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001
                        result = ProbeResult(path=rec["path"], error=str(exc))
                    rec["probe"] = result
                    rec["size"] = result.size or rec["size"]
                    rec["source"] = result.source_guess() if not result.error else ""
                    rec["status"] = "待识别" if not result.error else f"探测失败：{result.error}"
                    done += 1
                    probe_stats["done"] = done
                    probe_stats["name"] = rec["name"]
                    if done % 10 == 0 or time.time() - last_save > 20:
                        save_state(state, str(root), records)
                        last_save = time.time()
                        if interval <= 0:
                            print(f"  探测 {done}/{len(records)}", file=sys.stderr, flush=True)

    save_state(state, str(root), records)
    movie_n = sum(1 for r in records if r["kind"] == "movie")
    print(f"扫描完成，写入 {state}")
    print(f"电影 {movie_n} 个，剧集/特别篇 {len(records) - movie_n} 个")
    _print_status_counts(records)
    return 0


# ------------------------------------------------------------------ identify
def cmd_identify(args) -> int:
    state = Path(args.state)
    root, records = load_state(state)
    config = _make_config()
    client = _make_client(args, config)
    interval = _log_interval(args)
    if args.retry:
        retry_statuses = {"待识别", "无匹配", "需人工确认", "识别出错", "网络错误", "被限流，稍后再试", "Key 无效"}
    else:
        retry_statuses = {"待识别"}
    planned = sum(
        1 for r in records if r.get("checked", True) and (r.get("status") or "") in retry_statuses
    )
    if args.limit:
        planned = min(planned, args.limit)
    t1 = time.time()
    print(f"开始识别（{len(records)} 条中待识别 {planned} 条，限速 {args.delay}s/条）…", file=sys.stderr, flush=True)
    if planned == 0:
        print("没有需要识别的记录（状态不是待识别；加 --retry 可重试未匹配项）")
        _print_status_counts(records)
        return 0

    istats = {"done": 0, "status": "", "name": ""}

    def on_record(record: dict, status: str, done: int) -> None:
        istats["done"] = done
        istats["status"] = status
        istats["name"] = str(record.get("name") or "")
        if status not in ("已匹配", "已匹配（缓存）"):
            print(f"  [{done}] {status} {istats['name']}", file=sys.stderr, flush=True)
        elif done == planned:
            print(f"  [{done}] {status} {istats['name']}", file=sys.stderr, flush=True)
        if done % 20 == 0:
            save_state(state, root, records)

    try:
        with Heartbeat(
            interval,
            lambda: (
                f"  识别中 {istats['done']}/{planned}，最近："
                f"{istats['status'] or '请求中'} {istats['name']}（已用 {time.time() - t1:.0f}s）"
            ),
        ):
            stats = identify_mod.run_identify(
                client,
                records,
                delay=args.delay,
                limit=args.limit,
                retry_statuses=retry_statuses,
                on_record=on_record,
            )
    finally:
        try:
            client.save_cache()
        except Exception:  # noqa: BLE001
            pass
        save_state(state, root, records)
    if stats:
        print("本轮识别结果：" + "，".join(f"{k} {v}" for k, v in sorted(stats.items(), key=lambda x: -x[1])))
    _print_status_counts(records)
    return 0


# ------------------------------------------------------------------ plan
def _resolve_templates(args, config: cfg.Config) -> dict:
    template = config.get("template") or cfg.DEFAULT_TEMPLATE
    folder_template = config.get("folder_template") or cfg.DEFAULT_FOLDER_TEMPLATE
    if args.preset:
        chosen = None
        for idx, (name, tpl, _folder) in enumerate(cfg.PRESETS):
            if args.preset == str(idx) or args.preset in name:
                chosen = (name, tpl, _folder)
                break
        if chosen is None:
            print("可用预设：", file=sys.stderr)
            for idx, (name, _t, _f) in enumerate(cfg.PRESETS):
                print(f"  {idx}) {name}", file=sys.stderr)
            raise SystemExit(2)
        print(f"使用预设：{chosen[0]}", file=sys.stderr)
        template, folder_template = chosen[1], chosen[2]
    if args.template:
        template = args.template
    if args.folder_template:
        folder_template = args.folder_template
    return {
        "template": template,
        "folder_template": folder_template,
        "ep_template": args.ep_template or cfg.DEFAULT_EP_TEMPLATE,
        "special_template": args.special_template or cfg.DEFAULT_SPECIAL_TEMPLATE,
        "organize": not args.no_organize,
        "write_nfo": not args.no_nfo and bool(config.get("write_nfo", True)),
        "download_images": not args.no_images and bool(config.get("download_images", True)),
        "group_collections": not args.no_collections and bool(config.get("group_collections", True)),
        "collection_suffix": config.get("collection_suffix", "Collection") or "Collection",
    }


def _build(args, records: list[dict], root: Path) -> list[organizer.Op]:
    config = _make_config()
    opts = _resolve_templates(args, config)
    if args.no_nfo:
        opts["write_nfo"] = False
    return organizer.build_plan(records, root, **opts)


def _select_records(args, records: list[dict], root: Path) -> list[dict]:
    """按 --under / --matched-only 过滤参与本次计划与执行的记录（默认全部）。"""
    picked = records
    unders = getattr(args, "under", None) or []
    if unders:
        prefixes = []
        for u in unders:
            p = Path(u)
            if not p.is_absolute():
                p = root / u
            prefixes.append(str(p.resolve(strict=False)).lower())
        def _under(rec: dict) -> bool:
            p = str(Path(rec["path"]).resolve(strict=False)).lower()
            for pre in prefixes:
                if p == pre or p.startswith(pre.rstrip("\\/") + os.sep):
                    return True
            return False
        picked = [r for r in picked if _under(r)]
    if getattr(args, "matched_only", False):
        picked = [r for r in picked if r.get("status") == "已匹配"]
    retry_log = getattr(args, "retry_failed", "")
    if retry_log:
        p = Path(retry_log)
        with p.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        failed = {
            row.get("源", "")
            for row in rows
            if row.get("结果") != "成功" and "目标已存在" not in (row.get("信息") or "")
        }
        picked = [r for r in picked if r["path"] in failed]
    return picked


def _rel(path: str, root: Path) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return path


def cmd_plan(args) -> int:
    state = Path(args.state)
    src_root, records = load_state(state)
    root = Path(args.root) if args.root else Path(src_root)
    if not root:
        print("状态文件里没有根目录，请用 --root 指定", file=sys.stderr)
        return 2
    print("正在生成计划…", file=sys.stderr, flush=True)
    selected = _select_records(args, records, root)
    if len(selected) != len(records):
        print(f"过滤：{len(selected)}/{len(records)} 条记录参与本次计划", file=sys.stderr, flush=True)
    ops = _build(args, selected, root)
    save_state(state, src_root, records)

    summary = organizer.plan_summary(ops)
    skipped = [op for op in ops if op.kind == "move" and op.note.startswith("跳过")]
    moves = [op for op in ops if op.kind == "move" and not op.note.startswith("跳过")]
    print(f"生成计划 {len(ops)} 条：")
    for kind, count in summary.items():
        print(f"  {organizer.OP_LABEL.get(kind, kind):<8} {count}")
    if skipped:
        print(f"  （其中目标重名跳过 {len(skipped)} 个）")
    print("源记录状态：")
    _print_status_counts(selected)

    preview = moves if args.all else moves[: args.head]
    if preview:
        print(f"\n移动/改名预览（{len(preview)}/{len(moves)}）：")
        for op in preview:
            print(f"  {_rel(op.src, root)}")
            print(f"    → {_rel(op.dst, root)}   [{op.note}]")
    for op in skipped[:10]:
        print(f"  跳过：{_rel(op.src, root)}：{op.note}")

    if args.out:
        out = Path(args.out)
        out.write_text(
            json.dumps(
                {
                    "root": str(root),
                    "ops": [dataclasses.asdict(op) for op in ops],
                },
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        print(f"\n计划已写入 {out}")
    return 0


# ------------------------------------------------------------------ OpenList 后端
class OpenListError(RuntimeError):
    pass


class OpenListClient:
    """通过 OpenList HTTP API 在云端直接改名/移动/写文件。

    实测（夸克 + OpenList v4.2.10）：WebDAV MOVE 会先做一份源备份，退化成下载再上传；
    /api/fs/rename 与 /api/fs/move 走夸克服务端接口，单次 0.1s 左右，不产生流量。
    """

    def __init__(
        self,
        base_url: str,
        token: str = "",
        token_file: str = "",
        username: str = "",
        password: str = "",
    ) -> None:
        self.base = base_url.rstrip("/")
        self.token = token.strip()
        if not self.token and token_file:
            path = Path(token_file)
            if path.exists():
                self.token = path.read_text(encoding="utf-8").strip()
        if not self.token and username:
            self.login(username, password)
        if not self.token:
            raise OpenListError(
                "没有可用的 OpenList 令牌：请传 --openlist-token-file 或 --openlist-user/--openlist-password"
            )
        self._dirs: set[str] = {"/"}

    def _request(self, method: str, path: str, body=None, raw=None, headers=None) -> dict:
        req = urllib.request.Request(self.base + path, method=method)
        req.add_header("Authorization", self.token)
        req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        try:
            with urllib.request.urlopen(req, data=data, timeout=120) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                return json.loads(text)
            except ValueError as inner:
                raise OpenListError(f"HTTP {exc.code}: {text[:120]}") from inner
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OpenListError(f"连接 OpenList 失败：{exc}") from exc

    def _call(self, method: str, path: str, body=None, **kw) -> object:
        out = self._request(method, path, body, **kw)
        if out.get("code") != 200:
            raise OpenListError(str(out.get("message") or out))
        return out.get("data")

    def login(self, username: str, password: str) -> None:
        out = self._request("POST", "/api/auth/login", {"username": username, "password": password})
        token = (out.get("data") or {}).get("token") or ""
        if out.get("code") != 200 or not token:
            raise OpenListError(f"OpenList 登录失败：{out.get('message')}")
        self.token = token

    def exists(self, path: str) -> bool:
        return self._request("POST", "/api/fs/get", {"path": path}).get("code") == 200

    def list_dir(self, path: str) -> list[dict]:
        """列出目录下全部条目（自动翻页）。目录不存在时抛 OpenListError。"""
        out: list[dict] = []
        page = 1
        while True:
            data = self._call(
                "POST",
                "/api/fs/list",
                {"path": path, "page": page, "per_page": 100, "refresh": False, "password": ""},
            ) or {}
            content = data.get("content") or []
            out.extend(content)
            total = int(data.get("total") or 0)
            if not content or len(out) >= total or page >= 60:
                break
            page += 1
        return out

    def ensure_dir(self, path: str) -> None:
        path = "/" + path.strip("/")
        if path in self._dirs:
            return
        cur = ""
        for part in [p for p in path.split("/") if p]:
            cur += "/" + part
            if cur in self._dirs:
                continue
            self._call("POST", "/api/fs/mkdir", {"path": cur})
            self._dirs.add(cur)

    def rename(self, path: str, new_name: str) -> None:
        self._call("POST", "/api/fs/rename", {"path": path, "name": new_name})

    def move(self, src_dir: str, dst_dir: str, names: list[str]) -> None:
        self._call("POST", "/api/fs/move", {"src_dir": src_dir, "dst_dir": dst_dir, "names": names})

    def remove(self, dir_path: str, names: list[str]) -> None:
        self._call("POST", "/api/fs/remove", {"dir": dir_path, "names": names})

    def put(self, path: str, data: bytes) -> None:
        header = urllib.parse.quote(path, safe="")
        self._call(
            "PUT",
            "/api/fs/put",
            raw=data,
            headers={"File-Path": header, "Content-Length": str(len(data))},
        )
        # 夸克上传提交是异步的：轮询直到文件真的出现在网盘里
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.exists(path):
                return
            time.sleep(0.4)
        raise OpenListError("上传后 20 秒内未在网盘看到文件")


def _to_cloud(local_path: str, mappings: list[tuple[str, str]] | None = None) -> str:
    """本地路径 → OpenList 里的路径。

    优先用 --map 前缀映射（快照路径 → /夸克网盘）；否则按盘符剥离：
    Q:\\夸克网盘\\影视\\a.mkv → /夸克网盘/影视/a.mkv
    """
    raw = str(local_path)
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    norm = raw.replace("\\", "/")
    for old, new in mappings or []:
        old_norm = old.replace("\\", "/").rstrip("/")
        if norm.lower().startswith(old_norm.lower()):
            rest = norm[len(old_norm):]
            return "/" + (new.strip("/") + rest).strip("/")
    if len(norm) >= 2 and norm[1] == ":":
        return "/" + norm[2:].lstrip("/")
    raise OpenListError(f"无法把本地路径映射为网盘路径：{raw}（可用 --map 本地前缀=/网盘前缀 指定）")


def _render_nfo_bytes(op, tmpdir: str) -> bytes | None:
    tmp = Path(tmpdir) / f"nfo_{abs(hash(op.dst))}.xml"
    tmp_op = organizer.Op(op.kind, op.src, str(tmp), op.note, op.payload, op.owner)
    message = apply_mod._do_nfo(tmp_op)
    if message == "无元数据，跳过" or not tmp.exists():
        return None
    return tmp.read_bytes()


def execute_openlist(
    ops: list[organizer.Op],
    api: OpenListClient,
    mappings: list[tuple[str, str]] | None = None,
    client=None,
    progress=None,
    root: Path | None = None,
) -> apply_mod.Report:
    report = apply_mod.Report(log_path=apply_mod._new_log())
    rows: list[dict[str, str]] = []
    tmpdir = tempfile.mkdtemp(prefix="mediashelf-cli-")
    try:
        def _transient(msg: str) -> bool:
            low = msg.lower()
            return any(k in low for k in ("inner error", "failed to get dst dir", "illegal text", "timeout", "too many requests"))

        for index, op in enumerate(ops, start=1):
            if progress:
                progress(index, len(ops), op)
            message = ""
            last_exc: Exception | None = None
            for attempt in range(1, 4):
                try:
                    if op.kind == "move":
                        src = _to_cloud(op.src, mappings)
                        dst = _to_cloud(op.dst, mappings)
                        src_dir, src_name = src.rsplit("/", 1)
                        dst_dir, dst_name = dst.rsplit("/", 1)
                        if api.exists(dst):
                            raise FileExistsError("目标已存在")
                        api.ensure_dir(dst_dir or "/")
                        if src_dir == dst_dir:
                            api.rename(src, dst_name)
                        elif src_name == dst_name:
                            api.move(src_dir, dst_dir, [src_name])
                        else:
                            api.rename(src, dst_name)
                            try:
                                api.move(src_dir, dst_dir, [dst_name])
                            except Exception:
                                # 移动失败时把名字改回去，保持与日志一致
                                try:
                                    api.rename(f"{src_dir}/{dst_name}", src_name)
                                except Exception:  # noqa: BLE001
                                    pass
                                raise
                        message = "已改名"
                    elif op.kind == "write_nfo":
                        data = _render_nfo_bytes(op, tmpdir)
                        if data is None:
                            message = "无元数据，跳过"
                        else:
                            cloud = _to_cloud(op.dst, mappings)
                            api.ensure_dir(cloud.rsplit("/", 1)[0])
                            api.put(cloud, data)
                            message = "已写入"
                    elif op.kind == "download":
                        local = Path(tmpdir) / f"dl_{index}"
                        if client is None or not client.download_image(op.src, local):
                            raise OSError("下载失败")
                        cloud = _to_cloud(op.dst, mappings)
                        api.ensure_dir(cloud.rsplit("/", 1)[0])
                        api.put(cloud, local.read_bytes())
                        message = "已下载"
                    elif op.kind == "mkdir":
                        api.ensure_dir(_to_cloud(op.dst, mappings))
                        message = "已建目录"
                    else:
                        raise ValueError(f"未知操作 {op.kind}")
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt < 3 and _transient(str(exc)):
                        # 刚建好的目录/刚改完名的文件在夸克侧可能有瞬时延迟，稍等重试
                        if op.kind == "move" and op.dst:
                            try:
                                api._dirs.discard(_to_cloud(op.dst, mappings).rsplit("/", 1)[0])
                            except Exception:  # noqa: BLE001
                                pass
                        time.sleep(1.2 * attempt)
                        continue
                    break
            if last_exc is not None:
                report.failed.append((op, str(last_exc)))
                rows.append({**op.as_row(), "结果": "失败", "信息": str(last_exc)})
                continue
            report.ok.append((op, message))
            rows.append({**op.as_row(), "结果": "成功", "信息": message})
    finally:
        apply_mod._write_log(report.log_path, rows)
        try:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)
        except OSError:
            pass
    return report


def clean_empty_openlist(
    api: OpenListClient,
    root: str,
    protect_top: tuple[str, ...] = categorize_mod.CATEGORY_DIRS,
) -> tuple[list[str], list[tuple[str, str]]]:
    """删除云端的空目录（自底向上）。只删没有任何文件/子目录的目录，有文件的一律不动。

    根目录下的一级分类目录（电影/电视剧/动漫/…）即使空了也保留。
    返回 (已删除路径列表, 失败列表)。
    """
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    root = "/" + root.strip("/")

    def walk(path: str, depth: int) -> bool:
        """返回该目录清理后是否还非空。"""
        try:
            items = api.list_dir(path)
        except Exception as exc:  # noqa: BLE001
            failed.append((path, str(exc)))
            return True
        kept = 0
        for it in items:
            name = it.get("name") or ""
            if not name:
                continue
            child = path.rstrip("/") + "/" + name
            if it.get("is_dir"):
                has_content = walk(child, depth + 1)
                if not has_content and not (depth == 0 and name in protect_top):
                    try:
                        api.remove(path, [name])
                        removed.append(child)
                        continue
                    except Exception as exc:  # noqa: BLE001
                        failed.append((child, str(exc)))
                kept += 1
            else:
                kept += 1
        return kept > 0

    walk(root, 0)
    return removed, failed


def undo_openlist(
    log_path: Path, api: OpenListClient, mappings: list[tuple[str, str]] | None = None
) -> tuple[int, int]:
    restored = 0
    removed = 0
    with log_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in reversed(rows):
        if row.get("结果") != "成功":
            continue
        action = row.get("操作", "")
        src, dst = row.get("源", ""), row.get("目标", "")
        try:
            if action == "移动/改名":
                csrc = _to_cloud(src, mappings)
                cdst = _to_cloud(dst, mappings)
                if not api.exists(cdst) or api.exists(csrc):
                    continue
                src_dir, src_name = csrc.rsplit("/", 1)
                dst_dir, dst_name = cdst.rsplit("/", 1)
                api.ensure_dir(src_dir or "/")
                if src_dir == dst_dir:
                    api.rename(cdst, src_name)
                elif src_name == dst_name:
                    api.move(dst_dir, src_dir, [dst_name])
                else:
                    api.rename(cdst, src_name)
                    api.move(dst_dir, src_dir, [src_name])
                restored += 1
            elif action in ("写入 nfo", "下载图片"):
                cdst = _to_cloud(dst, mappings)
                if api.exists(cdst):
                    dst_dir, dst_name = cdst.rsplit("/", 1)
                    api.remove(dst_dir, [dst_name])
                    removed += 1
        except Exception:  # noqa: BLE001 - 撤销尽力而为，单条失败继续
            continue
    return restored, removed


def _openlist_from_args(args) -> OpenListClient:
    try:
        return OpenListClient(
            args.openlist,
            token=getattr(args, "openlist_token", ""),
            token_file=getattr(args, "openlist_token_file", ""),
            username=getattr(args, "openlist_user", ""),
            password=getattr(args, "openlist_password", ""),
        )
    except OpenListError as exc:
        raise SystemExit(f"OpenList：{exc}") from exc


def _parse_maps(items: list[str] | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in items or []:
        if "=" not in item:
            raise SystemExit("--map 格式应为 本地前缀=/网盘前缀")
        old, new = item.split("=", 1)
        out.append((old, new))
    return out


# ------------------------------------------------------------------ apply
def cmd_apply(args) -> int:
    state = Path(args.state)
    src_root, records = load_state(state)
    root = Path(args.root) if args.root else Path(src_root)
    if not root:
        print("状态文件里没有根目录，请用 --root 指定", file=sys.stderr)
        return 2
    selected = _select_records(args, records, root)
    if len(selected) != len(records):
        print(f"过滤：{len(selected)}/{len(records)} 条记录参与本次执行", file=sys.stderr, flush=True)
    ops = _build(args, selected, root)
    if not ops:
        print("没有可执行的操作（可能全都无需改名，或目标重名被跳过）。")
        return 0
    summary = organizer.plan_summary(ops)
    print("将执行：" + "，".join(f"{organizer.OP_LABEL.get(k, k)} {v}" for k, v in summary.items()))

    if not args.yes:
        if not sys.stdin.isatty():
            print("非交互环境需要加 --yes 才会执行。", file=sys.stderr)
            return 2
        answer = input("确认执行？输入 y 继续：").strip().lower()
        if answer != "y":
            print("已取消。")
            return 1

    client = None
    if any(op.kind == "download" for op in ops):
        config = _make_config()
        client = _make_client(args, config, need=False)

    total = len(ops)
    interval = _log_interval(args)
    astats = {"done": 0, "name": "", "kind": ""}
    t_apply = time.time()
    backend = "OpenList API" if args.openlist else "本地文件系统"
    print(f"开始执行 {total} 条（{backend}）…", file=sys.stderr, flush=True)

    def progress(done: int, count: int, op) -> None:
        astats["done"] = done
        astats["name"] = Path(op.src or op.dst).name
        astats["kind"] = organizer.OP_LABEL.get(op.kind, op.kind)
        if interval <= 0:
            print(f"  {done}/{count} {astats['kind']} {astats['name']}", file=sys.stderr, flush=True)

    with Heartbeat(
        interval,
        lambda: f"  执行中 {astats['done']}/{total}，最近：{astats['kind']} {astats['name']}（已用 {time.time() - t_apply:.0f}s）",
    ):
        if args.openlist:
            api = _openlist_from_args(args)
            report = execute_openlist(
                ops, api, _parse_maps(args.map), client=client, progress=progress, root=root
            )
        else:
            report = apply_mod.execute(ops, client=client, progress=progress, root=root)
    print(f"执行完成：成功 {len(report.ok)} 条，失败 {len(report.failed)} 条（共 {total}，用时 {time.time() - t_apply:.1f}s）")
    if report.log_path:
        print(f"日志：{report.log_path}")
    for op, err in report.failed[:20]:
        print(f"  失败：{_rel(op.src or op.dst, root)}：{err}")
    if len(report.failed) > 20:
        print(f"  ……另有 {len(report.failed) - 20} 条失败，见日志")
    if report.residuals:
        print(f"源目录残留：{len(report.residuals)} 个目录")
        for item in report.residuals[:10]:
            names = "、".join(n for n, _ in item["files"][:5])
            print(f"  {_rel(item['src_dir'], root)}：{names}")
    save_state(state, src_root, records)
    if report.ok and args.clean_empty:
        if args.openlist:
            print("清理空目录…", file=sys.stderr, flush=True)
            removed, failed = clean_empty_openlist(api, _to_cloud(str(root), _parse_maps(args.map)))
            print(f"清理空目录：删除 {len(removed)} 个" + (f"，失败 {len(failed)} 个" if failed else ""))
            for path in removed[:10]:
                print(f"  删除 {path}")
            if len(removed) > 10:
                print(f"  ……另有 {len(removed) - 10} 个")
        else:
            ok, bad = _clean_empty_local(root)
            print(f"清理空目录：删除 {ok} 个" + (f"，失败 {bad} 个" if bad else ""))
    return 0 if not report.failed else 1


# ------------------------------------------------------------------ undo
def cmd_undo(args) -> int:
    log_path = Path(args.log) if args.log else apply_mod.latest_log()
    if not log_path or not log_path.exists():
        print("找不到执行日志。", file=sys.stderr)
        return 2
    if not args.yes:
        if not sys.stdin.isatty():
            print("非交互环境需要加 --yes 才会执行。", file=sys.stderr)
            return 2
        answer = input(f"按 {log_path.name} 撤销？输入 y 继续：").strip().lower()
        if answer != "y":
            print("已取消。")
            return 1
    print("开始撤销…", file=sys.stderr, flush=True)
    if args.openlist:
        api = _openlist_from_args(args)
        restored, removed = undo_openlist(log_path, api, _parse_maps(args.map))
    else:
        restored, removed = apply_mod.undo(log_path)
    print(f"已还原移动 {restored} 条，删除新写入文件 {removed} 个（日志：{log_path}）")
    return 0


# ------------------------------------------------------------------ categorize（整理结果再按分类归档）
def _categorize_plan(records: list[dict], root: Path) -> list[tuple[str, str, str]]:
    mapping = categorize_mod.plan_records(records, root, only_status="已匹配")
    plan = [(name, dst, note) for name, (dst, note) in mapping.items()]
    plan.sort(key=lambda x: x[1])
    return plan


def _clean_empty_local(root: Path) -> tuple[int, int]:
    result = cleanup_mod.remove_empty_folders(root, protect_top=categorize_mod.CATEGORY_DIRS)
    for path, err in result.failed[:5]:
        print(f"  清理失败 {path}：{err}", file=sys.stderr)
    return result.ok, len(result.failed)


def cmd_clean_empty(args) -> int:
    """清理空目录：默认只删完全空（没有任何文件和子目录）的目录，不碰有文件的目录。"""
    target = args.dir_input
    src_root = ""
    if not target:
        state_path = Path(args.state)
        if state_path.exists():
            src_root, _records = load_state(state_path)
            target = src_root
    if not target:
        print("请指定要清理的目录，或用 --state 指向状态文件。", file=sys.stderr)
        return 2
    root = Path(target)
    if args.openlist:
        api = _openlist_from_args(args)
        mappings = _parse_maps(args.map)
        cloud_root = _to_cloud(str(root), mappings) if (mappings or not src_root) else _to_cloud(src_root, mappings)
        print(f"开始检查云端空目录：{cloud_root} …", file=sys.stderr, flush=True)
        t0 = time.time()
        removed, failed = clean_empty_openlist(api, cloud_root)
        print(f"空目录已清理：删除 {len(removed)} 个，失败 {len(failed)} 个（用时 {time.time() - t0:.1f}s）")
        for path in removed[:30]:
            print(f"  删除 {path}")
        if len(removed) > 30:
            print(f"  ……另有 {len(removed) - 30} 个")
        for path, err in failed[:10]:
            print(f"  失败 {path}：{err}")
        return 0
    print(f"开始检查空目录：{root} …", file=sys.stderr, flush=True)
    ok, bad = _clean_empty_local(root)
    print(f"空目录已清理：删除 {ok} 个，失败 {bad} 个")
    return 0


def cmd_categorize(args) -> int:
    state = Path(args.state)
    src_root, records = load_state(state)
    root = Path(args.root) if args.root else Path(src_root)
    if not root:
        print("状态文件里没有根目录", file=sys.stderr)
        return 2
    print("正在统计分类…", file=sys.stderr, flush=True)
    plan = _categorize_plan(records, root)
    if args.only:
        wanted = set(args.only)
        plan = [p for p in plan if p[0] in wanted]
    if not plan:
        print("没有需要归档的条目。")
        return 0

    cats = Counter(p[1].split("/")[0] for p in plan)
    print(f"共 {len(plan)} 个根目录条目待归档：" + "，".join(f"{k} {v}" for k, v in cats.most_common()))
    for name, dst, note in plan:
        print(f"  {name}  →  {dst}   [{note}]")

    ops = [
        organizer.Op("move", str(root / name), str(root / dst), "分类归档：" + note, owner=str(root / name))
        for name, dst, note in plan
    ]
    if not args.yes:
        print("\n预览模式（未改动任何文件）；确认无误后加 --yes 执行。")
        return 0

    api = _openlist_from_args(args)
    mappings = _parse_maps(args.map)
    # 状态文件是静态的：已归档过的条目源已不在根目录，执行前剔除
    alive = []
    gone = []
    for op in ops:
        if api.exists(_to_cloud(op.src, mappings)):
            alive.append(op)
        else:
            gone.append(op)
    if gone:
        print(f"跳过 {len(gone)} 条：根目录已无该条目（应已归档）：" + "、".join(Path(op.src).name for op in gone[:5]) + ("…" if len(gone) > 5 else ""))
    ops = alive
    if not ops:
        print("没有需要归档的条目。")
        return 0
    total = len(ops)
    interval = _log_interval(args)
    stats = {"done": 0, "name": ""}
    t0 = time.time()
    print(f"开始归档 {total} 个条目（OpenList API）…", file=sys.stderr, flush=True)

    def progress(done: int, count: int, op) -> None:
        stats["done"] = done
        stats["name"] = Path(op.src).name

    with Heartbeat(
        interval,
        lambda: f"  归档中 {stats['done']}/{total}，最近：{stats['name']}（已用 {time.time() - t0:.0f}s）",
    ):
        report = execute_openlist(ops, api, mappings, progress=progress, root=root)
    print(f"归档完成：成功 {len(report.ok)} 条，失败 {len(report.failed)} 条（共 {total}，用时 {time.time() - t0:.1f}s）")
    if report.log_path:
        print(f"日志：{report.log_path}")
    for op, err in report.failed[:30]:
        print(f"  失败：{_rel(op.src, root)} → {_rel(op.dst, root)}：{err}")
    if len(report.failed) > 30:
        print(f"  ……另有 {len(report.failed) - 30} 条失败")
    if report.ok and args.clean_empty:
        cloud_root = _to_cloud(str(root), mappings)
        print("清理空目录…", file=sys.stderr, flush=True)
        removed, failed = clean_empty_openlist(api, cloud_root)
        print(f"清理空目录：删除 {len(removed)} 个" + (f"，失败 {len(failed)} 个" if failed else ""))
    return 0 if not report.failed else 1


# ------------------------------------------------------------------ config / templates
def cmd_config(args) -> int:
    config = _make_config()
    if args.set:
        for pair in args.set:
            if "=" not in pair:
                print(f"格式应为 key=value：{pair}", file=sys.stderr)
                return 2
            key, value = pair.split("=", 1)
            if key not in cfg.DEFAULTS:
                print(f"未知配置项：{key}", file=sys.stderr)
                return 2
            if key in ("write_nfo", "download_images", "group_collections", "recursive", "keep_nfo_backup"):
                config.set(key, value.strip().lower() in ("1", "true", "yes", "on"))
            elif key == "probe_workers":
                config.set(key, int(value))
            else:
                config.set(key, value)
        config.save()
        print(f"已保存到 {config.path}")
    if args.show or not args.set:
        data = config.as_dict()
        if data.get("tmdb_key"):
            data["tmdb_key"] = data["tmdb_key"][:6] + "…" + data["tmdb_key"][-4:]
        print(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"配置文件：{config.path}")
    return 0


def cmd_templates(_args) -> int:
    print("命名预设（--preset）：")
    for idx, (name, tpl, folder) in enumerate(cfg.PRESETS):
        print(f"  {idx}  {name}")
        print(f"     模板：{tpl}")
        print(f"     目录：{folder}")
    print("\n可用字段：")
    for token, desc, sample in naming.FIELD_DOCS:
        print(f"  {token:<12} {desc}（如 {sample}）")
    return 0


# ------------------------------------------------------------------ 入口
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mediashelf-cli",
        description="MediaShelf 命令行版：扫描 → 识别 → 计划 → 执行 → 撤销",
    )
    parser.add_argument("--state", default=DEFAULT_STATE, help="状态文件路径（默认 mediashelf_state.json）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("scan", help="扫描视频文件")
    p.add_argument("root", help="媒体根目录")
    p.add_argument("--no-probe", action="store_true", help="跳过 ffprobe 探测（网络盘/占位文件用）")
    p.add_argument("--ffprobe", default="", help="ffprobe 路径")
    p.add_argument("--workers", type=int, default=4, help="探测并发数（默认 4）")
    p.add_argument("--no-recursive", action="store_true", help="只扫一层")
    p.add_argument("--max-depth", type=int, default=6)
    p.add_argument("--log-interval", type=float, default=None,
                   help="心跳日志间隔秒数（默认 5；0 关闭；也可用环境变量 MEDIASHELF_LOG_INTERVAL）")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("identify", help="联网识别（TMDB，缺 Key 时回退 Wikidata）")
    p.add_argument("--tmdb-key", default="", help="TMDB Key（默认读 MediaShelf 配置/环境变量）")
    p.add_argument("--language", default="")
    p.add_argument("--proxy", default="", help="如 http://127.0.0.1:7897")
    p.add_argument("--wiki", action="store_true", help="强制使用 Wikidata")
    p.add_argument("--delay", type=float, default=0.65, help="每条间隔秒数（默认 0.65）")
    p.add_argument("--limit", type=int, default=0, help="本次最多识别条数（0 不限）")
    p.add_argument("--retry", action="store_true", help="重试 无匹配/需人工确认/出错 的记录")
    p.add_argument("--log-interval", type=float, default=None, help="心跳日志间隔秒数（默认 5；0 关闭）")
    p.set_defaults(func=cmd_identify)

    def add_plan_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--root", default="", help="目标根目录（默认用状态文件里的扫描根目录）")
        p.add_argument("--preset", default="", help="命名预设序号或名称关键字，见 templates 命令")
        p.add_argument("--template", default="", help="文件名模板（覆盖预设）")
        p.add_argument("--folder-template", default="", help="目录模板")
        p.add_argument("--ep-template", default="", help="剧集文件名模板")
        p.add_argument("--special-template", default="", help="特别篇文件名模板")
        p.add_argument("--no-organize", action="store_true", help="只改名，不建目录")
        p.add_argument("--no-nfo", action="store_true", help="不写 nfo")
        p.add_argument("--no-images", action="store_true", help="不下载海报")
        p.add_argument("--no-collections", action="store_true", help="不按系列合集归类")
        p.add_argument("--under", action="append", default=[], metavar="子目录",
                       help="只处理该子目录下的记录（相对扫描根或绝对路径，可多次指定）")
        p.add_argument("--matched-only", action="store_true", help="只处理识别状态为「已匹配」的记录")
        p.add_argument("--retry-failed", default="", metavar="LOG.csv",
                       help="只重跑该执行日志里失败（不含目标已存在）的条目")
        p.add_argument("--no-clean-empty", dest="clean_empty", action="store_false",
                       help="整理完成后不自动删除空目录（默认会自动清理）")

    p = sub.add_parser("plan", help="生成计划并预览（不落盘）")
    add_plan_args(p)
    p.add_argument("--head", type=int, default=30, help="预览前 N 条移动（默认 30）")
    p.add_argument("--all", action="store_true", help="打印全部移动")
    p.add_argument("--out", default="", help="把计划写入 JSON 文件")
    p.set_defaults(func=cmd_plan)

    def add_openlist_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--openlist", default="", help="改用 OpenList API 执行，如 http://127.0.0.1:15244")
        p.add_argument("--openlist-token", default="", help="OpenList 登录令牌")
        p.add_argument("--openlist-token-file", default="", help="存放令牌的文本文件")
        p.add_argument("--openlist-user", default="", help="OpenList 用户名（自动登录换令牌）")
        p.add_argument("--openlist-password", default="", help="OpenList 密码")
        p.add_argument("--map", action="append", default=[], metavar="本地前缀=/网盘前缀",
                       help="本地路径到网盘路径的前缀映射，可多次指定")

    p = sub.add_parser("apply", help="执行计划（改名/归档/写 nfo/下载海报）")
    add_plan_args(p)
    add_openlist_args(p)
    p.add_argument("--tmdb-key", default="")
    p.add_argument("--language", default="")
    p.add_argument("--proxy", default="")
    p.add_argument("--wiki", action="store_true")
    p.add_argument("--yes", action="store_true", help="跳过确认直接执行")
    p.add_argument("--log-interval", type=float, default=None, help="心跳日志间隔秒数（默认 5；0 关闭）")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("undo", help="按执行日志撤销")
    p.add_argument("--log", default="", help="日志 CSV 路径（默认最新一份）")
    add_openlist_args(p)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_undo)

    p = sub.add_parser("categorize", help="把整理后的根目录条目归入 电影/电视剧/动漫/综艺/电视节目/其他")
    p.add_argument("--root", default="", help="整理根目录（默认用状态文件里的根目录）")
    p.add_argument("--only", action="append", default=[], metavar="条目名",
                   help="只归档指定根目录条目（可多次，用于试点）")
    add_openlist_args(p)
    p.add_argument("--yes", action="store_true", help="执行归档；不加则只预览")
    p.add_argument("--no-clean-empty", dest="clean_empty", action="store_false",
                   help="归档后不自动删除空目录（默认自动清理）")
    p.add_argument("--log-interval", type=float, default=None, help="心跳日志间隔秒数（默认 5；0 关闭）")
    p.set_defaults(func=cmd_categorize)

    p = sub.add_parser("clean-empty", help="删除空目录（只删完全空的；有文件/子目录的不动）")
    p.add_argument("dir_input", nargs="?", default="", help="要清理的目录（默认用状态文件里的根目录）")
    add_openlist_args(p)
    p.set_defaults(func=cmd_clean_empty)

    p = sub.add_parser("config", help="查看/修改 MediaShelf 配置（与 GUI 共用）")
    p.add_argument("--show", action="store_true")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("templates", help="列出命名预设与模板字段")
    p.set_defaults(func=cmd_templates)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())