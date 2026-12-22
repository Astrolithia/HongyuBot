"""Track one 115 task per BTIH. OpenList IDs are a separate, legacy namespace."""
import base64
from contextlib import closing
from datetime import datetime
from html import escape
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import unquote

from drive115 import Rejected

log = logging.getLogger(__name__)
FINISHED = ('done', 'failed', 'unknown')
LABEL = {
    'checking': '正在核对 115 是否已有任务', 'locating': '正在确认保存目录',
    'submitting': '正在提交到 115', 'pending': '已提交，等待 115 返回进度',
    'uncertain': '提交结果待确认，正在核对，请勿重复发送',
    'duplicate': '115 已有此任务，正在核对进度', 'running': '下载中', 'queued': '等待分配资源',
    'missing': '115 列表中暂未找到，请到云下载核对',
    'done': '✅ 已完成', 'failed': '❌ 下载失败', 'unknown': '未确认结果',
    'legacy': '旧任务 · OpenList 跟踪中', 'watch': '旧任务 · 等待文件确认',
}


def btih(value):
    text = unquote(str(value or ''))
    match = re.search(r'urn:btih:([a-z0-9]+)(?:&|$)', text, re.I)
    key = (match[1] if match else text).lower()
    if re.fullmatch('[a-z2-7]{32}', key):
        return base64.b32decode(key.upper()).hex()
    return key if re.fullmatch('[0-9a-f]{40}', key) else None


def remote_state(task):
    try:
        pct = float(task['percentDone'])
        if not math.isfinite(pct) or pct < 0:
            pct = None
    except (KeyError, ValueError, TypeError):
        pct = None
    status = str(task.get('status'))
    if status == '-1':
        return 'failed', pct
    if status == '2' or (pct is not None and pct >= 100):
        return 'done', 100
    return ('queued' if status == '0' else 'running'), pct


def status_label(row):
    label = LABEL[row['state']]
    if row['progress'] is not None:
        label += f" · {row['progress']:g}%"
    if row['detail']:
        label += ' · ' + row['detail']
    return label


def describe(row):
    return f"{status_label(row)}\n{row['name'][:180]}"


def progress_card(row):
    """Keep a short trail of confirmed stages, even when 115 finishes on the first poll."""
    state = row['state']
    seen = set(row['stages'].split())
    lines = [row['name'][:180], '', '✓ 已收到下载请求']
    if 'locating' in seen:
        lines.append('✓ 已完成查重')
    if 'submitting' in seen:
        lines.append('✓ 已确认保存目录')
    if 'existing' in seen:
        lines.append('✓ 已找到 115 原任务，未重复提交')
    elif 'duplicate' in seen and state != 'duplicate':
        lines.append('✓ 115 已有此任务，未重复添加')
    elif 'pending' in seen and state != 'pending':
        lines.append('✓ 115 已接收任务')
    elif 'uncertain' in seen and state in ('queued', 'running', 'done'):
        lines.append('✓ 已在 115 找到任务')
    if 'queued' in seen and state in ('running', 'done'):
        lines.append('✓ 已排队')
    if 'running' in seen and state == 'done':
        lines.append('✓ 已开始下载')
    current = status_label(row)
    if state == 'done':
        current = '✅ 下载完成 · 100%'
    elif state == 'running':
        current = '⬇️ ' + current
    elif state not in FINISHED:
        current = '⏳ ' + current
    return '\n'.join([*lines, current])


class Downloads:
    def __init__(self, directory, drive, telegram, organize=False):
        self.organize = organize
        self.path = Path(directory) / 'downloads.sqlite3'
        self.drive = drive
        self.telegram = telegram
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.history_page = 2
        self.run_sql('''CREATE TABLE IF NOT EXISTS jobs (
            key TEXT PRIMARY KEY, name TEXT NOT NULL, chat INTEGER NOT NULL,
            added REAL NOT NULL, state TEXT NOT NULL, progress REAL, detail TEXT DEFAULT '',
            message INTEGER, rendered TEXT, notified INTEGER NOT NULL DEFAULT 0, remote_hash TEXT,
            stages TEXT NOT NULL DEFAULT ''
        )''')
        columns = {col['name'] for col in self.run_sql('PRAGMA table_info(jobs)')}
        if 'file_id' not in columns:
            self.run_sql('ALTER TABLE jobs ADD COLUMN file_id TEXT')
        if 'stages' not in columns:
            self.run_sql("ALTER TABLE jobs ADD COLUMN stages TEXT NOT NULL DEFAULT ''")

    def run_sql(self, sql, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, args).fetchall()

    def legacy(self, records):
        for tid, rec in records.items():
            self.run_sql('''INSERT INTO jobs(key,name,chat,added,state,notified) VALUES (?,?,?,?,?,1)
                ON CONFLICT(key) DO UPDATE SET state=excluded.state
                WHERE jobs.state IN ('legacy','watch')''',
                ('ol:' + tid, rec['name'], rec['chat_id'], rec['added'],
                 'watch' if rec.get('watch') else 'legacy'))

    def legacy_end(self, tid, state):
        self.run_sql('UPDATE jobs SET state=? WHERE key=?', (state, 'ol:' + tid))

    def listing(self, chat, history=False):
        clause = '' if history else "AND state NOT IN ('done','failed','unknown')"
        rows = self.run_sql(f'SELECT * FROM jobs WHERE chat=? {clause} ORDER BY added DESC', (chat,))
        if not rows:
            return '暂无下载记录。' if history else '当前没有下载任务。'
        lines = []
        for row in rows:
            label, name = describe(row).split('\n', 1)
            stamp = datetime.fromtimestamp(row['added']).strftime('%m-%d %H:%M ') if history else ''
            lines.append(f'{stamp}{label}\n{escape(name[:90])}')
            if len(lines) == 15:
                break
        title = '最近下载' if history else '当前下载'
        return f'<b>{title} · {len(lines)}/{len(rows)}</b>\n\n' + '\n\n'.join(lines)

    def _find(self, keys, aliases=None, *, scan_history=False):
        found = {}
        aliases = aliases or {}

        def collect(rows):
            for task in rows:
                remote = btih(task.get('info_hash'))
                key = aliases.get(remote, remote)
                if key not in keys:
                    key = btih(task.get('url'))
                if key in keys:
                    found.setdefault(key, task)

        # A new BTIH is usually absent. Don't scan years of history before submitting.
        rows, pages = self.drive.task_page(1)
        collect(rows)
        if scan_history and len(found) < len(keys) and pages > 1:
            # Keep checking the live page; search one older page per poll for missing jobs.
            page = self.history_page if self.history_page <= pages else 2
            older, _ = self.drive.task_page(page)
            collect(older)
            self.history_page = page + 1 if page < pages else 2
        return found

    def _record(self, key, task, *, existing=False):
        state, pct = remote_state(task)
        fid = str(task.get('file_id') or '')
        self._mark(key, state, name=task.get('name'), progress=pct, existing=existing,
                   file_id=fid if state == 'done' and fid.isdecimal() else None)

    def _mark(self, key, state, detail='', *, name=None, progress=None, existing=False, remote_hash=None, file_id=None):
        # Keep each stage only once. Repeated polls update the percentage, not the trail.
        row, = self.run_sql('SELECT stages FROM jobs WHERE key=?', (key,))
        stages = row['stages'].split()
        if existing:
            stages.append('existing')
        if state not in stages:
            stages.append(state)
        self.run_sql('''UPDATE jobs SET name=coalesce(nullif(?, ''),name), state=?, progress=?,
            detail=?, stages=?, remote_hash=coalesce(?,remote_hash), file_id=coalesce(?,file_id) WHERE key=?''',
            (name, state, progress, detail, ' '.join(stages), remote_hash, file_id, key))

    def submit(self, chat, url, name):
        key = btih(url)
        if not key:
            return '无效的 BTIH，请检查磁力链接。'
        with self.lock:
            rows = self.run_sql('SELECT * FROM jobs WHERE key=?', (key,))
            if rows and rows[0]['state'] != 'failed':
                self.wake.set()
                return '已有记录，未重复提交。\n' + escape(describe(rows[0]))
            self.run_sql('''INSERT OR REPLACE INTO jobs(key,name,chat,added,state)
                VALUES (?,?,?,?,'checking')''', (key, name, chat, time.time()))
            self._render(key)
            try:
                remote = self._find({key}).get(key)
                if remote:
                    self._record(key, remote, existing=True)
                else:
                    self._mark(key, 'locating')
                    self._render(key)
                    folder = self.drive.folder_id()
                    # Persist before the write. Neither a timeout nor a restart replays it.
                    self._mark(key, 'submitting')
                    self._render(key)
                    try:
                        remote_hash = self.drive.submit(url, folder)
                    except Rejected as exc:
                        if exc.code != '10008':
                            raise
                        self._mark(key, 'duplicate')
                    else:
                        self._mark(key, 'pending', remote_hash=btih(remote_hash))
            except Rejected as exc:
                self._mark(key, 'failed', str(exc))
            except Exception as exc:
                log.warning('115 submit: %s', type(exc).__name__)
                row, = self.run_sql('SELECT state FROM jobs WHERE key=?', (key,))
                if row['state'] == 'submitting':
                    self._mark(key, 'uncertain')
                elif row['state'] == 'locating':
                    self._mark(key, 'failed', '目录确认失败，未提交')
                elif row['state'] == 'checking':
                    self._mark(key, 'failed', '查重失败，未提交')
            self._render(key)
            self.wake.set()

    def _render(self, key):
        row, = self.run_sql('SELECT * FROM jobs WHERE key=?', (key,))
        text = progress_card(row)
        fields = {'chat_id': row['chat'], 'text': text}
        try:
            if row['rendered'] != text:
                message = row['message']
                if message:
                    try:
                        self.telegram('editMessageText', {**fields, 'message_id': message})
                    except RuntimeError as exc:
                        if 'message to edit not found' in str(exc) or "message can't be edited" in str(exc):
                            message = None
                        elif 'message is not modified' not in str(exc):
                            raise
                if not message:
                    message = self.telegram('sendMessage', fields)['message_id']
                self.run_sql('UPDATE jobs SET message=?,rendered=? WHERE key=?', (message, text, key))
            if row['state'] in FINISHED and not row['notified']:
                # Telegram edits do not generate a notification.
                if row['state'] == 'done' and row['message']:
                    notice = {'chat_id': row['chat'], 'text': '✅ 115 下载完成：' + row['name'][:180]}
                    if self.organize:
                        notice['reply_markup'] = {'inline_keyboard': [[
                            {'text': '整理文件', 'callback_data': 'org:' + key}]]}
                    self.telegram('sendMessage', notice)
                self.run_sql('UPDATE jobs SET notified=1 WHERE key=?', (key,))
        except Exception as exc:
            log.warning('115 notification: %s', type(exc).__name__)

    def poll(self):
        with self.lock:
            rows = self.run_sql("SELECT * FROM jobs WHERE notified=0")
            active = {}
            for row in rows:
                if row['state'] in FINISHED:
                    self._render(row['key'])
                else:
                    active[row['key']] = row
            if not active:
                return 30 if rows else None
            aliases = {r['remote_hash']: k for k, r in active.items() if r['remote_hash']}
            found = self._find(active.keys(), aliases, scan_history=True)
            youngest = float('inf')
            for key, row in active.items():
                age = time.time() - row['added']
                youngest = min(youngest, age)
                if key in found:
                    self._record(key, found[key])
                elif row['state'] in ('checking', 'locating'):
                    self._mark(key, 'failed', '上次查询中断，未提交')
                elif row['state'] == 'submitting':
                    self._mark(key, 'uncertain')
                elif age > 7 * 86400:
                    self._mark(key, 'unknown', '请到 115 核对')
                elif age > 120:
                    self._mark(key, 'missing')
                self._render(key)
            return 5 if youngest < 30 else 15 if youngest < 300 else 30 if youngest < 1800 else 120

    def monitor(self):
        delay = 0
        while True:
            self.wake.wait(delay)
            self.wake.clear()
            try:
                delay = self.poll()
            except Exception as exc:
                log.warning('115 polling: %s', type(exc).__name__)
                delay = 60
