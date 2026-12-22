import tempfile
import unittest
from pathlib import PurePosixPath as Path
from unittest.mock import Mock, patch

from downloads import Downloads
from history_ui import History
from organize import Review, Tree, apply, build, job_file, locate
from organizer_ui import Organizer
from tmdb import Work

KEY = 'f' * 40
SHOW = Work('tv', 123, '示例', '2020')
TARGET = Path('/Anime/示例.2020/S01')
BASE = Path('/云下载/[Group] Test [1080p]')


class Cloud:
    folder = '/云下载'

    def __init__(self):
        self.rows = {'0': ('', '', True)}
        self.writes = []
        self.limit = 3

    def add(self, path, folder=False):
        path = Path(path)
        if path == Path('/'):
            return '0'
        parent = self.add(path.parent, True)
        for key, (pid, name, _) in self.rows.items():
            if pid == parent and name == path.name:
                return key
        key = str(len(self.rows))
        self.rows[key] = (parent, path.name, folder)
        return key

    def call(self, api, *, query=None, form=None, envelope=False):
        if query is not None:
            assert envelope and api == 'ufile/files'
            cid, start = query['cid'], query['offset']
            items = [{'pid': pid, 'fid': key, 'fn': name, 'fc': '0' if folder else '1'}
                     for key, (pid, name, folder) in self.rows.items() if pid == cid]
            return {'cid': cid, 'offset': start, 'count': len(items), 'data': items[start:start + self.limit]}
        self.writes.append((api, form))
        if api == 'folder/add':
            self.rows[str(len(self.rows))] = (form['pid'], form['file_name'], True)
        elif api == 'ufile/update':
            pid, name, folder = self.rows[form['file_id']]
            self.rows[form['file_id']] = (pid, form['file_name'], folder)
        elif api == 'ufile/move':
            for fid in form['file_ids'].split(','):
                _, name, folder = self.rows[fid]
                self.rows[fid] = (form['to_cid'], name, folder)
        else:
            raise AssertionError('unexpected write')


class TestOrganize(unittest.TestCase):
    def setUp(self):
        self.d = Cloud()
        for path in ('/Anime', '/Film', '/Music', '/Resources', TARGET):
            self.d.add(path, True)
        self.source = self.d.add(BASE, True)
        self.video = self.d.add(BASE / 'Show [01].mkv')
        self.sub = self.d.add(BASE / 'Show [01].scjp.ass')
        self.d.add(BASE / 'unrelated.ass')
        self.cds = self.d.add(BASE / 'CDs', True)
        self.albums = [self.d.add(BASE / 'CDs' / name, True) for name in ('album A', 'album B')]
        self.d.add(BASE / 'CDs/info.txt')
        self.d.add(BASE / 'SPs/song.mkv')
        self.d.add(BASE / 'Scans/cover.jpg')
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.tg = Mock(return_value={'message_id': 7})
        self.jobs = Downloads(self.tmp, self.d, self.tg, organize=True)
        self.jobs.run_sql("INSERT INTO jobs(key,name,chat,state,added,message,file_id) VALUES (?,?,1,'done',1,6,?)",
                          (KEY, BASE.name, self.source))
        self.ui = Organizer(self.jobs, 1, self.tg)
        self.tm = self.enterContext(patch('organizer_ui.TMDB.configured')).return_value
        self.tm.search.side_effect = lambda kind, q: [SHOW] if kind == 'tv' else []
        self.tm.details.return_value = (SHOW, [{'season_number': 1, 'episode_count': 12}])
        self.tm.episodes.return_value = set(range(1, 13))

    def preview(self, choices=None, policy='ask'):
        tree = Tree(self.d)
        src = locate(tree, self.source)
        return build(tree, src, SHOW, 1, {1}, '', choices or {}, policy)

    def button(self, label):
        rows = self.tg.call_args.args[1]['reply_markup']['inline_keyboard']
        for row in rows:
            for b in row:
                self.assertLessEqual(len(b['callback_data'].encode()), 64)
                if label in b['text']:
                    return b['callback_data'].split(':')[1]
        self.fail((label, rows))

    def press(self, label):
        self.ui.click(7, 'sort', self.button(label))

    def open(self):
        self.ui.click(6, 'org', KEY)
        self.press('剧集')
        self.press('第 1 季')

    def test_notification_and_history_ownership(self):
        self.jobs._render(KEY)
        self.assertEqual(self.tg.call_args.args[1]['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'org:' + KEY)
        self.assertEqual(History(self.jobs, 1, self.tg, self.ui).buttons()[0][0]['callback_data'], 'org:' + KEY)
        with self.assertRaises(Review):
            job_file(self.jobs, 2, KEY)
        self.jobs.run_sql('UPDATE jobs SET file_id=NULL')
        self.d.task_page = Mock(return_value=([{'name': BASE.name, 'file_id': self.source, 'status': 2,
                                                'info_hash': 'e' * 40}], 1))
        with self.assertRaises(Review):
            job_file(self.jobs, 1, KEY)
        self.d.task_page.return_value[0][0]['info_hash'] = KEY
        self.assertEqual(job_file(self.jobs, 1, KEY), self.source)

    def test_posters_match_numbered_buttons_and_keep_work_ids(self):
        tv = Work('tv', 123, '同名', '2020', 'https://image.tmdb.org/t/p/w342/a.jpg', True)
        other = Work('tv', 125, '同名', '2024', 'https://image.tmdb.org/t/p/w342/b.jpg')
        self.tm.search.side_effect = lambda kind, q: [tv, SHOW, other] if kind == 'tv' else []
        self.ui.click(6, 'org', KEY)
        albums = [c.args[1] for c in self.tg.call_args_list if c.args[0] == 'sendMediaGroup']
        self.assertEqual(len(albums), 1)
        self.assertTrue(albums[0]['disable_notification'])
        self.assertEqual(albums[0]['chat_id'], 1)
        photos = albums[0]['media']
        self.assertEqual([p['media'] for p in photos], [tv.poster_url, other.poster_url])
        self.assertIn('① 动画剧集 · 同名 (2020)', photos[0]['caption'])
        self.assertIn('③ 剧集 · 同名 (2024)', photos[0]['caption'])
        self.assertNotIn('②', photos[0]['caption'])
        self.button('无海报')
        self.press('③ 剧集')
        self.tm.details.assert_called_once_with('tv', 125)
        self.press('重新匹配')
        self.assertEqual(sum(c.args[0] == 'sendMediaGroup' for c in self.tg.call_args_list), 1)
        self.assertFalse(self.d.writes)

    def test_single_poster_error_keeps_selection(self):
        movie = Work('movie', 23, '示例电影', '2021', 'https://image.tmdb.org/t/p/w342/x.jpg')
        self.tm.search.side_effect = lambda kind, q: [movie] if kind == 'movie' else []
        def fake(method, fields):
            if method == 'sendPhoto':
                raise TimeoutError()
            return {'message_id': 7}
        self.tg.side_effect = fake
        self.ui.click(6, 'org', KEY)
        photos = [c.args[1] for c in self.tg.call_args_list if c.args[0] == 'sendPhoto']
        self.assertEqual([p['photo'] for p in photos], [movie.poster_url])
        self.assertIn('加载失败', self.tg.call_args.args[1]['text'])
        self.button('① 电影')
        self.press('取消')
        self.assertFalse(self.d.writes)

    def test_defaults_and_cancel(self):
        p = self.preview()
        self.assertEqual(p.target, TARGET)
        self.assertEqual([m.name for m in p.moves], ['示例.2020.S01E01.mkv', '示例.2020.S01E01.scjp.ass'])
        self.assertEqual(p.unmatched, 1)
        self.open()
        token = self.button('确认执行')
        self.press('取消')
        self.ui.click(7, 'sort', token)
        self.assertEqual(self.d.writes, [])

    def test_only_confirmed_video_plan_submits_and_edits_same_card(self):
        self.ui.library = lib = Mock()
        self.open()
        lib.submit.assert_not_called()
        token = self.button('确认执行')
        self.ui.click(7, 'sort', token)
        self.ui.click(7, 'sort', token)
        lib.submit.assert_called_once()
        plan, work, callback = lib.submit.call_args.args
        self.assertEqual(work, SHOW)
        self.assertEqual([a.group for a in plan.moves], ['正片', '字幕'])
        callback('已核实', 'https://example.org/item')
        method, msg = self.tg.call_args.args
        self.assertEqual((method, msg['message_id']), ('editMessageText', 7))
        self.assertEqual(msg['reply_markup']['inline_keyboard'][0][0]['url'], 'https://example.org/item')

    def test_confirmation_moves_albums_not_container(self):
        self.open()
        self.press('CDs ·')
        self.press('专辑直接')
        self.press('SPs ·')
        self.press('放至')
        self.press('Scans ·')
        self.press('放至')
        token = self.button('确认执行')
        self.assertEqual(self.d.writes, [])
        self.ui.click(7, 'sort', token)
        self.assertIn('整理完成', self.tg.call_args.args[1]['text'])
        count = len(self.d.writes)
        self.ui.click(7, 'sort', token)
        self.assertEqual(len(self.d.writes), count)
        t = Tree(self.d)
        self.assertEqual(set(t.list(Path('/Music'))), {'album A', 'album B'})
        self.assertEqual(set(t.list(BASE / 'CDs')), {'info.txt'})
        self.assertEqual(set(t.list(BASE)), {'unrelated.ass', 'CDs'})
        self.assertEqual(set(t.list(Path('/Resources/示例.2020'))), {'SPs', 'Scans'})
        self.assertEqual(t.list(TARGET)['示例.2020.S01E01.mkv'].id, self.video)
        self.assertEqual(t.list(TARGET)['示例.2020.S01E01.scjp.ass'].id, self.sub)

    def test_existing_episode_needs_decision(self):
        old = self.d.add(TARGET / '示例.2020.S01E01.mp4')
        self.open()
        self.assertNotIn('确认执行', str(self.tg.call_args))
        with self.assertRaises(Review):
            apply(Tree(self.d), self.preview(), Mock())
        self.press('保留两版')
        self.assertIn('新版', str(self.tg.call_args))
        self.assertFalse(self.d.writes)
        self.press('确认执行')
        self.assertIn('整理完成', self.tg.call_args.args[1]['text'])
        files = Tree(self.d).list(TARGET)
        self.assertEqual(files['示例.2020.S01E01.mp4'].id, old)
        self.assertEqual(files['示例.2020.S01E01 - 新版.mkv'].id, self.video)

    def test_backup_never_deletes_original(self):
        old = self.d.add(TARGET / '示例.2020.S01E01.mkv')
        self.d.add(TARGET / '示例.2020.S01E01.tcjp.ass')
        self.open()
        self.press('替换并备份')
        self.assertFalse(self.d.writes)
        self.press('确认执行')
        self.assertIn('整理完成', self.tg.call_args.args[1]['text'])
        tree = Tree(self.d)
        self.assertEqual(tree.list(TARGET)['示例.2020.S01E01.mkv'].id, self.video)
        self.assertIn('示例.2020.S01E01.tcjp.ass', tree.list(TARGET))
        self.assertEqual(tree.list(Path('/云下载/旧版/Anime/示例.2020/S01'))['示例.2020.S01E01.mkv'].id, old)

    def test_changed_source_or_target_blocks_before_writes(self):
        self.ui.library = Mock()
        self.addCleanup(self.ui.library.submit.assert_not_called)
        self.open()
        self.d.add(TARGET / '示例.2020.S01E01.mkv')
        self.press('确认执行')
        self.assertIn('变化', self.tg.call_args.args[1]['text'])
        self.assertFalse(self.d.writes)
        self.open()
        self.press('保留两版')
        self.d.add(BASE / 'Show [02].mkv')
        self.press('确认执行')
        self.assertFalse(self.d.writes)

    def test_existing_album_blocks_and_remains_untouched(self):
        self.d.add('/Music/album A', True)
        with self.assertRaises(Review):
            self.preview({'CDs': Path('/Music')})
        self.assertFalse(self.d.writes)

    def test_movie_and_new_directory(self):
        fid = self.d.add('/云下载/film.mkv')
        tree = Tree(self.d)
        src = locate(tree, fid)
        work = Work('movie', 2, '示例电影', '2024')
        plan = build(tree, src, work, None, set(), '加长版', {})
        self.assertEqual(plan.moves[0].name, '示例电影 (2024) - 加长版.mkv')
        self.assertFalse(self.d.writes)
        apply(tree, plan, Mock())
        self.assertEqual(Tree(self.d).list(Path('/Film/示例电影 (2024)'))[plan.moves[0].name].id, fid)

    def test_skip_conflicting_episodes_and_pick_only_cds(self):
        self.ui.library = Mock()
        self.addCleanup(self.ui.library.submit.assert_not_called)
        self.d.add(TARGET / '示例.2020.S01E01.mp4')
        self.open()
        self.press('跳过正片')
        self.assertNotIn('确认执行', str(self.tg.call_args))
        self.press('CDs ·')
        self.press('专辑直接')
        self.assertIn('album A', self.tg.call_args.args[1]['text'])
        self.press('确认执行')
        self.assertEqual(len(self.d.writes), 1)
        self.assertEqual(set(Tree(self.d).list(Path('/Music'))), {'album A', 'album B'})
        self.assertIn('Show [01].mkv', Tree(self.d).list(BASE))

    def test_destination_replaced_with_same_name_invalidates_plan(self):
        self.open()
        original_id = self.d.add(TARGET, True)
        pid, _, folder = self.d.rows[original_id]
        self.d.rows[original_id] = (pid, 'previous', folder)
        self.d.add(TARGET, True)
        self.press('确认执行')
        self.assertFalse(self.d.writes)
        self.assertIn('变化', self.tg.call_args.args[1]['text'])

    @patch('organize.time.sleep', return_value=None)
    def test_post_move_pagination_restarts_read_only(self, sleep):
        for n in range(4):
            self.d.add('/Music/old' + str(n), True)
        music = self.d.add('/Music', True)
        original = self.d.call
        offsets = []

        def shifting(api, **kwargs):
            page = original(api, **kwargs)
            query = kwargs.get('query', {})
            if query.get('cid') == music and self.d.writes:
                offsets.append(query['offset'])
                if len(offsets) == 1:
                    page['count'] -= 2
            return page

        self.d.call = shifting
        self.d.add(TARGET / '示例.2020.S01E01.mkv')
        self.open()
        self.press('跳过正片')
        self.press('CDs ·')
        self.press('专辑直接')
        self.press('确认执行')
        self.assertIn('整理完成', self.tg.call_args.args[1]['text'])
        self.assertEqual(offsets, [0, 3, 0, 3])
        self.assertEqual(len(self.d.writes), 1)
        sleep.assert_called_once_with(1)

    @patch('organize.time.sleep', return_value=None)
    def test_continuous_list_churn_stops_and_allows_fresh_preview(self, sleep):
        music = self.d.add('/Music', True)
        for n in range(4):
            self.d.add('/Music/old' + str(n), True)
        original = self.d.call

        def shifting(api, **kwargs):
            page = original(api, **kwargs)
            q = kwargs.get('query', {})
            if q.get('cid') == music and q['offset'] and any(
                    f.get('to_cid') == music for _, f in self.d.writes):
                page['count'] += 2
            return page

        self.d.call = shifting
        self.open()
        self.press('CDs ·')
        self.press('专辑直接')
        self.press('SPs ·')
        self.press('放至')
        self.press('确认执行')
        fields = self.tg.call_args.args[1]
        self.assertIn('已核实：正片 1 项、字幕 1 项', fields['text'])
        self.assertIn('已停止', fields['text'])
        self.assertEqual(fields['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'org:' + KEY)
        self.assertEqual(sleep.call_count, 2)
        count = len(self.d.writes)
        self.open()
        text = self.tg.call_args.args[1]['text']
        self.assertIn('目标已有：正片 1 · 字幕 1', text)
        self.assertIn('本次待移动：正片 0 · 字幕 0', text)
        self.assertIn('无待移动的专辑目录', text)
        self.assertNotIn('CDs · 选择位置', str(self.tg.call_args))
        self.assertNotIn('确认执行', str(self.tg.call_args))
        self.press('SPs ·')
        self.press('放至')
        self.button('确认执行 · 1 项')
        self.assertEqual(len(self.d.writes), count)

    def test_empty_download_folder_still_shows_destination(self):
        self.d.add(TARGET / '示例.2020.S01E01.mkv')
        self.d.rows = {i: row for i, row in self.d.rows.items() if row[0] != self.source}
        self.open()
        self.assertIn('目标已有：正片 1', self.tg.call_args.args[1]['text'])
        self.assertNotIn('确认执行', str(self.tg.call_args))
        self.assertFalse(self.d.writes)

    def test_move_timeout_never_replays(self):
        original = self.d.call
        def fail(api, **kwargs):
            result = original(api, **kwargs)
            if api == 'ufile/move':
                raise TimeoutError()
            return result
        self.d.call = fail
        self.open()
        token = self.button('确认执行')
        self.ui.click(7, 'sort', token)
        self.assertIn('不会自动重试', self.tg.call_args.args[1]['text'])
        self.ui.click(7, 'sort', token)
        self.assertEqual(sum(t[0] == 'ufile/move' for t in self.d.writes), 1)
