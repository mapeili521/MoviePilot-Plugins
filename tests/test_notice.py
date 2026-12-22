import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v3/localnforefresh"))
from notice import Notice, MODES


class NotificationTests(unittest.TestCase):
    def test_modes(self):
        for updated, failed, expected in [
            (False, False, [False, False, False, True]),
            (True, False, [True, True, False, True]),
            (False, True, [True, False, True, True]),
            (True, True, [True]*4)
        ]:
            n = Notice("正式写入")
            n.summary = "检查 1/1"
            if updated:
                n.changes.append(("A.mkv", {"plot":["", "新"]}))
            if failed:
                n.errors.append("HTTP 401")
            self.assertEqual([bool(n.render(dict(notify=True, notify_mode=m), 1, "")) for m in MODES], expected)
            self.assertFalse(n.render({}, 1, ""))

    def test_preview(self):
        n = Notice("仅预览")
        n.summary = "差异 1，写入成功 0"
        self.assertIn("差异 1", n.render(dict(notify=True), 5, ""))
        self.assertFalse(n.render(dict(notify=True, preview_notice=False), 5, ""))
        self.assertFalse(n.render({}, 5, ""))
        self.assertEqual(Notice("测试通知").render({}, 0, "test"), "test")

    def test_details(self):
        n = Notice("立即写入")
        n.summary = "检查 2/2"
        n.changes = [("/private/A.mkv", {"title":["旧","新"],"plot":["","剧情"]}),
                     ("B.strm", {"plot":["","剧情"]})]
        n.emby = "Emby 已提交 2 项"
        n.backup = "500 MiB"
        body = n.render(dict(notify=True, notify_limit=1), 156, "")
        for word in ["旧 → 新","2 分 36 秒","标题更新 1","简介更新 2","另有 1","Emby","500 MiB"]:
            self.assertIn(word, body)
        for word in ["/private","剧情","✅ B"]:
            self.assertNotIn(word, body)
        body = n.render(dict(notify=True, notify_compare=False, notify_emby=False, notify_backup=False), 1, "")
        for word in ["旧 → 新","Emby","500 MiB"]:
            self.assertNotIn(word, body)
