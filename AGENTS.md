# AGENTS.md — 给 AI / 协作者的项目说明

本仓库是 **MediaShelf**（影视库整理工具，PySide6 桌面版）的源码。
已在其上新增了一套**纯命令行版本（CLI）**，并针对「夸克网盘 → OpenList」挂载场景做了适配。
修改代码前先读本文件，可避免踩已踩过的坑。

## 目录速览

| 路径 | 说明 |
|---|---|
| `mediashelf/core.py` `organizer.py` `naming.py` `metadata.py` `apply.py` `config.py` | 原有核心逻辑：扫描、命名模板、TMDB、计划生成、本地执行/撤销、配置 |
| `mediashelf/cli.py` | **CLI 主程序**：`scan / identify / plan / apply / categorize / clean-empty / undo / config / templates`，含 OpenList 后端与心跳日志 |
| `mediashelf/categorize.py` | **分类归档规则（CLI 与 GUI 共用）**：类型判定 `record_type`、合集规划 `plan_folders`、给计划加前缀 `apply_to_plan` |
| `mediashelf/cleanup.py` | 空壳目录扫描 + `remove_empty_folders`（只删完全空目录） |
| `mediashelf/identify.py` | **纯 Python 识别模块**：从 `ui/workers.py` 移植出的 `classify_media / identify_one / run_identify` 等，不依赖 Qt，带 TMDB 搜索缓存 |
| `mediashelf/ui/` | GUI（Qt），CLI 不导入它 |
| `docs/CLI.md` | CLI 详细用法、OpenList 后端实测结论、整理流程示例 |
| `tests/test_core.py` `tests/test_categorize.py` | 原有核心测试 + 分类归档/空目录清理测试（纯 Python，不依赖 Qt） |
| `mediashelf/organizer.py` 的 `scan()` | 新增可选 `progress(dirs_seen, files_found, current_dir)` 回调，GUI/旧调用不传也兼容 |

## 运行环境（本机）

- Windows 11，PowerShell 7，Python 3.13（`python` 可直接调用），依赖只有 `requests`（CLI 不需要 PySide6）。
- 不安装包直接跑：`python -m mediashelf.cli ...`（在仓库根目录）或设 `PYTHONPATH`。
- GUI 打包：`D:\environment\pyenv\pyenv-win\versions\3.12.7\python.exe scripts\build.py`（该环境已装 Python 3.12.7 + PySide6 + PyInstaller；产物 `dist\MediaShelf.exe`，约 51 MB）。
- 快捷入口：`E:\learn\网盘挂载\mediashelf-cli\mscli.cmd`（内部 `chcp 65001` + 相对路径设 PYTHONPATH + `python -m mediashelf.cli %*`），在该目录下用 `.\mscli --state xxx.json <命令>`，避免中文路径在 cmd 乱码。
- MediaShelf 配置（与 GUI 共用）：`%APPDATA%\MediaShelf\config.json`，含 TMDB v4 Key、语言 `zh-CN`、默认模板等。
- TMDB 直连超时：CLI 会自动读 **Windows 系统代理**注册表（本机是 `127.0.0.1:7897`），也可 `--proxy` 或 `MEDIASHELF_PROXY`。
- ffprobe：默认从配置/环境/常见路径找（本机 `D:\environment\ffmpeg\bin\ffprobe.exe`）；快照占位文件必须 `--no-probe`。

## 核心约定（改代码必须遵守）

1. **CLI 不得引入 Qt / PySide6 依赖**；新增识别逻辑放 `identify.py`，新增命令/执行逻辑放 `cli.py`。
2. **状态文件（`--state`，JSON）** 是唯一进度载体，格式：`{version, root, updated, records:[{path,name,size,probe,meta,source,group,edition,kind,season,episode,checked,status,target,query}]}`。断点续跑必须成立：反复 `identify` 只处理 `checked == false` 的记录。
3. **`plan` 纯只读**：不改文件、不联网；`apply` 才落盘。新增功能保持这个边界。
4. **默认不动文件、不删文件**：`apply` 只做改名/移动/（可选）写 nfo 与下载海报；`undo` 按执行日志（`%APPDATA%\MediaShelf\logs\执行日志_*.csv`）还原，不删新建空目录。目标同名一律跳过，不覆盖。
5. **长任务必须有心跳日志**：`scan / identify / apply` 默认每 5 秒向 stderr 打一行（`--log-interval N` 调整，`0` 关闭，`MEDIASHELF_LOG_INTERVAL` 环境变量），启动时立刻打一行「开始…」，结束打总用时。不要写大量逐条日志。
6. **对网盘只走 OpenList HTTP API 改名/移动**（`/api/fs/rename`、`/api/fs/move`，服务端 0.05–0.1s、不走流量）；**禁止用 WebDAV 写入/MOVE 操作大文件**，也**不要下载/上传媒体文件本体**。上传 nfo/海报用 `/api/fs/put`（`File-Path` URL 编码头），提交后轮询确认文件出现。
7. 改完先自检：
   ```powershell
   python -m py_compile mediashelf\cli.py mediashelf\identify.py mediashelf\organizer.py
   python -m pytest tests\test_core.py -q   # 或 python -m unittest（视环境是否装了 pytest）
   ```
   并用临时 state 文件跑一遍 `scan → plan` 冒烟（勿污染用户真实 state）。

## 本机相关路径（仓库外）

- `E:\learn\网盘挂载\mediashelf-cli\`：用户工作目录
  - `mscli.cmd` 快捷入口；`local-state.json`（`N:\综艺`，已整理过）；`state-yingshi.json`（夸克影视区快照状态，2413 条）
  - `identify.log`、`plan-yingshi-preview.json`（plan 导出示例）
- `E:\learn\网盘挂载\quark-snapshot\夸克网盘\`：通过 OpenList API 生成的稀疏占位快照（影视区路径前缀），CLI 的 `--map "E:\learn\网盘挂载\quark-snapshot\夸克网盘=/夸克网盘"` 就是快照 → 网盘路径映射
- OpenList：`http://127.0.0.1:15244`，二进制在 `E:\learn\网盘挂载\openlist\`，令牌文件 `E:\learn\网盘挂载\openlist\.token`（勿把密码/token/夸克 Cookie 写进仓库或输出给用户）
- 网盘 WebDAV 映射盘 `Q:` → OpenList WebDAV，可读但慢；扫描/识别一律用快照，不用 Q:

## OpenList 后端要点（踩坑记录）

- OpenList admin 用户需有权限位 `512`（WebDAV 管理），否则 WebDAV 403；API 改名/移动不受此限。
- **API 鉴权头是裸令牌**：`Authorization: <token>`，不要加 `Bearer ` 前缀（加前缀会报 `token is invalidated`）。每次重新登录会使旧令牌失效，`.token` 要随之刷新。
- **快照是静态的**：`apply --openlist` 改的是云端真实文件，快照占位树不会跟着变；之后要再规划需重新生成快照并 `scan`（`undo` 仍按执行日志 CSV 还原，不依赖快照）。
- `apply` 支持 `--matched-only`、`--under <子目录>`（相对扫描根，可多次）和 `--retry-failed <执行日志.csv>`（只重跑该日志里失败且非「目标已存在」的条目），推荐先 `--under` 单个剧集试点、确认后可 `undo --openlist` 还原，再全量。
- OpenList/夸克有瞬时错误（`inner error`、`failed to get dst dir: object not found`、`illegal text`）：`execute_openlist` 已对这类错误自动重试 3 次并清掉目录缓存重试 mkdir。
- Windows 不能保存末尾带空格的目录名，快照里会丢失云盘目录名末尾的空格导致 `failed to get src object: object not found`；用 OpenList `/api/fs/rename` 把云端目录名去空格后再 `--retry-failed` 即可。
- WebDAV `MOVE` 在 OpenList 里会先给源做备份（对夸克退化成下载再上传），大文件不可用；WebDAV `PUT` 偶发 0 字节；→ 所以只走 API。
- API `/api/fs/put` 上传后文件异步出现（1–2s），CLI 已做轮询。
- 夸克测试目录（如 `/夸克网盘/_ms_cli_t`）已清理；测完要删测试残留。

## 分类归档（`categorize`）

整理后的片名目录都在根目录下；`mscli --state ... categorize [--only 条目] [--yes]` 会按原目录分类把它们移入 `电影/电视剧/动漫/综艺/电视节目/其他`：
- 分类优先取原扫描目录（动漫目录里的动画电影仍归动漫）；原属电视剧目录但 `kind == movie` 的归电影。
- 同名跨类型（例：`爱情公寓 (2009)` 电视剧 + `爱情公寓 (2018)` 电影）按**最早年份那条的类型**归类，建 `<类型>/<片名> Collection/`，主类型直接放里面，其他类型放 `Collection/<类型>/` 子目录。
- 归档前用 OpenList API 核对目标冲突；若目标已存在但为空目录可手动把文件挪进去。旧分类目录里未识别/重名的残留不动。
- **自动清理空目录**：`apply` 与 `categorize` 全部成功后会自动清理完全空的目录（本地 `cleanup.remove_empty_folders`；OpenList `clean_empty_openlist`，一级分类目录受保护），`--no-clean-empty` 可关闭。手动清理用 `mscli --state ... clean-empty [目录] [--openlist ... --map ...]`，只删完全空目录，带文件的目录不动。
- **GUI 同步**：主窗口新增「按类型分类（电影/电视剧/动漫…）」复选框（配置项 `categorize_by_type`，默认开），`_build_plan` 调用 `categorize.apply_to_plan`，预览列显示分类/合集路径；GUI 原有的整理后自动清理空壳逻辑保留。

## 已知行为与限制

- MediaShelf 重复整理是**幂等**的：目录已按模板整理过时 `plan` 输出 0 条（例如 `N:\综艺`）。
- 多版本撞名（4K/1080P 等）：`--no-probe` 时缺分辨率字段，「简洁」模板会把不同版本算成同名，后者被标记「目标重名」跳过。
- 未识别（无匹配）记录走回退命名：用原文件名/目录名 + 季集号，可能产生不理想的名字（如 `01 (2011)/Season 01/01.S01E01.mp4`），对影视整理前应先评估或过滤，避免把垃圾名字搬进库。
- `N:\` 网络盘根目录 `iterdir` 单次调用可能阻塞 20–40s，心跳日志只能显示已用时、目录计数暂时不动，这是正常的。
- `identify` 默认 `--delay 0.65`，同剧只搜一次（按「类型+查询词+年份」缓存）；`--retry` 只重跑非已匹配记录。
- GUI 与 CLI 共用配置、命名模板和执行日志目录；GUI 已同步分类归档勾选与整理后空目录清理。