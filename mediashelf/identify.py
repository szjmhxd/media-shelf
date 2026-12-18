"""联网识别核心逻辑（不依赖 Qt，供 CLI 与测试复用）。

匹配规则与图形界面 ``ui/workers.py`` 的 ``IdentifyWorker`` 保持一致：
目录聚类判定电影/剧集 → 取查询词 → TMDB 搜索 → 相似度 + 年份打分 → 定级。
"""

from __future__ import annotations

import difflib
import re
import time
from pathlib import Path

from . import naming


# ------------------------------------------------------------------ 目录 → 类型/季/集
def classify_media(files: list[Path]) -> dict[str, dict]:
    """按目录聚类判断电影还是剧集，并解出季/集。

    判定规则偏保守：同一个目录里出现 >=2 个不同集号才算剧集。
    """
    groups: dict[Path, list[Path]] = {}
    for file in files:
        groups.setdefault(file.parent, []).append(file)

    out: dict[str, dict] = {}
    for parent, items in groups.items():
        parsed: list[tuple[Path, tuple[int, int]]] = []
        for file in items:
            hit = naming.parse_episode(file.name)
            if hit:
                parsed.append((file, hit))
        distinct = {episode for _file, (_season, episode) in parsed}
        is_tv = len(parsed) >= 2 and len(distinct) >= 2

        for file in items:
            hit = naming.parse_episode(file.name)
            season, episode = hit if hit else (0, 0)
            if is_tv and season == 0:
                season = naming.parse_season(parent.name, 1)
            out[str(file)] = {
                "kind": "tv" if is_tv else "movie",
                "season": season if is_tv else 0,
                "episode": episode if is_tv else 0,
            }
    return out


# ------------------------------------------------------------------ 相似度
def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (text or "").lower())


def _similar(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    score = difflib.SequenceMatcher(None, a, b).ratio()
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 4 and len(long) - len(short) >= 2 and short in long:
        score = max(score, 0.93)
    if long.startswith(short) and long[len(short) :].isdigit():
        score = min(score, 0.75)
    return score


# ------------------------------------------------------------------ 候选打分
def _window(query: str, results: list[dict]) -> list[dict]:
    """候选窗口用 TMDB 原始顺序，不要按相似度重排后再截断。"""
    top = max(
        max(_similar(query, item.get("cn", "")), _similar(query, item.get("original", "")))
        for item in results[:1]
    )
    return results[:1] if top >= 0.92 else results[:3]


def _pick(
    client, candidates: list[dict], queries: list[str], year: str, is_tv: bool
) -> tuple[dict | None, float, bool]:
    best: dict | None = None
    best_score = 0.0
    best_weighted = -1.0
    best_year_ok = False
    for candidate in candidates:
        try:
            if is_tv:
                full = client.tv_details(candidate["id"])
            else:
                full = client.details(candidate["id"])
        except Exception:  # noqa: BLE001 - 单个候选失败不影响其余
            full = dict(candidate)
        cn = full.get("cn") or candidate.get("cn", "")
        en = full.get("en") or candidate.get("en", "") or full.get("original", "")
        original = full.get("original") or candidate.get("original", "")
        score = max(
            max(_similar(word, cn), _similar(word, en), _similar(word, original))
            for word in queries
        )
        got = str(full.get("year") or candidate.get("year") or "")
        year_ok = bool(year) and got == year
        year_penalty = -0.2 if (year and got and not year_ok) else 0.0
        weighted = score + (0.3 if year_ok else 0.0) + year_penalty
        if weighted > best_weighted:
            best, best_score, best_weighted, best_year_ok = full, score, weighted, year_ok
    return best, best_score, best_year_ok


def _decide(
    best: dict | None, score: float, year_ok: bool, year: str, is_tv: bool = False
) -> str:
    if best is None or score < 0.7:
        return "无匹配"
    if score >= 0.9 or (year_ok and score >= 0.85):
        status = "已匹配"
    else:
        status = "需人工确认"
    if not is_tv and year and best.get("year") and str(best["year"]) != year:
        status = "需人工确认"
    return status


def _match_variety_episode(client, show_id, season_hint, variety: dict):
    """综艺正片在 TMDB 集表里定位这一集 → (season, episode, ep_title)。"""
    qi, part = variety.get("qi") or 0, variety.get("part") or ""
    air = variety.get("air_date") or ""

    def season_eps(s: int) -> list[dict]:
        try:
            return client.season_details(show_id, s)
        except Exception:  # noqa: BLE001
            return []

    seasons: list[int] = []
    if season_hint:
        seasons.append(int(season_hint))
    try:
        full = client.tv_details(show_id)
        for s in full.get("seasons") or []:
            n = int(s.get("number") or s.get("season_number") or s.get("season") or 0)
            if n > 0 and n not in seasons:
                seasons.append(n)
    except Exception:  # noqa: BLE001
        pass

    token = f"第{qi}期{part}" if qi else ""
    expected = naming.variety_expected_episode(qi, part) if qi else 0
    loose: list[tuple[int, dict]] = []

    for s in seasons:
        eps = season_eps(s)
        if not eps:
            continue
        if air:
            hits = [e for e in eps if (e.get("air_date") or "") == air]
            if len(hits) == 1:
                e = hits[0]
                return s, int(e["number"]), e.get("title") or ""
            if len(hits) > 1 and part:
                for e in hits:
                    if part in (e.get("title") or ""):
                        return s, int(e["number"]), e.get("title") or ""
            loose += [(s, e) for e in hits]
        if token:
            hits = [e for e in eps if token in (e.get("title") or "")]
            if len(hits) == 1:
                e = hits[0]
                return s, int(e["number"]), e.get("title") or ""
        if expected:
            for e in eps:
                if int(e.get("number") or 0) == expected:
                    loose.append((s, e))
                    break

    if len(loose) == 1:
        s, e = loose[0]
        return s, int(e["number"]), e.get("title") or ""
    if len(loose) > 1 and part:
        for s, e in loose:
            if part in (e.get("title") or ""):
                return s, int(e["number"]), e.get("title") or ""
    return None


def _apply(record: dict, meta: dict, status: str) -> None:
    if meta.get("id"):
        record["meta"] = meta
    record["status"] = status
    if meta.get("query"):
        record["query"] = meta["query"]


def identify_one(client, record: dict, cache: dict | None = None) -> str:
    """识别单条记录并原地写回 meta / status / kind / season / episode，返回状态。

    cache 按 (类型, 查询词, 年份) 缓存搜索结果：同一部剧的几十集只搜一次，
    后续集数只补集标题，避免每条都重复打 TMDB。
    """
    is_tv = record.get("kind") in ("tv", "special", "variety")
    variety = naming.parse_variety(record.get("name") or record["path"]) if is_tv else {}
    if is_tv:
        query, year = naming.guess_series_query(record["path"])
    else:
        query, year = naming.guess_query(record["path"])
    if not query:
        _apply(record, {}, "无匹配：文件名里没有片名")
        return record["status"]

    def search_one(word: str) -> list[dict]:
        return client.search_tv(word) if is_tv else client.search(word, year)

    key = ("tv" if is_tv else "movie", query, year)
    cached = cache.get(key) if cache is not None else None
    if cached is not None:
        best = dict(cached[0]) if cached[0] is not None else None
        status = cached[1]
    else:
        variants: list[str] = []
        stripped = naming.strip_edition_suffix(query)
        if stripped and _norm(stripped) != _norm(query):
            variants.append(stripped)
        known = {_norm(query)} | {_norm(v) for v in variants}
        for word in naming.query_variants(record["path"], query):
            if _norm(word) not in known:
                known.add(_norm(word))
                variants.append(word)

        queries = [query]
        candidates: list[dict] = []
        results = search_one(query)
        if results:
            candidates = _window(query, results)
        best: dict | None = None
        score, year_ok = 0.0, False
        if candidates:
            best, score, year_ok = _pick(client, candidates, queries, year, is_tv)
        status = _decide(best, score, year_ok, year, is_tv)

        if status != "已匹配":
            for word in variants:
                found = search_one(word)
                if not found:
                    continue
                queries.append(word)
                seen = {item.get("id") for item in candidates}
                candidates += [it for it in _window(word, found) if it.get("id") not in seen]
                best, score, year_ok = _pick(client, candidates, queries, year, is_tv)
                status = _decide(best, score, year_ok, year, is_tv)
                if status == "已匹配":
                    break

        if cache is not None:
            cache[key] = (dict(best) if best is not None else None, status)

    if best is None or status == "无匹配":
        _apply(record, {"query": query}, "无匹配")
        return record["status"]
    best = dict(best)
    if not best.get("overview") and hasattr(client, "enrich"):
        try:
            best = client.enrich(best)
        except Exception:  # noqa: BLE001
            pass

    if is_tv and variety.get("special"):
        record["kind"] = "special"
        record["season"] = 0
        record["episode"] = 0
        record["ep_title"] = naming.clean_special_title(
            variety.get("title") or "", str(best.get("cn") or "")
        )
    elif is_tv and variety.get("qi"):
        hit = _match_variety_episode(client, best.get("id"), record.get("season"), variety)
        if hit:
            record["season"], record["episode"] = hit[0], hit[1]
            best = dict(best)
            best["ep_title"] = hit[2]
        else:
            status = "需人工确认"

    if is_tv and record.get("season") and record.get("episode"):
        try:
            episodes = client.season_details(best["id"], int(record["season"]))
            want = int(record["episode"])
            for item in episodes:
                if item.get("number") == want:
                    best = dict(best)
                    best["ep_title"] = item.get("title") or ""
                    break
        except Exception:  # noqa: BLE001
            pass

    _apply(record, best, status)
    return status


def reason(exc: Exception) -> str:
    text = f"{type(exc).__name__} {exc}"
    low = text.lower()
    if "429" in text:
        return "被限流，稍后再试"
    if "timeout" in low or "timed out" in low or "connection" in low or "网络" in text:
        return "网络错误"
    if "401" in text or "unauthorized" in low or "api key" in low:
        return "Key 无效"
    return "识别出错"


def run_identify(
    client,
    records: list[dict],
    *,
    delay: float = 0.65,
    limit: int = 0,
    retry_statuses: set[str] | None = None,
    on_record=None,
    should_stop=None,
) -> dict[str, int]:
    """批量识别。返回各状态计数。retry_statuses 为空时处理所有待识别记录。"""
    stats: dict[str, int] = {}
    done = 0
    search_cache: dict = {}
    for record in records:
        if should_stop is not None and should_stop():
            break
        if not record.get("checked", True):
            continue
        current = record.get("status") or ""
        if retry_statuses is not None and current not in retry_statuses:
            continue
        if limit and done >= limit:
            break
        if delay:
            time.sleep(delay)
        try:
            status = identify_one(client, record, search_cache)
        except Exception as exc:  # noqa: BLE001 - 单条失败不中断整批
            status = reason(exc)
            record["status"] = status
        stats[status] = stats.get(status, 0) + 1
        done += 1
        if on_record is not None:
            on_record(record, status, done)
    return stats