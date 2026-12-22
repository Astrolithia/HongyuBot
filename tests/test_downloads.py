import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from urllib.parse import parse_qs
import tempfile
import unittest
from unittest.mock import Mock, patch

from downloads import Downloads, btih, remote_state
from drive115 import API, PASSPORT, QR_STATUS, Drive, Rejected, main

HASH = 'ab' * 20
OTHER = 'cd' * 20
MAGNET = 'magnet:?xt=urn:btih:' + HASH
B32 = base64.b32encode(bytes.fromhex(HASH)).decode()


class TestDownloads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.drive = Mock()
        self.drive.folder_id.return_value = '23'
        self.drive.tasks.return_value = []
        self.drive.task_page.side_effect = lambda page: (self.drive.tasks(), 1)
        self.drive.submit.return_value = HASH
        self.tg = Mock(return_value={'message_id': 7})
        self.jobs = Downloads(self.directory, self.drive, self.tg)

    def test_instant_completion_edits_one_card(self):
        self.jobs.submit(1, MAGNET, 'title')
        self.drive.tasks.return_value = [dict(info_hash=HASH, status=2)]
        self.jobs.poll()
        self.jobs.poll()
        calls = self.tg.call_args_list
        self.assertEqual([c.args[0] for c in calls],
                         ['sendMessage'] + ['editMessageText'] * 4 + ['sendMessage'])
        self.assertTrue(all(c.args[1]['message_id'] == 7 for c in calls[1:-1]))
        texts = [c.args[1]['text'] for c in calls]
        for text, stage in zip(texts, ['正在核对', '正在确认保存目录', '正在提交', '已提交', '100%', '下载完成']):
            self.assertIn(stage, text)
        for confirmed in ('已收到', '已完成查重', '已确认保存目录', '已接收任务'):
            self.assertIn(confirmed, texts[-2])
        self.assertNotIn('排队', texts[-2])
        self.assertNotIn('已开始下载', texts[-2])
        self.assertTrue(all('%' not in t for t in texts[:4]))

    def test_queue_and_progress_survive_restart(self):
        self.jobs.submit(1, MAGNET, 'title')
        self.drive.tasks.return_value = [dict(info_hash=HASH, status=0)]
        self.jobs.poll()
        self.assertIn('等待分配资源', self.tg.call_args.args[1]['text'])
        resumed = Downloads(self.directory, self.drive, self.tg)
        for progress in (12, 54.5, 100):
            self.tg.reset_mock()
            self.drive.tasks.return_value = [dict(info_hash=HASH, status=1, percentDone=progress)]
            resumed.poll()
            resumed.poll()
            edits = [c.args[1] for c in self.tg.call_args_list if c.args[0] == 'editMessageText']
            self.assertEqual(len(edits), 1)
            self.assertEqual(edits[0]['message_id'], 7)
            self.assertIn(f'{progress}%', edits[0]['text'])
            self.assertIn('已排队', edits[0]['text'])
            self.assertIn('已确认保存目录', edits[0]['text'])
        self.assertIn('已开始下载', edits[0]['text'])
        self.drive.submit.assert_called_once()

    def test_failed_folder_check_does_not_claim_submission(self):
        self.drive.folder_id.side_effect = TimeoutError()
        self.jobs.submit(1, MAGNET, 'title')
        card = self.tg.call_args.args[1]['text']
        self.assertIn('目录确认失败，未提交', card)
        self.assertNotIn('已确认保存目录', card)
        self.drive.submit.assert_not_called()

    def test_preexisting_task_skips_submission_stages(self):
        self.drive.tasks.return_value = [dict(info_hash=HASH, status=1, percentDone=8)]
        self.jobs.submit(1, MAGNET, 'title')
        text = self.tg.call_args.args[1]['text']
        self.assertIn('已找到 115 原任务', text)
        self.assertNotIn('已确认保存目录', text)
        self.assertIn('8%', text)
        self.drive.folder_id.assert_not_called()
        self.drive.submit.assert_not_called()

    def test_large_history_is_scanned_incrementally(self):
        pages = []

        def fetch(page):
            pages.append(page)
            return ([dict(info_hash=HASH, status=2)] if page == 3 else []), 76

        self.drive.task_page.side_effect = fetch
        self.drive.submit.side_effect = Rejected(10008)
        self.jobs.submit(1, MAGNET, 'old')
        self.assertEqual(pages, [1])
        self.jobs.poll()
        self.jobs.poll()
        self.assertEqual(pages, [1, 1, 2, 1, 3])
        self.drive.submit.assert_called_once()
        self.assertIn('已完成', self.jobs.listing(1, True))

    def test_identity(self):
        for value in (MAGNET, HASH.upper(), MAGNET + '&dn=other', B32, 'magnet:?xt=urn:btih:' + B32):
            self.assertEqual(btih(value), HASH)
        self.assertIsNone(btih('not a hash'))
        self.assertIsNone(btih('1' * 32))
        self.assertEqual(remote_state({'percentDone': '100.0'}), ('done', 100))
        self.assertEqual(remote_state({'status': -1, 'percentDone': 100})[0], 'failed')
        self.assertEqual(remote_state({'status': 0})[0], 'queued')

    def test_renamed_duplicate_after_restart(self):
        self.drive.submit.side_effect = Rejected(10008)
        self.jobs.submit(1, MAGNET, '中文发布名')
        self.assertIn('已有此任务', self.jobs.listing(1))
        self.drive.tasks.return_value = [dict(url=MAGNET + '&dn=renamed', name='Other Title',
                                             status='2', percentDone=0)]
        resumed = Downloads(self.directory, self.drive, self.tg)
        resumed.poll()
        resumed.poll()
        self.assertIn('Other Title', resumed.listing(1, True))
        self.assertIn('100%', resumed.listing(1, True))
        self.assertNotIn('Other Title', resumed.listing(1))
        sent = [c.args[1]['text'] for c in self.tg.call_args_list if c.args[0] == 'sendMessage']
        self.assertEqual(sum('下载完成' in text for text in sent), 1)
        self.drive.submit.assert_called_once_with(MAGNET, '23')

    def test_dedupe_and_progress(self):
        urls = [MAGNET, MAGNET + '&dn=second', 'magnet:?xt=urn:btih:' + B32]
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda url: self.jobs.submit(1, url, 'series'), urls))
        self.assertEqual(self.drive.submit.call_count, 1)
        self.drive.tasks.return_value = [dict(info_hash=HASH.upper(), percentDone='68.5', status=1)]
        self.jobs.poll()
        self.assertIn('68.5%', self.jobs.listing(1))
        self.assertEqual(self.tg.call_args.args[0], 'editMessageText')
        self.assertEqual(self.tg.call_args.args[1]['message_id'], 7)
        self.tg.reset_mock()
        self.jobs.poll()
        self.tg.assert_not_called()
        self.assertNotIn('series', self.jobs.listing(2, True))

    def test_submission_timeout_does_not_retry(self):
        self.drive.submit.side_effect = TimeoutError()
        self.jobs.submit(1, MAGNET, 'title')
        self.assertIn('待确认', self.jobs.listing(1))
        self.jobs.poll()
        self.jobs.submit(1, MAGNET, 'title')
        self.drive.submit.assert_called_once()
        self.drive.tasks.return_value = [dict(info_hash=HASH, status=2)]
        self.jobs.poll()
        self.assertIn('已完成', self.jobs.listing(1, True))

    def test_existing_remote_job_never_submitted_again(self):
        self.drive.tasks.return_value = [dict(url=MAGNET, info_hash=OTHER, status=1, percentDone=42)]
        self.jobs.submit(1, MAGNET, 'same')
        self.drive.submit.assert_not_called()
        self.assertIn('42%', self.jobs.listing(1))

    def test_no_filename_match_or_replay(self):
        self.drive.submit.return_value = OTHER
        self.jobs.submit(1, MAGNET, 'title')
        self.drive.tasks.return_value = [dict(name='title', status=2)]
        self.jobs.poll()
        self.assertNotIn('已完成', self.jobs.listing(1, True))
        self.drive.tasks.return_value = [dict(info_hash=OTHER, status=2)]
        self.jobs.poll()
        self.assertIn('已完成', self.jobs.listing(1, True))
        self.assertIsNone(self.jobs.poll())

    def test_notification_recovered_without_new_submission(self):
        self.jobs.submit(1, MAGNET, 'title')
        self.drive.tasks.return_value = [dict(info_hash=HASH, status=2)]
        self.tg.side_effect = [True, TimeoutError()]
        self.jobs.poll()
        self.tg.reset_mock(side_effect=True)
        self.jobs.poll()
        self.jobs.poll()
        self.tg.assert_called_once()
        self.assertIn('下载完成', self.tg.call_args.args[1]['text'])
        self.drive.submit.assert_called_once()

    def test_legacy_idempotent(self):
        records = {'old-id': dict(chat_id=1, name='old <title>', added=50, watch=True)}
        self.jobs.legacy(records)
        self.jobs.legacy(records)
        self.assertIn('等待文件确认', self.jobs.listing(1))
        self.assertEqual(self.jobs.listing(1).count('&lt;title&gt;'), 1)
        self.jobs.legacy_end('old-id', 'done')
        self.jobs.legacy(records)
        self.assertNotIn('old', self.jobs.listing(1))
        self.assertIn('已完成', self.jobs.listing(1, True))
        self.jobs.poll()
        self.drive.tasks.assert_not_called()
        self.tg.assert_not_called()


class TestTokenImport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DATA_DIR=tmp.name, DRIVE115_APP_ID='')
        env.start()
        self.addCleanup(env.stop)
        self.client = Drive.from_env()

    @patch('drive115.request', return_value={'count': 0})
    def test_import_once_and_reopen(self, http):
        self.assertFalse(self.client.configured)
        with patch('drive115.getpass.getpass', side_effect=[' test-access ', 'test-refresh']), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            main(['--import-token'])
        self.assertNotIn('test-access', out.getvalue())
        self.assertNotIn('test-refresh', out.getvalue())
        http.assert_called_once_with(API+'offline/get_task_list', query={'page': 1}, token='test-access')
        reopened = Drive.from_env()
        self.assertTrue(reopened.configured)
        self.assertEqual(list(reopened.tasks()), [])
        self.assertEqual(http.call_args.kwargs['token'], 'test-access')
        self.assertEqual(reopened.path.stat().st_mode & 0o777, 0o600)

    @patch('drive115.request')
    def test_import_keeps_previous_file_on_error(self, http):
        self.client._save(dict(access_token='original', refresh_token='previous'))
        original = self.client.path.read_bytes()
        for response in (Rejected(40140125), TimeoutError(), {}, {'tasks': 'invalid'}):
            http.side_effect = [response]
            http.reset_mock()
            with self.assertRaises((Rejected, TimeoutError, ValueError)):
                self.client.import_tokens('another', 'pair')
            self.assertEqual(self.client.path.read_bytes(), original)
            self.assertEqual(http.call_count, 1)
            self.assertEqual(http.call_args.args[0], API+'offline/get_task_list')

    @patch('drive115.request')
    def test_import_rejects_bad_inputs_and_conflicting_mode(self, http):
        for access, refresh in [('', 'b'), ('a', ' '), ('a', 'a')]:
            with self.assertRaises(ValueError):
                self.client.import_tokens(access, refresh)
        with patch.dict(os.environ, DRIVE115_APP_ID='app'):
            with self.assertRaises(ValueError):
                Drive.from_env().import_tokens('a', 'b')
        http.assert_not_called()
        self.assertFalse(self.client.path.exists())

    @patch('drive115.request')
    def test_imported_token_rotation(self, http):
        http.side_effect = [{'tasks': []}, Rejected(40140125),
                            dict(access_token='rotated', refresh_token='second', expires_in=3600),
                            {'tasks': []}, {'tasks': []}]
        self.client.import_tokens('initial', 'first')
        self.assertEqual(list(Drive.from_env().tasks()), [])
        self.assertEqual(http.call_args_list[2].kwargs['form'], {'refresh_token': 'first'})
        self.assertEqual(json.loads(self.client.path.read_text())['refresh_token'], 'second')
        self.assertEqual(list(Drive.from_env().tasks()), [])
        self.assertEqual(http.call_args.kwargs['token'], 'rotated')

    @patch('drive115.getpass.getpass', side_effect=EOFError)
    @patch('drive115.request')
    def test_cancel_import(self, http, prompt):
        with self.assertRaisesRegex(SystemExit, '交互式终端'), patch('sys.stdout', io.StringIO()):
            main(['--import-token'])
        http.assert_not_called()
        self.assertFalse(self.client.path.exists())


class TestDrive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = Drive(tmp.name, 'example')
        self.tokens = dict(access_token='initial', refresh_token='first', expires_in=7200)
        self.client._save(self.tokens)

    @patch('drive115.time.sleep')
    @patch('drive115.request')
    def test_device_authorization(self, http, sleep):
        http.side_effect = [dict(qrcode='image', uid='u', time=1, sign='s'), {'status': 1},
                            {'status': 2}, self.tokens]
        show = Mock()
        self.client.authorize(show)
        show.assert_called_once_with('image')
        self.assertEqual([c.args[0] for c in http.call_args_list],
                         [PASSPORT+'authDeviceCode', QR_STATUS, QR_STATUS, PASSPORT+'deviceCodeToToken'])
        self.assertEqual(http.call_args_list[0].kwargs['form']['client_id'], 'example')
        self.assertEqual(http.call_args.kwargs['form']['uid'], 'u')
        self.assertEqual(json.loads(self.client.path.read_text())['app_id'], 'example')

    @patch('drive115.request')
    def test_refresh_rotation(self, http):
        rotated = dict(access_token='second', refresh_token='new', expires_in=3600)
        http.side_effect = [Rejected(40140125), rotated, {'tasks': []}]
        self.assertEqual(list(self.client.tasks()), [])
        self.assertEqual(http.call_args_list[1].args[0], PASSPORT + 'refreshToken')
        self.assertEqual(http.call_args.kwargs['token'], 'second')
        self.assertEqual(json.loads(self.client.path.read_text())['refresh_token'], 'new')

    @patch('drive115.request')
    def test_concurrent_expiration(self, http):
        self.client._save(dict(self.tokens, expires_in=10))
        http.side_effect = [self.tokens, {'tasks': []}, {'tasks': []}]
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: list(self.client.tasks()), range(2)))
        self.assertEqual(sum(c.args[0] == PASSPORT+'refreshToken' for c in http.call_args_list), 1)

    @patch('drive115.request')
    def test_pagination_quota_and_nested_duplicate(self, http):
        http.side_effect = [dict(page_count=2, tasks=[1]), dict(page_count=2, tasks=[2]),
                            {'file_id': '77'}, [{'state': False, 'code': 10008}],
                            {'rt_space_info': {k: {'size_format': str(v)} for k, v in
                                               [('all_use', 1), ('all_total', 3), ('all_remain', 2)]}},
                            {'used': 4, 'count': 8}]
        self.assertEqual(list(self.client.tasks()), [1, 2])
        self.assertEqual(http.call_args.kwargs['query'], {'page': 2})
        with self.assertRaisesRegex(Rejected, '10008'):
            self.client.submit(MAGNET, self.client.folder_id())
        self.assertEqual(http.call_args.args[0], API + 'offline/add_task_urls')
        self.assertEqual(http.call_args.kwargs['form'], {'wp_path_id': '77', 'urls': MAGNET})
        self.assertIn('4 / 8', self.client.usage())

    def test_bot_transport_reuses_session_without_replaying_writes(self):
        transport = Mock(side_effect=[(200, b'{"data":{"count":0}}'),
                                      (200, b'{"data":[{"state":false,"code":10008}]}'),
                                      (503, b'')])
        drive = Drive(self.client.path.parent, 'example', transport=transport)
        self.assertEqual(drive.task_page(1), ([], 1))
        self.assertTrue(transport.call_args.kwargs['retry'])
        with self.assertRaisesRegex(Rejected, '10008'):
            drive.submit(MAGNET, '77')
        fields = transport.call_args.kwargs
        self.assertFalse(fields['retry'])
        self.assertEqual(fields['headers']['Content-Type'], 'application/x-www-form-urlencoded')
        self.assertEqual(parse_qs(fields['data'].decode())['wp_path_id'], ['77'])
        with self.assertRaises(OSError):
            drive.submit(MAGNET, '77')
        self.assertEqual(transport.call_count, 3)

    @patch('drive115.urllib.request.urlopen')
    def test_timeout_retry_only_for_reads(self, http):
        response = io.BytesIO(b'{"code":0,"data":{"count":0}}')
        response.status = 200
        http.side_effect = [TimeoutError(), response, TimeoutError()]
        self.assertEqual(self.client.task_page(1), ([], 1))
        self.assertEqual(http.call_count, 2)
        with self.assertRaises(TimeoutError):
            self.client.submit(MAGNET, '123')
        self.assertEqual(http.call_count, 3)

    @patch('drive115.urllib.request.urlopen')
    def test_http_contract(self, http):
        def response(data):
            body = io.BytesIO(json.dumps({'state': True, 'code': 0, 'data': data}).encode())
            body.status = 200
            return body
        http.side_effect = [response({'count': 0}), response({'file_id': '77'}),
                            response([{'state': True, 'code': 0, 'info_hash': HASH}]),
                            response({'tasks': [{'info_hash': HASH, 'status': 2, 'name': 'renamed'}]})]
        tg = Mock(return_value={'message_id': 27})
        jobs = Downloads(self.client.path.parent, self.client, tg)
        jobs.submit(1, MAGNET, 'title')
        jobs.poll()
        reqs = [call.args[0] for call in http.call_args_list]
        self.assertEqual([req.get_method() for req in reqs], ['GET', 'GET', 'POST', 'GET'])
        self.assertEqual(reqs[2].get_header('Authorization'), 'Bearer initial')
        self.assertEqual(parse_qs(reqs[2].data.decode()), {'urls': [MAGNET], 'wp_path_id': ['77']})
        self.assertIn('renamed', jobs.listing(1, True))
        self.assertIn('下载完成', tg.call_args.args[1]['text'])

    @patch('drive115.request')
    def test_no_loop_on_rate_limit(self, http):
        http.side_effect = Rejected(40140117)
        for _ in range(2):
            with self.assertRaises(Rejected):
                self.client.folder_id()
        http.assert_called_once()


class TestCommands(unittest.TestCase):
    def test_dispatch(self):
        with patch.dict(os.environ, dict(TG_TOKEN='test', TG_CHAT_ID='1', EMBY_URL='https://example.invalid',
                                         EMBY_API_KEY='test', OWNER_ID='1', DRIVE115_APP_ID='example')):
            import app
        with patch.object(app, 'downloads', create=True) as jobs, patch.object(app, 'say') as say, \
                patch.object(app, '_FEEDBACK'), patch.object(app, 'drive') as drive:
            drive.usage.return_value = 'quota'
            jobs.submit.return_value = None
            for cmd in ('/dl', '/history', '/115', MAGNET):
                app.on_update({'message': {'chat': {'id': 1}, 'text': cmd}})
            app.on_update({'callback_query': {'message': {'chat': {'id': 1}},
                                              'id': 'button', 'data': 'dl:' + HASH}})
            self.assertEqual(jobs.submit.call_count, 2)
            self.assertEqual(jobs.listing.call_count, 2)
            jobs.listing.assert_called_with(1, history=True)
            say.assert_called_with(1, 'quota')
            drive.usage.assert_called_once()
