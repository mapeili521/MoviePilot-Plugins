"""Read-only TMDB overview checks, using one response per season and locale."""
from collections import Counter
from pathlib import Path
from .core import identify, placeholder

LANGS = ("zh-CN", "en-US", "zh-TW")


def overview(obj):
    if not isinstance(obj, dict) or "overview" not in obj:
        return "未知"
    val = obj["overview"]
    if val is None or isinstance(val, str) and not val.strip():
        return "空"
    return "有" if isinstance(val, str) else "未知"


def audit(candidates, roots, mappings, pattern, fetch, emit, active):
    cache = {}
    counts = Counter()
    for path, folder in candidates.items():
        if not active():
            emit("核查中断，以下为部分统计")
            break
        try:
            _, _, root, endpoint = identify(Path(path), folder, False, mappings, roots[folder])
        except (ValueError, TypeError, OSError, SyntaxError) as exc:
            counts["识别失败"] += 1
            emit(f"{path} 识别失败 {type(exc).__name__}")
            continue
        if not placeholder(root.findtext("plot") or "", pattern):
            continue
        route, _, number = endpoint.partition("/episode/")
        result = {}
        for lang in LANGS:
            if not active():
                emit("核查中断，以下为部分统计")
                return counts
            key = (route, lang)
            if key not in cache:
                try:
                    obj = fetch(route, lang)
                    if number:
                        cache[key] = {str(e["episode_number"]):overview(e)
                                      for e in obj.get("episodes") or [] if isinstance(e, dict)
                                      and "episode_number" in e and str(e.get("season_number")) == route.split("/")[-1]}
                    else:
                        cache[key] = {"":overview(obj)}
                except ValueError as exc:
                    emit(f"{route} {lang} 查询失败 {exc}")
                    cache[key] = {}
                    if getattr(exc, "stop", False):
                        emit("全局错误，核查中断，以下为部分统计")
                        counts["未核实"] += 1
                        return counts
            result[lang] = cache[key].get(number, "未知")
        status = ("有简介" if "有" in result.values() else
                  "未核实" if "未知" in result.values() else "三语均空")
        counts[status] += 1
        emit(f"{path} {endpoint} {status} " + " ".join(k+"="+v for k,v in result.items()))
    return counts
