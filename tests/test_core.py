import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v3/localnforefresh"))
from core import atomic, identify, update


class EpisodeRefresh(unittest.TestCase):
    def test_field_merge_and_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "tvshow.nfo").write_text("<tvshow><tmdbid>100</tmdbid></tvshow>")
            media = folder / "示例.S01E19.strm"
            sidecar = media.with_suffix(".nfo")
            sidecar.write_text("<episodedetails><title>第19集</title><plot>旧简介</plot>"
                               "<rating>8</rating></episodedetails>")
            path, original, root, endpoint = identify(media, folder, False, {})
            self.assertEqual(endpoint, "tv/100/season/1/episode/19")
            remote = {"title":"归途", "plot":""}
            modes = {"title":"修复占位", "plot":"跟随覆盖"}
            self.assertEqual(update(root, remote, modes), {"title":["第19集","归途"]})
            self.assertEqual(root.findtext("plot"), "旧简介")
            self.assertEqual(root.findtext("rating"), "8")
            self.assertEqual(update(root, remote, modes), {})
            path.write_bytes(b"external edit")
            with self.assertRaises(ValueError):
                atomic(path, b"replacement", original)
            self.assertEqual(path.read_bytes(), b"external edit")

    def test_language_and_quality(self):
        import re
        from core import parse
        modes = {"title":"优先中文", "plot":"仅中文覆盖"}
        root = parse("<movie><title>Old</title><plot>已有详细剧情介绍</plot></movie>".encode())
        self.assertEqual(update(root, {"title":"归来","plot":"简介"}, modes, protect=True),
                         {"title":["Old","归来"]})
        self.assertFalse(update(root, {"title":"新标题","plot":"English"}, modes))
        modes["title"] = "仅中文覆盖"
        self.assertFalse(update(root, {"title":"私の旅"}, modes))
        self.assertTrue(update(root, {"title":"新标题"}, modes))
        pattern = re.compile("待定|新标题")
        modes["title"] = "修复占位"
        self.assertFalse(update(root, {"title":"待定"}, modes, pattern))
        self.assertTrue(update(root, {"title":"正式标题"}, modes, pattern))

    def test_priority_and_cycle(self):
        from core import priority
        with tempfile.TemporaryDirectory() as directory:
            recent = Path(directory) / "new"
            recent.touch()
            now = recent.stat().st_mtime
            old = Path(directory) / "old"
            old.touch()
            import os
            os.utime(old, (now-864000, now-864000))
            self.assertLess(priority(recent, {}, now, 7, 86400), priority(old, {}, now, 7, 86400))
            state = {recent: {"due":now+86400, "delay":604800}}
            self.assertFalse(priority(recent, state, now, 7, 86400)[0])
            self.assertTrue(priority(recent, state, now, 7, 604800)[0])


class EmbyTests(unittest.TestCase):
    def test_mapping(self):
        from emby import mapped_path, EmbyError
        rules = "/media => /video\n/media/tv => /shows"
        self.assertEqual(mapped_path("/media/tv/A.strm", rules), "/shows/A.strm")
        self.assertEqual(mapped_path("/media2/A.strm", rules), "/media2/A.strm")
        with self.assertRaises(EmbyError):
            mapped_path("/media/A", "/media => /a\n/media => /b")

    def test_refresh(self):
        from emby import Emby, EmbyError
        from types import SimpleNamespace
        calls = []
        payload = {"Items":[{"Path":"/tv/A.mkv","Id":"42"}]}
        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return SimpleNamespace(status_code=200, json=lambda: payload)
        client = Emby({"emby_url":"http://server:8096","emby_key":"sample"}, request)
        client.refresh(client.resolve("/tv/A.mkv"))
        self.assertEqual(calls[-1][1], "http://server:8096/emby/Items/42/Refresh")
        self.assertEqual(calls[-1][2]["params"]["Recursive"], "false")
        with self.assertRaises(EmbyError):
            client.resolve("/other/A.mkv")
        payload["TotalRecordCount"] = 2
        with self.assertRaises(EmbyError):
            client.resolve("/tv/A.mkv")


class ScanLimits(unittest.TestCase):
    def test_full_library_and_explicit_limits(self):
        from core import scan_counts
        pending = [(False,)] * 1200 + [(True,)] * 300
        for action in ("定时复查", "立即写入", "仅预览"):
            for value in (None, "", "  "):
                self.assertEqual(scan_counts(pending, action, value), (1500, 1500))
        self.assertEqual(scan_counts(pending, "定时复查", 100), (1200, 100))
        self.assertEqual(scan_counts(pending, "立即写入", "1350"), (1500, 1350))
        self.assertEqual(scan_counts([], "定时复查", ""), (0, 0))
        for invalid in (0, -1, "abc", "1.5"):
            with self.assertRaises(ValueError):
                scan_counts(pending, "定时复查", invalid)


class RotationTests(unittest.TestCase):
    def test_continue(self):
        from core import Rotation
        items = [(i,) for i in range(10000)]
        saved = {}
        for i in range(20):
            r = Rotation(items, saved, 500)
            self.assertEqual(r.work, list(range(i*500,(i+1)*500)))
            for key in r.work:
                r.mark(key, False)
            saved = r.records
        self.assertIn("100.0%",r.report())
        self.assertEqual(Rotation(items,saved,500).work,list(range(500)))

    def test_retry(self):
        from core import Rotation
        items = [('a',),('b',)]
        r = Rotation(items, {}, 2)
        r.mark('a', True)
        r.mark('b', False)
        r = Rotation(items+[('c',)],r.records,2)
        self.assertEqual(r.work,['c','a'])
        r.mark('a',True)
        r.mark('c',False)
        self.assertIn("重试失败 1",r.report())
        self.assertEqual(Rotation(items,r.records,2,True).work,[])
