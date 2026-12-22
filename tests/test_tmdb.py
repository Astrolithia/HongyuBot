import io
import os
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from tmdb import TMDB, TMDBError, credential_path, main


class TestTMDB(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, DATA_DIR=tmp.name))
        self.client = TMDB('a' * 32)

    @patch('tmdb.http.client.HTTPSConnection')
    def test_install_readonly_and_reject_bad_replacement(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"images":{"secure_base_url":"https://example.org/"}}'
        self.client.install()
        self.assertEqual(conn.request.call_args.args, ('GET', '/3/configuration?api_key=' + 'a' * 32))
        self.assertEqual(stat.S_IMODE(credential_path().stat().st_mode), 0o600)
        response.status = 401
        with self.assertRaises(TMDBError):
            TMDB('invalid-read-token').install()
        self.assertEqual(conn.request.call_args.args, ('GET', '/3/configuration'))
        self.assertEqual(conn.request.call_args.kwargs['headers']['Authorization'], 'Bearer invalid-read-token')
        self.assertEqual(credential_path().read_text(), 'a' * 32)
        self.assertEqual(len(list(credential_path().parent.iterdir())), 1)

    @patch('tmdb.http.client.HTTPSConnection')
    def test_connection_error_is_redacted(self, connect):
        connect.return_value.request.side_effect = OSError('a' * 32)
        with self.assertRaises(TMDBError) as ex:
            self.client.install()
        self.assertNotIn('a' * 32, str(ex.exception))
        self.assertFalse(credential_path().exists())

    @patch('tmdb.sys.stdin.isatty', return_value=False)
    @patch('tmdb.sys.stderr', new_callable=io.StringIO)
    def test_import_requires_terminal(self, stderr, _):
        self.assertEqual(main(['--import-key']), 1)
        self.assertIn('交互式终端', stderr.getvalue())

    def test_search_includes_poster_and_animation_without_more_requests(self):
        self.client._get = Mock(return_value={'results': [
            {'id': 10, 'name': '同名', 'genre_ids': [16, 35], 'poster_path': '/aB1.jpg'},
            {'id': 11, 'name': '同名', 'genre_ids': [35], 'poster_path': None},
            {'id': 12, 'name': '同名', 'poster_path': '//other.example.org/a.jpg'}]})
        items = self.client.search('tv', '同名')
        self.client._get.assert_called_once()
        self.assertEqual(items[0].poster_url, 'https://image.tmdb.org/t/p/w342/aB1.jpg')
        self.assertEqual(items[0].category, '动画剧集')
        self.assertEqual(items[1].category, '剧集')
        self.assertFalse(items[1].poster_url)
        self.assertFalse(items[2].poster_url)

    def test_search_keeps_alternatives(self):
        self.client._get = Mock(return_value={'results': [
            {'id': 11, 'title': '电影', 'release_date': '1998-02-01'},
            {'id': 12, 'title': '电影', 'release_date': '2020-06-01'}]})
        matches = self.client.search('movie', 'Film')
        self.client._get.assert_called_once_with('search/movie', query='Film', language='zh-CN')
        self.assertEqual([(w.id, w.year) for w in matches], [(11, '1998'), (12, '2020')])

    def series(self, season=1):
        self.client._get = Mock(side_effect=[
            {'id': 12, 'name': '示例剧集', 'first_air_date': '2020-02-01'},
            {'season_number': season, 'air_date': '2025-01-01',
             'episodes': [{'episode_number': i} for i in range(1, 13)]}])

    def test_season_uses_series_year(self):
        self.series(2)
        _, rows = self.client.preview('tv', 12, ['Series.S02E02.mp4'], season=2)
        self.assertEqual(rows[0].target, '示例剧集.2020.S02E02.mp4')
        self.client._get.assert_called_with('tv/12/season/2', language='zh-CN')

    def test_batch_keeps_episode_numbers_and_reports_conflicts(self):
        self.series()
        files = [f'[Group] Series [{i:02d}][1080p].mkv' for i in range(12, 0, -1)]
        existing = [f'示例剧集.2020.S01E{i:02d}.mp4' for i in range(1, 13)]
        _, rows = self.client.preview('tv', 12, files, season=1, existing=existing)
        self.assertEqual(sum(r.conflict for r in rows), 12)
        self.assertEqual(rows[0].target, '示例剧集.2020.S01E12.mkv')
        self.assertEqual(rows[-1].target, '示例剧集.2020.S01E01.mkv')

    def test_reject_ambiguous_number_or_duplicate(self):
        for names in (['[01].mkv', 's01e01.mp4'], ['s02e01.mp4'], ['[13].mkv'],
                      ['[1080p].mkv'], ['S01E01-E02.mkv'], ['[01][02].mkv']):
            self.series()
            with self.subTest(names=names), self.assertRaises(TMDBError):
                self.client.preview('tv', 12, names, season=1)

    def test_edition_is_optional(self):
        self.client._get = Mock(return_value={'id': 1, 'title': '演唱会:前世', 'release_date': '2025-05-10'})
        for edition, suffix in [('', ''), ('加长版', ' - 加长版')]:
            _, rows = self.client.preview('movie', 1, ['film.mkv'], edition=edition)
            self.assertEqual(rows[0].target, '演唱会：前世 (2025)' + suffix + '.mkv')

    def test_missing_year_stops_preview(self):
        self.client._get = Mock(return_value={'id': 1, 'title': '电影', 'release_date': ''})
        with self.assertRaises(TMDBError):
            self.client.preview('movie', 1, ['movie.mkv'])
