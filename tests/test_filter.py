import sys
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v3/localnforefresh"))
from core import MediaFilter
from emby import Emby, EmbyError, mapped_path


class FilterTests(unittest.TestCase):
    def test_directories(self):
        f = MediaFilter({})
        for name in [".@__thumb", "@Recycle", "@Recently-Snapshot", "@eaDir", "#recycle",
                     ".AppleDouble", ".Trash-1000", "lost+found", "Sample", "extras", "trailers"]:
            self.assertTrue(f.blocked(Path("/media") / name / "video.mp4"))
        self.assertTrue(f.blocked(Path("/media/._video.mkv")))
        self.assertFalse(f.blocked(Path("/media/Sample Show/sample.mkv")))
        self.assertFalse(MediaFilter(dict(filter_extra=False)).blocked(Path("/media/extras/x.mp4")))

    def test_custom(self):
        f = MediaFilter(dict(exclude_dirs="花絮\n/media/临时"))
        self.assertTrue(f.blocked(Path("/a/花絮/x.mp4")))
        self.assertTrue(f.blocked(Path("/media/临时/1/x.mp4")))
        self.assertFalse(f.blocked(Path("/media/临时2/x.mp4")))

    def test_mapping(self):
        rules = "/downloads/Media => /share/Downloads/Media"
        path = "/downloads/Media/电视剧/国漫/沧元图 (2023)/Season 1/S01E47.mp4"
        target = mapped_path(path, rules)
        self.assertEqual(target, path.replace("/downloads", "/share/Downloads"))
        client = Mock(rules=rules)
        for items, msg in [([], "0 项"), ([{}, {}], "重复入库"), ([dict(Path="x")], "不一致")]:
            client.call.return_value = dict(Items=items)
            with self.assertRaisesRegex(EmbyError, msg):
                Emby.resolve(client, path)
        client.call.return_value = dict(Items=[dict(Path=target, Id="123")])
        self.assertEqual(Emby.resolve(client, path), "123")
