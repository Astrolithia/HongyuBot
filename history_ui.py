"""Owner-only removal from download history, with optional 115 recycling."""
from dataclasses import dataclass
import logging
from pathlib import PurePosixPath as Path
import secrets
import threading
import time

from downloads import btih
from organize import File, Review, Tree, job_file

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    parent: str
    path: Path
    item: File
    contents: frozenset

    def describe(self):
        if not self.item.folder:
            return f'文件：{self.path}'
        count = sum(not entry.folder for _, entry in self.contents)
        top = sorted(entry.name for pid, entry in self.contents if pid == self.item.id)
        preview = '、'.join(name[:55] for name in top[:6]) or '空目录'
        if len(top) > 6:
            preview += ' 等'
        return (f'整个文件夹：{self.path}\n包含 {count} 个文件、{len(self.contents) - count} 个子目录'
                f'（包括后来放入的内容）\n当前内容：{preview}')


def inspect_target(drive, fid):
    base = Path(drive.folder)
    if not fid or not str(fid).isdigit() or int(fid) <= 0 or not base.is_absolute() or base == Path('/'):
        raise Review('无法核实独立下载目录或文件 ID。')
    tree = Tree(drive)
    parent = tree.folder(base)
    if not parent or parent == '0' or parent == fid:
        raise Review('无法核实下载目录。')
    # Only the original item ID, directly under the configured download folder.
    matches = [f for f in tree.list(base).values() if f.id == fid]
    if len(matches) != 1 or matches[0].name == '旧版':
        raise Review('原文件已移走或无法确认。不会按名称查找，也不会删除已入库的文件。')
    item = matches[0]
    seen = {parent, '0', fid}
    contents = set()
    stack = [fid] if item.folder else []
    while stack:
        pid = stack.pop()
        for entry in tree.read(pid).values():
            if entry.id in seen:
                raise Review('目录结构不明确，请到网盘核对。')
            seen.add(entry.id)
            contents.add((pid, entry))
            if entry.folder:
                stack.append(entry.id)
    return Target(parent, base / item.name, item, frozenset(contents))


def recycle_ids(drive, target):
    data = drive.call('rb/list', query={'offset': 0, 'limit': 200})
    if not isinstance(data, dict) or not str(data.get('count')).isdigit():
        raise Review('无法核实 115 回收站。')
    return {str(r['id']) for k, r in data.items() if str(k).isdigit() and isinstance(r, dict)
            and str(r.get('cid')) == target.parent and r.get('file_name') == target.item.name
            and str(r.get('type')) == ('2' if target.item.folder else '1')}


def recycle(drive, target):
    before = recycle_ids(drive, target)
    if inspect_target(drive, target.item.id) != target:
        raise Review('文件或目录内容已变化，未删除。请重新预览。')
    # Never repeat a delete on a lost response. Verify via reads only.
    try:
        drive.call('ufile/delete', form={'file_ids': target.item.id, 'parent_id': target.parent})
    except Exception as exc:
        log.warning('115 recycle response: %s', type(exc).__name__)
    for delay in (0, 1, 2):
        if delay:
            time.sleep(delay)
        try:
            if recycle_ids(drive, target) - before:
                remaining = Tree(drive).read(target.parent)
                if all(f.id != target.item.id for f in remaining.values()):
                    return
        except Exception as exc:
            log.warning('115 recycle verification: %s', type(exc).__name__)
    raise Review('无法确认是否已移入 115 回收站，历史记录已保留。请先核对网盘，不要重复删除。')


@dataclass
class Pending:
    key: str
    added: float
    nonce: str
    step: str = 'choose'
    target: Target | None = None


class History:
    def __init__(self, jobs, owner, telegram, organizer=None):
        self.jobs = jobs
        self.owner = owner
        self.telegram = telegram
        self.organizer = organizer
        self.lock = organizer.lock if organizer else threading.Lock()
        self.pending = {}

    def buttons(self):
        records = self.jobs.run_sql('SELECT rowid, * FROM jobs WHERE chat=? ORDER BY added DESC LIMIT 15',
                                    (self.owner,))
        buttons = []
        for r in records:
            if r['state'] not in ('done', 'failed', 'unknown'):
                continue
            name = r['name'][:45]
            row = []
            if self.organizer and r['state'] == 'done' and btih(r['key']):
                row.append({'text': '整理 · ' + name, 'callback_data': 'org:' + r['key']})
            identity = f"{r['rowid']}:{r['added']}"
            row.append({'text': '🗑 删除' if row else '🗑 删除 · ' + name, 'callback_data': 'remove:' + identity})
            buttons.append(row)
        return buttons

    def show(self, message, text, rows=(), html=False):
        fields = {'chat_id': self.owner, 'message_id': message, 'text': text,
                  'reply_markup': {'inline_keyboard': rows}}
        if html:
            fields['parse_mode'] = 'HTML'
        self.telegram('editMessageText', fields)

    def refresh(self, message, note):
        self.pending.pop(message, None)
        self.show(message, note + '\n\n' + self.jobs.listing(self.owner, True), self.buttons(), html=True)

    def prompt(self, message, pending, text, options):
        pending.nonce = secrets.token_urlsafe(9)
        self.pending[message] = pending
        if len(self.pending) > 20:
            self.pending.pop(next(iter(self.pending)))
        rows = [[{'text': label, 'callback_data': f'rm:{action}:{pending.nonce}'}]
                for action, label in options + [('cancel', '取消')]]
        self.show(message, text, rows)

    def click(self, message, action, arg):
        with self.lock:
            if action == 'remove':
                rowid, _, added = arg.partition(':')
                records = self.jobs.run_sql('SELECT * FROM jobs WHERE rowid=? AND added=? AND chat=?',
                                            (rowid, added, self.owner))
                if not records or records[0]['state'] not in ('done', 'failed', 'unknown'):
                    self.refresh(message, '记录已变化，请重新选择。')
                    return
                row = records[0]
                options = [('local', '仅删除历史记录')]
                if self.jobs.drive and row['state'] == 'done' and btih(row['key']):
                    options.append(('cloud', '删除记录并将下载内容移入 115 回收站'))
                self.prompt(message, Pending(row['key'], row['added'], ''),
                            '请选择删除范围\n' + row['name'][:220] + '\n\n不会删除已移至其他目录的媒体。', options)
                return
            choice, _, nonce = arg.partition(':')
            pending = self.pending.get(message)
            if not pending:
                self.refresh(message, '确认已失效。')
                return
            if nonce != pending.nonce:
                return
            self.pending.pop(message)
            if choice == 'cancel':
                self.refresh(message, '已取消，未删除。')
                return
            identity = (self.owner, pending.key, pending.added)
            records = self.jobs.run_sql('SELECT * FROM jobs WHERE chat=? AND key=? AND added=?', identity)
            if not records or records[0]['state'] not in ('done', 'failed', 'unknown'):
                self.refresh(message, '记录已变化，未执行。')
                return
            row = records[0]
            if pending.step == 'choose' and choice in ('local', 'cloud'):
                pending.step = choice
                if choice == 'local':
                    text = '仅删除 HongyuBot 的这条下载记录？\n' + row['name'][:220] + '\n115 文件和 Emby 媒体不变。'
                    label = '确认仅删记录'
                else:
                    self.show(message, '正在核对 115 原下载目录和文件 ID，尚未删除…')
                    try:
                        fid = job_file(self.jobs, self.owner, pending.key)
                        pending.target = inspect_target(self.jobs.drive, fid)
                        recycle_ids(self.jobs.drive, pending.target)
                    except Exception as exc:
                        self.failure(message, exc)
                        return
                    text = ('确认将以下内容移入 115 回收站，并删除本条历史？\n' + row['name'][:220]
                            + '\n\n' + pending.target.describe() + '\n\n不清空回收站，不处理其他位置。')
                    label = '确认移入回收站并删记录'
                self.prompt(message, pending, text, [('confirm', label)])
                return
            if choice != 'confirm' or pending.step not in ('local', 'cloud'):
                self.refresh(message, '操作已失效，未执行。')
                return
            if pending.step == 'cloud':
                if not pending.target or pending.target.item.id != row['file_id'] or row['state'] != 'done':
                    self.refresh(message, '下载目标已变化，未执行。')
                    return
                self.show(message, '正在复核文件并检查回收站，请勿重复操作…')
                try:
                    recycle(self.jobs.drive, pending.target)
                except Exception as exc:
                    self.failure(message, exc)
                    return
            with self.jobs.lock:
                self.jobs.run_sql("DELETE FROM jobs WHERE chat=? AND key=? AND added=? AND state IN ('done','failed','unknown')",
                                  identity)
            if self.organizer:
                for mid, session in list(self.organizer.sessions.items()):
                    if session.key == pending.key:
                        self.organizer.sessions.pop(mid)
            note = '已移入 115 回收站，历史记录已删除。' if pending.target else '已删除历史记录，115 文件未改动。'
            self.refresh(message, note)

    def failure(self, message, exc):
        if isinstance(exc, Review):
            reason = str(exc)
        else:
            log.warning('history removal: %s', type(exc).__name__)
            reason = '115 核验失败，已保留记录，请先核对网盘。'
        self.show(message, reason + '\n请使用 /history 返回下载历史。')
