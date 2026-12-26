from datetime import datetime, timezone, timedelta
from pathlib import Path

MODES = ["有更新或异常时", "仅有更新时", "仅异常时", "每次执行"]


def brief(value):
    return " ".join(str(value).split())[:50] or "空"


class Notice:
    def __init__(self, action):
        self.action = action
        self.start = datetime.now(timezone(timedelta(hours=8)))
        self.changes = []
        self.errors = []
        self.summary = ""
        self.emby = ""
        self.backup = ""
        self.stopped = False

    def render(self, cfg, elapsed, result):
        mode = cfg.get("notify_mode") or MODES[0]
        updated = bool(self.changes)
        failed = bool(self.errors or self.stopped)
        if self.action == "测试通知":
            return result
        preview = self.action in ("仅预览", "强制全库预览", "只读核查缺失简介") or (self.action == "定时复查" and not cfg.get("write"))
        if not cfg.get("notify") or not (preview and cfg.get("preview_notice", True) or {
            MODES[0]: updated or failed, MODES[1]: updated,
            MODES[2]: failed, MODES[3]: True
        }.get(mode, updated or failed)):
            return ""
        try:
            limit = max(1, min(30, int(cfg.get("notify_limit", 10))))
        except (ValueError, TypeError):
            limit = 10
        status = "中止" if self.stopped else "有异常" if failed else "结束"
        lines = [f"🎬 {self.action} · {status}", f"📅 {self.start:%Y-%m-%d %H:%M:%S} 北京时间",
                 f"⏱ 耗时 {int(elapsed)//60} 分 {int(elapsed)%60} 秒"]
        if self.summary:
            lines.extend(["", "📊 " + self.summary.replace("，", "\n")])
            titles = sum("title" in fields for _, fields in self.changes)
            plots = sum("plot" in fields for _, fields in self.changes)
            lines.append(f"标题更新 {titles} · 简介更新 {plots}")
        elif not failed:
            lines.append(result.split(" · ")[-1] if self.backup else result)
        if self.emby and cfg.get("notify_emby", True) and self.summary:
            lines.append("📺 " + self.emby)
        if self.backup and cfg.get("notify_backup", True) and self.summary:
            lines.append("💾 " + self.backup)
        if failed:
            lines.append(f"⚠️ 异常记录 {len(self.errors)} 条")
            lines.extend(self.errors[:min(5, limit)])
        if self.changes and cfg.get("notify_details", True):
            lines.append("📝 写入明细")
            for key, fields in self.changes[:limit]:
                lines.append("✅ " + brief(Path(key).stem))
                if "title" in fields:
                    old, new = fields["title"]
                    lines.append(f"标题 {brief(old)} → {brief(new)}" if cfg.get("notify_compare", True) else "标题已更新")
                if "plot" in fields:
                    lines.append("简介已更新")
            if len(self.changes) > limit:
                lines.append(f"另有 {len(self.changes)-limit} 项，请查看详情")
        body = "\n".join(lines)
        if len(body) > 1800:
            return body[:1750] + "\n…更多内容请查看插件详情"
        return body
