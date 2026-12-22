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
        client = object.__new__(Emby)
        client.rules = rules
        client.auto = True
        client.call = Mock()
        for items, msg in [([], "0 项"), ([{}, {}], "重复入库"), ([dict(Path="x")], "不一致")]:
            client.call.return_value = dict(Items=items)
            with self.assertRaisesRegex(EmbyError, msg):
                Emby.resolve(client, path)
        client.call.return_value = dict(Items=[dict(Path=target, Id="123")])
        self.assertEqual(Emby.resolve(client, path), "123")


class SimpleConfig(unittest.TestCase):
    def test_roots(self):
        import tempfile
        from core import media_roots, identify
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve()
            folder = parent / '国漫'
            folder.mkdir()
            roots = media_roots(f"{folder}#电视剧\n{parent}")
            self.assertEqual(list(roots), [parent,folder])
            self.assertEqual(roots[folder], "电视剧")
            with self.assertRaises(ValueError):
                media_roots(f"{folder}#电影\n{folder}#电视剧")
            path = folder / "第1集.mkv"
            mapping = {str(path):dict(id=12,season=1,episode=1)}
            self.assertEqual(identify(path,folder,True,mapping,"电视剧")[-1],"tv/12/season/1/episode/1")
            path.with_suffix(".nfo").write_text("<movie><tmdbid>12</tmdbid></movie>")
            with self.assertRaisesRegex(ValueError,"冲突"):
                identify(path,folder,False,{},"电视剧")
            self.assertEqual(identify(path,folder,False,{},"电影")[-1],"movie/12")

    def test_auto(self):
        path = "/downloads/Media/电视剧/国漫/沧元图 (2023)/Season 1/S01E47.mp4"
        target = path.replace("/downloads","/share/Downloads")
        c = object.__new__(Emby)
        c.rules, c.locations, c.auto = "", None, True
        c.call = Mock(side_effect=[dict(Items=[]),[dict(Locations=["/share/Downloads/Media/电视剧"])],
                                   dict(Items=[dict(Path=target,Id="45")])])
        self.assertEqual(c.resolve(path),"45")
        self.assertEqual(c.target,target)
        c.locations.append("/other/电视剧")
        c.call = Mock(return_value=dict(Items=[]))
        with self.assertRaisesRegex(EmbyError,"2 个候选"):
            c.resolve(path)
        c.rules = "/downloads/Media => /manual"
        with self.assertRaisesRegex(EmbyError,"匹配 0"):
            c.resolve(path)
        self.assertEqual(c.call.call_count,2)
