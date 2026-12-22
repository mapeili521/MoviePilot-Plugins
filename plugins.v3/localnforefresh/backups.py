"""Retention for complete LocalNfoRefresh journals only."""
import json
import re
import time
from pathlib import Path

ID = re.compile("[0-9a-f]{32}")


def location(default, custom, instance):
    if not custom.strip():
        root = Path(default) / "backups"
    else:
        parent = Path(custom.strip())
        if not parent.is_absolute() or not parent.is_dir():
            raise ValueError("自定义备份父目录须已挂载且为绝对路径")
        root = parent.resolve() / ("LocalNfoRefresh-" + instance)
    if root.is_symlink():
        raise ValueError("备份目录不可为符号链接")
    return root


def limits(cfg):
    values = tuple(int(cfg.get(k, v)) for k, v in
                   (("keep_days", 7), ("keep_batches", 10), ("keep_mb", 500)))
    if min(values) < 1:
        raise ValueError("备份天数、批次和容量须为正整数")
    return values


def records(folder):
    if not ID.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
        return None
    files = set(folder.iterdir())
    if not files or any(f.is_symlink() or not f.is_file() or not ID.fullmatch(f.stem) for f in files):
        return None
    expected = set()
    for f in files:
        if f.suffix != ".json":
            continue
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
            if (set(item) != {"path", "after", "existed"} or type(item["existed"]) is not bool
                    or not Path(item["path"]).is_absolute() or Path(item["path"]).suffix != ".nfo"
                    or not re.fullmatch("[0-9a-f]{64}", item["after"])):
                return None
        except (ValueError, TypeError, KeyError):
            return None
        expected.add(f)
        if item["existed"]:
            expected.add(f.with_suffix(".bak"))
    return files if files == expected else None


def inventory(root):
    batches = []
    skipped = 0
    if root.is_symlink():
        raise ValueError("备份目录不可为符号链接")
    if root.exists():
        for folder in root.iterdir():
            files = records(folder)
            if files:
                batches.append((folder.stat().st_mtime, folder, sum(f.stat().st_size for f in files)))
            else:
                skipped += 1
    return sorted(batches), skipped


def maintain(root, cfg, last, clean):
    batches, skipped = inventory(root)
    total = sum(b[2] for b in batches)
    count = len(batches)
    removed = 0
    if clean and batches:
        days, maximum, mb = limits(cfg)
        cutoff = time.time() - days * 86400
        protected = batches[-1][1]
        for stamp, folder, size in batches:
            if folder == protected or folder.name == last:
                continue
            if stamp >= cutoff and count <= maximum and total <= mb * 1024**2:
                break
            files = records(folder)
            if not files or folder.stat().st_mtime != stamp:
                continue
            for file in files:
                file.unlink()
            folder.rmdir()
            total -= size
            count -= 1
            removed += 1
    return f"有效备份 {count} 批，{total / 1024**2:.2f} MiB，清理 {removed} 批，跳过未知或不完整项 {skipped} 个"
