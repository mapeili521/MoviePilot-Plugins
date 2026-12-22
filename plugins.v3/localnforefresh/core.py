"""Local sidecar inspection and conservative XML updates."""
import hashlib
import os
import re
import tempfile
from pathlib import Path

from lxml import etree


def digest(data):
    return hashlib.sha256(data).hexdigest()


def parse(data):
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True,
                             remove_blank_text=False, strip_cdata=False)
    root = etree.fromstring(data, parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("跳过包含 DTD 的 NFO")
    return root


def missing(text):
    return not text.strip() or bool(re.fullmatch(
        r"(?:第\s*[\d零〇一二两三四五六七八九十百]+\s*[集话話]|(?:episode|ep)\.?\s*\d+|暂无简介[。.]?|暂无剧情简介[。.]?)",
        text.strip(), re.I))


def chinese(text):
    return bool(re.search(r"[\u3400-\u9fff]", text)) and not re.search(r"[\u3040-\u30ff\uac00-\ud7af]", text)


def placeholder(text, pattern):
    return missing(text) or bool(pattern and pattern.fullmatch(text.strip()))


def priority(path, state, now, days, cycle):
    entry = state.get(path, {})
    due = entry.get("due", 0)
    if due and entry.get("delay"):
        due = min(due, due - entry["delay"] + cycle)
    modified = 0
    if days:
        try:
            modified = os.stat(path).st_mtime
        except OSError:
            pass
    recent = days and modified >= now - days * 86400
    return due > now, 0 if recent else 1, due, -modified, path


def update(root, remote, modes, pattern=None, protect=False):
    changes = {}
    for field, value in remote.items():
        mode = modes[field]
        nodes = root.findall(field)
        if len(nodes) > 1 or (nodes and len(nodes[0])):
            raise ValueError("字段结构不明确：" + field)
        old = (nodes[0].text or "") if nodes else ""
        value = (value or "").strip()
        if mode == "保留" or placeholder(value, pattern) or value == old:
            continue
        if mode == "只补空缺" and old.strip():
            continue
        empty = placeholder(old, pattern)
        if mode == "修复占位" and not empty:
            continue
        if mode in ("仅中文覆盖", "优先中文") and not chinese(value):
            continue
        if mode == "优先中文" and not empty and chinese(old):
            continue
        if field == "plot" and protect and not empty and len(value) < len(old.strip()):
            continue
        node = nodes[0] if nodes else etree.SubElement(root, field)
        node.text = value
        changes[field] = [old, value]
    return changes


def atomic(path, data, expected):
    if path.is_symlink():
        raise ValueError("跳过符号链接")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            if expected is None:
                os.chmod(temp, 0o644)
                os.link(temp, path)
            else:
                os.chmod(temp, path.stat().st_mode & 0o777)
                if path.read_bytes() != expected:
                    raise ValueError("文件已变化，跳过")
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def identity(root):
    ids = {n.text.strip() for n in root.findall("uniqueid")
           if n.get("type", "").lower() == "tmdb" and n.text}
    ids.update(n.text.strip() for n in root.findall("tmdbid") if n.text)
    if len(ids) > 1:
        raise ValueError("TMDB ID 冲突")
    return next(iter(ids), "")


def media_roots(value):
    roots = {}
    for line in (value or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        name, _, kind = raw.rpartition("#")
        if kind not in ("电影", "电视剧") or not name or Path(raw).is_dir():
            name, kind = raw, ""
        path = Path(name.strip())
        if not path.is_absolute() or not path.is_dir():
            raise ValueError(f"媒体目录不存在或不是绝对路径：{path}")
        path = path.resolve()
        if path in roots and roots[path] != kind:
            raise ValueError(f"同一目录指定了不同媒体类型：{path}")
        roots[path] = kind
    if not roots:
        raise ValueError("请填写媒体目录")
    return dict(sorted(roots.items(), key=lambda item: len(item[0].parts)))


def identify(media, folder, create, mappings, forced=""):
    match = re.search(r"(?i)(?<![a-z0-9])S(\d{1,3})E(\d{1,4})(?!\d)", media.stem)
    nfo = media.with_suffix(".nfo")
    if forced == "电影":
        match = None
    if forced != "电视剧" and not match and (media.parent / "movie.nfo").exists():
        sibling = media.parent / "movie.nfo"
        if sibling != nfo and nfo.exists():
            raise ValueError("存在多个候选 NFO")
        if len([p for p in media.parent.iterdir() if p.suffix.lower() in EXT]) != 1:
            raise ValueError("多部媒体共用 movie.nfo")
        nfo = sibling
    if nfo.is_symlink():
        raise ValueError("跳过符号链接")
    original = nfo.read_bytes() if nfo.exists() else None
    if original is None and not create:
        raise ValueError("缺少 NFO")
    root = parse(original) if original is not None else etree.Element("episodedetails" if match or forced == "电视剧" else "movie")
    expected = {"电影": "movie", "电视剧": "episodedetails"}.get(forced)
    if expected and root.tag != expected:
        raise ValueError("指定类型与已有 NFO 冲突，跳过")
    override = mappings.get(str(media), {})
    if root.tag == "movie":
        if match:
            raise ValueError("电影与分集身份冲突")
        kind = "movie"
        tmdb = identity(root)
    elif root.tag == "episodedetails":
        if match and re.search(r"(?i)^(?:[ ._-]*E\d+|\s*-\s*\d+)", media.stem[match.end():]) and not override:
            raise ValueError("多集文件需指定映射")
        season = root.findtext("season")
        episode = root.findtext("episode")
        if match:
            if not override and ((season and int(season) != int(match[1])) or
                                 (episode and int(episode) != int(match[2]))):
                raise ValueError("文件名与 NFO 季集号冲突")
            season, episode = match.groups()
        if override.get("season", season) is None or override.get("episode", episode) is None:
            raise ValueError("缺少季集号，请核对文件名或手动映射")
        season = int(override.get("season", season))
        episode = int(override.get("episode", episode))
        if season < 0 or episode < 1:
            raise ValueError("季集号无效")
        kind = f"tv/{{id}}/season/{season}/episode/{episode}"
        tmdb = ""
        for parent in media.parents:
            show = parent / "tvshow.nfo"
            if show.is_file() and not show.is_symlink():
                tmdb = identity(parse(show.read_bytes()))
                break
            if parent == folder:
                break
        if original is None:
            etree.SubElement(root, "season").text = str(season)
            etree.SubElement(root, "episode").text = str(episode)
    else:
        raise ValueError("不支持的 NFO 类型")
    tmdb = str(override.get("id", tmdb))
    if not tmdb.isdecimal():
        raise ValueError("缺少可靠的电影或剧集 TMDB ID")
    if original is None and kind == "movie":
        etree.SubElement(root, "uniqueid", type="tmdb").text = tmdb
    endpoint = f"movie/{tmdb}" if kind == "movie" else kind.format(id=tmdb)
    return nfo, original, root, endpoint


EXT = {".strm", ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".iso", ".wmv", ".m4v"}


def scan_counts(pending, action, value):
    """priority sorts due files first, so the plan always consumes a prefix."""
    raw = "" if value is None else str(value).strip()
    if not raw:
        return len(pending), len(pending)
    if not raw.isdecimal() or int(raw) < 1:
        raise ValueError("每轮最多检查文件数请填写正整数或留空")
    eligible = len(pending)
    if action == "定时复查":
        eligible = sum(not entry[0] for entry in pending)
    return eligible, min(eligible, int(raw))


class Rotation:
    """Keep successful paths and a separate single retry pass."""
    def __init__(self, pending, saved, limit, partial=False):
        self.paths = [item[-1] for item in pending]
        live = set(self.paths)
        self.records = {k:v for k,v in saved.items() if partial or k in live}
        fresh = [k for k in self.paths if k not in self.records]
        retries = [k for k in self.paths if self.records.get(k) == "retry"]
        if not fresh and not retries and not partial:
            self.records.clear()
            fresh = self.paths
        self.limit = limit
        self.work = (fresh + retries)[:limit]

    def mark(self, key, failed):
        self.records[key] = ("failed" if key in self.records else "retry") if failed else "ok"

    def report(self):
        from collections import Counter
        counts = Counter(self.records.get(k) for k in self.paths)
        total = len(self.paths)
        done = total - counts[None]
        left = total - done + counts["retry"]
        rounds = (left + self.limit - 1) // self.limit
        return (f"全库已查 {done}/{total}（{done/max(total,1):.1%}），剩余未查 {total-done}，"
                f"待重试 {counts['retry']}，重试失败 {counts['failed']}，预计剩余 {rounds} 轮")


class MediaFilter:
    system = {".@__thumb", "@recycle", "@recently-snapshot", "@eadir",
              "#recycle", ".appledouble", "lost+found"}

    def __init__(self, cfg):
        self.enabled = cfg.get("filter_system", True)
        self.names = set()
        self.paths = set()
        if cfg.get("filter_extra", True):
            self.names.update(("sample", "extras", "trailers"))
        for raw in (cfg.get("exclude_dirs") or "").splitlines():
            name = raw.strip()
            if not name:
                continue
            p = Path(name)
            if ".." in p.parts or str(p) in (".", "/"):
                raise ValueError("排除目录请填目录名或绝对路径")
            if p.is_absolute():
                self.paths.add(p)
            elif len(p.parts) == 1:
                self.names.add(p.name.casefold())
            else:
                raise ValueError("多级排除目录请填绝对路径")

    def builtin(self, p):
        return self.enabled and any(s.casefold() in self.system or
            s.casefold().startswith((".trash", "._")) for s in p.parts)

    def directory(self, p):
        return (self.builtin(p) or any(s.casefold() in self.names for s in p.parts)
                or any(p.is_relative_to(base) for base in self.paths))

    def blocked(self, p):
        return self.directory(p.parent) or (self.enabled and p.name.startswith("._"))
