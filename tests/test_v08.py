import sys
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
import tempfile
import json
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'plugins.v3'))
stubs = {key:MagicMock() for key in ("app.sdk.plugin","app.sdk.config","app.sdk.logging","app.sdk","apscheduler.triggers.cron","requests")}
stubs["app.sdk.plugin"]._PluginBase = object
with patch.dict(sys.modules, stubs):
    import localnforefresh as mod


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.p = mod.LocalNfoRefresh()
        self.data = {}
        self.p.save_data = self.data.__setitem__
        self.p.get_data = self.data.get
        self.p.get_data_path = lambda:self.root
        self.p.cfg = dict(roots=str(self.root)+"#电视剧",emby_sync=True)
        (self.root/"tvshow.nfo").write_text("<tvshow><tmdbid>123</tmdbid></tvshow>")
        self.media = self.root/"show.S01E01.mp4"
        self.media.touch()
        self.nfo = self.media.with_suffix(".nfo")
        self.nfo.write_text("<episodedetails><title>标题</title></episodedetails>")

    def test_audit(self):
        for number in (2,3):
            (self.root/f"show.S01E0{number}.mp4").touch()
            (self.root/f"show.S01E0{number}.nfo").write_bytes(self.nfo.read_bytes())
        self.p.lookup = MagicMock(return_value={"episodes":[dict(season_number=1,episode_number=1,overview=""),
                                                             dict(season_number=1,episode_number=2,overview="简介")]})
        before = self.nfo.read_bytes()
        self.p.run("只读核查缺失简介")
        self.assertEqual(self.p.lookup.call_count,3)
        self.assertIn("三语均空 1，有简介 1，未核实 1",self.data["report"][-1])
        self.assertEqual(set(self.data),{"report"})
        self.assertEqual(before,self.nfo.read_bytes())

    def test_refresh(self):
        client = object.__new__(mod.Emby)
        client.call = MagicMock()
        client.refresh("625381")
        self.assertEqual(client.call.call_args.kwargs["ImageRefreshMode"],"ValidationOnly")
        self.data["emby_queue"] = {str(self.media):dict(nfo=str(self.nfo),after=mod.digest(self.nfo.read_bytes()),item="")}
        with patch.object(mod,"Emby") as mock:
            instance = mock.return_value
            instance.resolve.return_value = "625381"
            instance.refresh.side_effect = mod.EmbyError("Emby HTTP 400 POST /Items/625381/Refresh")
            for _ in range(4):
                self.p.refresh_batch(self.p.cfg,[self.root],[],self.p.generation,mod.Notice("定时复查"))
            self.assertEqual(instance.refresh.call_count,3)
            instance.refresh.side_effect = None
            self.p.run("重试 Emby 刷新")
            self.assertFalse(self.data["emby_queue"])

    def test_smart(self):
        self.p.cfg.update(smart=True,rotate=True,limit="500")
        self.p.lookup = MagicMock(return_value={"title":"标题","plot":""})
        self.p.run()
        self.p.run()
        self.assertEqual(self.p.lookup.call_count,1)
        self.p.run("强制全库预览")
        self.assertEqual(self.p.lookup.call_count,2)

    def test_quarantine(self):
        folder = self.root/'backups'/('a'*32)
        folder.mkdir(parents=True)
        target = self.root/'.@__thumb'/'old.nfo'
        target.parent.mkdir()
        target.write_bytes(b"old")
        (folder/('b'*32+'.json')).write_text(json.dumps(dict(path=str(target),after=mod.digest(b"old"),existed=False)))
        self.p.run("隔离已预览缓存 NFO")
        self.assertTrue(target.exists())
        self.p.run("预览历史缓存 NFO")
        target.write_bytes(b"changed")
        self.p.run("隔离已预览缓存 NFO")
        self.assertTrue(target.exists())
        target.write_bytes(b"old")
        self.p.run("预览历史缓存 NFO")
        self.p.run("隔离已预览缓存 NFO")
        self.assertFalse(target.exists())
        self.assertEqual(next(target.parent.iterdir()).read_bytes(),b"old")

    def test_retry(self):
        with patch.object(mod.time,"sleep") as delay:
            self.p._lookup = MagicMock(side_effect=[mod.TmdbError("TMDB TLS 证书或握手失败"),{"id":1}])
            self.assertEqual(self.p.lookup("movie/1",{}),{"id":1})
            delay.assert_called_once_with(5)
