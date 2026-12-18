# MediaShelf CLI

`mediashelf/cli.py` 是 MediaShelf 的命令行版本：复用同一套命名模板、TMDB 识别、计划生成与执行日志逻辑，
不依赖 PySide6（只需要 `requests`，已安装）。

```
python -m mediashelf.cli --state 状态.json <命令> [选项]
```

状态文件默认 `mediashelf_state.json`，保存扫描结果和识别元数据，`identify / plan / apply` 可以任意中断、续跑。

长任务（scan / identify / apply）每 5 秒向 stderr 打一条心跳日志（已扫目录数、当前进度、已用时间），
可用 `--log-interval 10` 调整间隔、`--log-interval 0` 关闭，或设环境变量 `MEDIASHELF_LOG_INTERVAL`。

## 命令

| 命令 | 作用 | 常用示例 |
|---|---|---|
| `scan` | 扫描视频文件，判定电影/剧集与季集号，可选 ffprobe 探测 | `scan "Q:\夸克网盘\影视" --no-probe` |
| `identify` | 联网识别（TMDB，缺 Key 时回退 Wikidata） | `identify --delay 0.35` / `identify --retry` |
| `plan` | 生成整理计划并预览，不改动文件 | `plan --preset 简洁 --no-nfo --no-images` |
| `apply` | 执行计划（改名/归档/写 nfo/下载海报），成功后自动清理空目录 | `apply --preset 简洁 --yes` |
| `categorize` | 整理后再分类：移入 电影/电视剧/动漫/综艺/电视节目/其他；同名跨类型按最早年份归入合集；成功后自动清理空目录 | `categorize --openlist http://127.0.0.1:15244 --openlist-token-file ... --map ... --yes` |
| `clean-empty` | 单独清理空目录（只删完全空的目录，有文件/子目录的不动） | `clean-empty --openlist ... --map ...` |
| `undo` | 按执行日志撤销 | `undo --yes` |
| `config` | 查看/修改 MediaShelf 配置（与 GUI 共用） | `config --show` |
| `templates` | 列出命名预设与模板字段 | `templates` |

### scan

- 目录分类规则与 GUI 相同：同一目录里出现 ≥2 个不同集号才算剧集。
- `--no-probe`：跳过 ffprobe。网络盘、快照占位文件、或打算用「简洁」模板（不需要分辨率/编码字段）时用。
- 默认并发 4 路探测，可 `--workers 8`。探测结果按 25 条/20 秒落盘，可随时中断。

### identify

- 默认读 MediaShelf 配置里的 TMDB Key（`%APPDATA%\MediaShelf\config.json`），也可 `--tmdb-key` / 环境变量 `MEDIASHELF_TMDB_KEY`。
- 代理优先级：`--proxy` → `MEDIASHELF_PROXY` → Windows 系统代理（Internet 选项）。
- 同一部剧的多集只搜索一次（按「类型+查询词+年份」缓存），后续集数只补集标题。
- `--retry` 重试 `无匹配 / 需人工确认 / 识别出错` 等状态的记录；`--limit N` 只跑前 N 条。
- 每次运行结束自动保存 TMDB 缓存（`%APPDATA%\MediaShelf\data\tmdb_cache.json`）。

### plan

- `--preset 简洁`：`片名 (年份)/片名 (年份).mkv`、`剧名 (年份)/Season 01/...`，适合 Jellyfin/Emby 刮削。
- 不带 `--preset` 时沿用 MediaShelf 配置里的模板（本机配置是 `{cn}.{en}.{year}.{source}.{res}.{codec}.{hdr}.{audio}-{group}`；
  在 `--no-probe` 下这些字段为空，会被自动压缩掉）。
- 目标重名的记录会标记「跳过」，不会覆盖已有文件。
- `--matched-only`：只处理识别状态为「已匹配」的记录（跳过 无匹配/需人工确认/目标重名 的，适合网盘整理前先避开未识别文件）。
- `--under <子目录>`：只处理该子目录下的记录（相对扫描根或绝对路径，可多次指定），用于拿单个剧集/文件夹试点。
- `--retry-failed <执行日志.csv>`：只重跑该日志里失败的条目（自动跳过「目标已存在」的重复项）。OpenList 的瞬时错误（inner error / dst dir not found / illegal text）执行时已自动重试 3 次。
- `--out plan.json` 可导出完整计划；预览默认只打印前 30 条移动（`--head N` / `--all`）。

### apply

- 默认直接文件系统操作（`os.rename`，同盘元数据操作）。
- `--openlist URL`：改用 OpenList HTTP API 在云端执行，适合挂载的夸克/网盘（见下）。
  - 令牌：`--openlist-token-file`、`--openlist-token`，或 `--openlist-user/--openlist-password` 自动登录。
  - `--map 本地前缀=/网盘前缀`：把状态文件里的本地路径映射为网盘路径，可多次指定。
    例：`--map "E:\learn\网盘挂载\quark-snapshot\夸克网盘=/夸克网盘"`。
    不指定 `--map` 时按盘符剥离：`Q:\夸克网盘\影视\a.mkv` → `/夸克网盘/影视/a.mkv`。
- 执行日志写到 `%APPDATA%\MediaShelf\logs\执行日志_*.csv`。
- `--yes` 跳过确认（非交互环境必须）。
- 全部成功后有自动清理空目录：本地模式用 `cleanup.remove_empty_folders`，OpenList 模式递归删除云端完全空的目录（一级分类目录 电影/电视剧/动漫/综艺/电视节目/其他 永远保留）。加 `--no-clean-empty` 可关闭。

### categorize / clean-empty

- `categorize` 规则在 `mediashelf/categorize.py`，CLI 与 GUI 共用：
  - 分类优先按原目录判断（动漫目录里的动画电影仍归动漫）；原属剧集目录但 `kind == movie` 的归 电影。
  - 同名跨类型（例：`爱情公寓 (2009)` 电视剧 + `爱情公寓 (2018)` 电影）按最早年份那条的类型归类，建 `<类型>/<片名> Collection/`，主类型直接放里面，其他类型放 `Collection/<类型>/` 子目录。
- `categorize` 默认只预览，加 `--yes` 才执行；`--only 条目名` 可试点。执行/归档成功后自动清理空目录，`--no-clean-empty` 关闭。
- `clean-empty` 不传目录时用状态文件里的根目录；本地模式只删完全空的目录，云端模式用 OpenList API 删除（一级分类目录受保护），有文件/子目录的旧目录不会动。

### undo

- 不带 `--openlist`：按日志反向 `os.rename`，并删除新写入的 nfo/图片。
- 带 `--openlist` + `--map`：通过 OpenList API 还原移动、删除新写入文件。
- 只还原文件，不删除整理时新建的空目录。

## OpenList 后端（夸克网盘）

实测（OpenList v4.2.10 + 夸克驱动）：

| 操作 | 结果 |
|---|---|
| WebDAV 读取 / PROPFIND | 正常 |
| WebDAV MKCOL / PUT | 需要给用户在「权限」里加上 **WebDAV 管理（512）**，否则 403 |
| WebDAV MOVE | OpenList 会先做一份源备份，对夸克退化成「下载再上传」，大文件不可用 |
| API `/api/fs/rename` `/api/fs/move` | 走夸克服务端接口，约 0.05–0.1s/次，不产生流量 ✅ |
| API `/api/fs/put` | 可写 nfo / 海报，上传提交有 1–2s 延迟（CLI 会轮询确认） |

所以 CLI 对网盘采用：**本地快照扫描/识别/预览 → OpenList API 云端改名移动**。

## 整理夸克网盘「影视」的推荐流程

```powershell
$env:PYTHONPATH = "E:\learn\网盘挂载\media-shelf\media-shelf-main"

# 0) 扫描（本机已用快照完成，state-yingshi.json）
python -m mediashelf.cli --state "E:\learn\网盘挂载\mediashelf-cli\state-yingshi.json" `
  scan "E:\learn\网盘挂载\quark-snapshot\夸克网盘\影视" --no-probe

# 1) 联网识别（可中断、可 --retry 补跑）
python -m mediashelf.cli --state "...\state-yingshi.json" identify --delay 0.35

# 2) 预览计划（不改文件）
python -m mediashelf.cli --state "...\state-yingshi.json" plan --preset 简洁 --no-nfo --no-images --head 40

# 3) 先拿 1 个目录试点：小改 state（或单独 scan 单目录）后 apply，再 undo 验证
python -m mediashelf.cli --state "...\state-yingshi.json" apply --preset 简洁 --no-nfo --no-images `
  --openlist http://127.0.0.1:15244 --openlist-token-file "E:\learn\网盘挂载\openlist\.token" `
  --map "E:\learn\网盘挂载\quark-snapshot\夸克网盘=/夸克网盘" --yes

# 4) 确认无误后全量；撤销：
python -m mediashelf.cli undo --yes --openlist http://127.0.0.1:15244 `
  --openlist-token-file "E:\learn\网盘挂载\openlist\.token" `
  --map "E:\learn\网盘挂载\quark-snapshot\夸克网盘=/夸克网盘"
```

注意：
- 缺 ffprobe 字段时「4K 版」和「1080P 版」会算出同一个目标名，后到的被「目标重名」跳过（MediaShelf 多版本撞名规则）。
- nfo / 海报需要 TMDB 匹配成功（`已匹配` 或手工确认）才会生成。
- 整理 / 分类完成后会自动清理完全空的目录；有残留文件（旧海报、nfo、样片等）的旧目录不会动，可单独用 `clean-empty` 复查。