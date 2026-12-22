import tempfile
import unittest
from unittest.mock import Mock, patch

from downloads import Downloads
from history_ui import History
from organizer_ui import Organizer
from test_organize import Cloud, BASE, KEY


class TrashCloud(Cloud):
    def __init__(self):
        super().__init__()
        self.trash = {'count': '0'}
        self.timeout = False
        self.hide = False

    def call(self, api, **kwargs):
        if api == 'rb/list':
            return self.trash.copy()
        if api != 'ufile/delete':
            return super().call(api, **kwargs)
        form = kwargs['form']
        self.writes.append((api, form))
        fid = form['file_ids']
        parent, name, folder = self.rows[fid]
        assert parent == form['parent_id']
        del self.rows[fid]
        if not self.hide:
            self.trash.update({'count': '1', '123': {'id': '123', 'cid': parent, 'file_name': name,
                                                     'type': '2' if folder else '1'}})
        if self.timeout:
            raise TimeoutError()
        return [fid]


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.d = TrashCloud()
        self.fid = self.d.add(BASE, True)
        self.d.add(BASE / 'episode.mkv')
        self.d.add(BASE / 'SPs/extra.mp4')
        self.moved = self.d.add('/Anime/Show/episode.mkv')
        self.backup = self.d.add('/云下载/旧版/Show/episode.mkv')
        self.tg = Mock()
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.jobs = Downloads(self.tmp, self.d, self.tg, organize=True)
        self.jobs.run_sql("INSERT INTO jobs(key,name,chat,state,added,file_id,notified) VALUES (?,?,1,'done',?,?,1)",
                          (KEY, 'Example', 1766992281.635198, self.fid))
        self.org = Organizer(self.jobs, 1, self.tg)
        self.ui = History(self.jobs, 1, self.tg, self.org)
        self.initial = self.ui.buttons()[0][-1]['callback_data']
        self.enterContext(patch('history_ui.time.sleep'))

    def click(self, payload):
        self.assertLessEqual(len(payload.encode()), 64)
        self.ui.click(7, *payload.split(':', 1))

    def button(self, text):
        kb = self.tg.call_args.args[1]['reply_markup']['inline_keyboard']
        return next(b['callback_data'] for row in kb for b in row if text in b['text'])

    def choose_cloud(self):
        self.click(self.initial)
        self.click(self.button('移入 115'))

    def exists(self):
        return bool(self.jobs.run_sql('SELECT * FROM jobs WHERE key=?', (KEY,)))

    def test_local_does_not_contact_drive_or_leave_active_sort_session(self):
        self.org.sessions[3] = Mock(key=KEY)
        self.d.call = Mock(side_effect=AssertionError())
        self.click(self.initial)
        self.click(self.button('仅删除'))
        self.assertTrue(self.exists())
        self.click(self.button('确认仅删'))
        self.assertFalse(self.exists())
        self.d.call.assert_not_called()
        self.assertFalse(self.org.sessions)
        self.assertFalse(self.ui.buttons())

    def test_cancel_and_stale_confirmation(self):
        self.choose_cloud()
        self.assertFalse(self.d.writes)
        self.assertIn('2 个文件、1 个子目录', self.tg.call_args.args[1]['text'])
        old = self.button('确认移入')
        self.click(self.button('取消'))
        self.click(old)
        self.assertFalse(self.d.writes)
        self.assertTrue(self.exists())

    def test_only_recycle_original_and_never_repeat_on_lost_response(self):
        self.d.timeout = True
        self.choose_cloud()
        confirm = self.button('确认移入')
        self.click(confirm)
        self.assertIn('已移入 115 回收站', self.tg.call_args.args[1]['text'])
        self.click(confirm)
        self.assertEqual(self.d.writes, [('ufile/delete', {'file_ids': self.fid, 'parent_id': self.d.add('/云下载', True)})])
        self.assertIn(self.moved, self.d.rows)
        self.assertIn(self.backup, self.d.rows)
        self.assertFalse(self.exists())

    def test_missing_recycle_receipt_retains_history(self):
        self.d.hide = True
        self.d.trash = {'count': '1', '99': {'id': '99', 'file_name': BASE.name, 'cid': self.d.rows[self.fid][0], 'type': '2'}}
        self.choose_cloud()
        self.click(self.button('确认移入'))
        self.assertTrue(self.exists())
        self.assertEqual(len(self.d.writes), 1)
        self.assertIn('无法确认', self.tg.call_args.args[1]['text'])

    def test_replaced_contents_stop_removal(self):
        self.choose_cloud()
        self.d.add(BASE / 'SPs/other.mkv')
        self.click(self.button('确认移入'))
        self.assertFalse(self.d.writes)
        self.assertTrue(self.exists())
        self.assertIn('变化', self.tg.call_args.args[1]['text'])

    def test_moved_file_never_selected_by_name(self):
        self.d.rows[self.fid] = (self.d.add('/Anime', True), BASE.name, True)
        self.d.add(BASE, True)
        self.choose_cloud()
        self.assertTrue(self.exists())
        self.assertIn('已移走', self.tg.call_args.args[1]['text'])
        self.assertFalse(self.d.writes)

    def test_active_or_other_owner_cannot_be_removed(self):
        self.jobs.run_sql("UPDATE jobs SET state='running'")
        self.assertEqual(self.ui.buttons(), [])
        self.click(self.initial)
        self.assertFalse(self.ui.pending)
        self.jobs.run_sql("UPDATE jobs SET state='done',chat=42")
        self.click(self.initial)
        self.assertFalse(self.ui.pending)
        self.assertTrue(self.exists())

    def test_single_file(self):
        fid = self.d.add('/云下载/example.mp4')
        self.jobs.run_sql('UPDATE jobs SET file_id=?', (fid,))
        self.choose_cloud()
        self.assertIn('文件：/云下载/example.mp4', self.tg.call_args.args[1]['text'])
        self.click(self.button('确认移入'))
        self.assertNotIn(fid, self.d.rows)
        self.assertIn(self.fid, self.d.rows)
        self.assertFalse(self.exists())
