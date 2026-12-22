from dataclasses import replace
import json
from pathlib import PurePosixPath as Path
import unittest
from unittest.mock import Mock, patch

from library import Library
from organize import Move, Plan, File
from tmdb import Work


class TestLibrary(unittest.TestCase):
    def setUp(self):
        self.request, self.get, self.post, self.link, self.msg = (Mock() for _ in range(5))
        self.lib = Library('https://sync.example/sync', 'test', '/media/L', self.request,
                           self.get, self.post, self.link)
        self.addCleanup(self.lib.worker.shutdown)
        self.work = Work('tv', 123, 'Show', '2023')
        self.target = Path('/Anime/Show.2023/S02')
        self.folder = Path('/media/L/Anime/Show.2023/S02')
        self.files = ['Show.2023.S02E01.mkv', 'Show.2023.S02E01.scjp.ass', 'Show.2023.S02E02.mp4']
        self.plan = Plan(tuple(self.move(n, '字幕' if n.endswith('.ass') else '正片') for n in self.files) + (
            self.move('album', 'CDs'), self.move('extra', 'SPs'), self.move('before.mkv', '备份原正片')),
            (), (), self.target, 0, 'backup')
        self.request.side_effect = lambda *a, **kw: (200, kw['data'])
        self.series = dict(Id='7', Type='Series', Path=str(self.folder.parent), ProviderIds={'Tmdb': '123'})
        self.episodes = [dict(Id=str(i+10), Type='Episode', SeriesId='7', ParentIndexNumber=2, IndexNumber=i,
                              Path=str(self.folder / Path(n).with_suffix('.strm')),
                              MediaSources=[{'Path': '/115' + str(self.target / n)}])
                         for i, n in enumerate(self.files[::2], 1)]
        self.get.side_effect = lambda path, **kw: {'Items': [self.series] if kw['IncludeItemTypes'] == 'Series' else self.episodes}
        self.link.return_value = 'https://web.example/item/7'
        self.enterContext(patch('library.time.sleep'))

    def move(self, name, kind):
        return Move(File('123',name,False), Path('/Input'), self.target, name, kind)

    def run_job(self):
        self.lib.submit(self.plan,self.work,self.msg).result(timeout=2)
        return self.msg.call_args.args

    def test_scoped_files_and_series_only(self):
        text, url = self.run_job()
        self.assertIn('2/2', text)
        self.assertEqual(url, self.link.return_value)
        self.link.assert_called_once_with('7')
        self.assertEqual(json.loads(self.request.call_args.kwargs['data']), {'files': self.files,'target':str(self.target)})
        self.assertNotIn('retry', self.request.call_args.kwargs)
        self.assertTrue(self.post.call_args.args[0].startswith('/Items/7/Refresh?Recursive=true'))
        self.post.assert_called_once()

    def test_partial_then_complete(self):
        self.get.side_effect = [{'Items':[self.series]}, {'Items':[self.series]}, {'Items':self.episodes[:1]},
                                {'Items':[self.series]}, {'Items':self.episodes}]
        self.assertIn('2/2', self.run_job()[0])
        self.assertTrue(any('1/2' in call.args[0] and call.args[1] is None for call in self.msg.call_args_list))
        self.post.assert_called_once()

    def test_wrong_tmdb_path_number_source_or_missing_episode_never_offers_link(self):
        for field, val in [('Path','/other.strm'), ('ParentIndexNumber',3),('SeriesId','8'),('IndexNumber',3),
                           ('MediaSources',[{'Path':'/115/Anime/other.mkv'}]), ('ProviderIds',{'Tmdb':'9'})]:
            with self.subTest(field=field), patch('library.time.monotonic', side_effect=[0,190]):
                obj = self.series if field=='ProviderIds' else self.episodes[0]
                with patch.dict(obj, {field:val}):
                    text,url=self.run_job()
                    self.assertIn('仅核实',text)
                    self.assertIsNone(url)
                    self.link.assert_not_called()

    def test_new_series_uses_file_notification_not_global_scan(self):
        self.get.side_effect = [{'Items':[]},{'Items':[self.series]},{'Items':self.episodes}]
        self.assertIn('2/2', self.run_job()[0])
        path,payload=self.post.call_args.args
        self.assertEqual(path,'/Library/Media/Updated')
        self.assertEqual({a['Path'] for a in payload['Updates'] if a['UpdateType']=='Created'},
                         {e['Path'] for e in self.episodes})

    def test_movie_version(self):
        self.work = Work('movie',321,'Film','2020')
        self.target = Path('/Film/Film (2020)')
        filename='Film (2020) - Extended.mkv'
        self.plan = replace(self.plan,target=self.target,moves=(self.move(filename,'正片'),))
        movie=dict(Type='Movie',Id='9',Path='/media/L/Film/Film (2020)/Film (2020) - Extended.strm',
                   ProviderIds={'Tmdb':'321'}, MediaSources=[{'Path':'/115/Film/Film (2020)/'+filename}])
        self.get.side_effect=[{'Items':[]},{'Items':[movie]}]
        self.assertIn('1/1', self.run_job()[0])
        self.link.assert_called_once_with('9')
        self.assertEqual(self.post.call_args.args[1]['Updates'][0]['Path'], movie['Path'])

    def test_original_action_is_never_replayed_on_timeout(self):
        self.request.side_effect=TimeoutError('private detail')
        text,url=self.run_job()
        self.assertNotIn('private detail',text)
        self.assertIsNone(url)
        self.request.assert_called_once()
        self.post.assert_not_called()

    def test_sync_mismatch_and_rejection(self):
        for response in [(200,b'{"target":"wrong"}'),(403,b'forbidden'),(409,b'busy')]:
            self.request.side_effect=None
            self.request.return_value=response
            self.assertIsNone(self.run_job()[1])
        self.post.assert_not_called()
        self.link.assert_not_called()

    def test_scan_error(self):
        self.post.side_effect=TimeoutError()
        self.assertIsNone(self.run_job()[1])
        self.post.assert_called_once()
        self.link.assert_not_called()

    def test_only_extras_do_not_start_sync(self):
        self.lib.run(replace(self.plan,moves=self.plan.moves[3:]),self.work,self.msg)
        self.request.assert_not_called()
        self.post.assert_not_called()
