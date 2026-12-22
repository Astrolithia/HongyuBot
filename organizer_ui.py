"""Private Telegram organizer. Buttons are short, one-use references to a preview."""
from collections import Counter
from dataclasses import dataclass, field
import logging
import secrets
import threading

from organize import ROOT, SUBS, Plan, Review, Source, Tree, apply, build, job_file, locate, search_title
from tmdb import TMDB, TMDBError, Work

log = logging.getLogger(__name__)


@dataclass
class Session:
    message: int
    file_id: str
    tree: Tree
    source: Source
    query: str
    options: dict = field(default_factory=dict)
    picks: dict = field(default_factory=dict)
    work: Work | None = None
    season: int | None = None
    numbers: set = field(default_factory=set)
    policy: str = 'ask'
    edition: str = ''
    plan: Plan | None = None
    mode: str = ''
    posters: tuple = ()
    key: str = ''
    verified: list = field(default_factory=list)

    def preview(self, tree):
        return build(tree, locate(tree, self.file_id), self.work, self.season,
                     self.numbers, self.edition, self.picks, self.policy)


class Organizer:
    def __init__(self, jobs, owner, telegram, library=None):
        self.library = library
        self.jobs = jobs
        self.owner = owner
        self.telegram = telegram
        self.lock = threading.Lock()
        self.sessions = {}

    def send(self, text):
        return self.telegram('sendMessage', {'chat_id': self.owner, 'text': text})['message_id']

    def show(self, s, text, rows=(), mode=''):
        options, keyboard = {}, []
        for row in rows:
            buttons = []
            for label, action, *args in row:
                token = secrets.token_urlsafe(8)
                options[token] = (action, args)
                buttons.append({'text': label[:60], 'callback_data': 'sort:' + token})
            if buttons:
                keyboard.append(buttons)
        fields = {'chat_id': self.owner, 'message_id': s.message, 'text': text[:3800],
                  'reply_markup': {'inline_keyboard': keyboard}}
        self.telegram('editMessageText', fields)
        s.options, s.mode = options, mode
        if not options:
            self.sessions.pop(s.message, None)

    def click(self, message, action, token):
        with self.lock:
            if action == 'org':
                message = self.send('正在核对下载目录和 TMDB 候选…')
                try:
                    fid = job_file(self.jobs, self.owner, token)
                    tree = Tree(self.jobs.drive)
                    src = locate(tree, fid)
                    s = Session(message, fid, tree, src, search_title(src), key=token)
                    if len(self.sessions) >= 8:
                        self.sessions.pop(next(iter(self.sessions)))
                    self.sessions[message] = s
                    self.candidates(s)
                except Exception as e:
                    self.sessions.pop(message, None)
                    retry = {'text': '重新读取', 'callback_data': 'org:' + token}
                    self.telegram('editMessageText', {'chat_id': self.owner, 'message_id': message,
                                                      'text': self.error(e) + '\n尚未移动文件。',
                                                      'reply_markup': {'inline_keyboard': [[retry]]}})
                return
            s = self.sessions.get(message)
            if not s:
                self.send('此预览已结束或已过期。如需再次查看，请使用 /history。')
                return
            if token not in s.options:
                return
            action, args = s.options[token]
            s.options = {}
            self.dispatch(s, action, args)

    def reply(self, msg, text):
        message = (msg.get('reply_to_message') or {}).get('message_id')
        if not message or text.startswith('/'):
            return False
        with self.lock:
            s = self.sessions.get(message)
            if not s or s.mode not in ('search', 'edition'):
                return False
            if s.mode == 'search':
                s.query = text[:160]
                self.dispatch(s, 'search', [])
            else:
                s.edition = text[:80]
                self.dispatch(s, 'preview', [])
            return True

    @staticmethod
    def error(exc):
        if isinstance(exc, (Review, TMDBError)):
            return str(exc)
        log.warning('organize: %s', type(exc).__name__)
        return '网盘、TMDB 或 Telegram 暂时不可用。'

    def dispatch(self, s, action, args):
        try:
            if action == 'cancel':
                self.show(s, '已取消整理，未移动文件。')
            elif action == 'search':
                self.candidates(s)
            elif action == 'work':
                self.choose(s, *args)
            elif action == 'season':
                s.season = args[0]
                s.numbers = TMDB.configured().episodes(s.work, s.season)
                self.preview(s)
            elif action == 'policy':
                s.policy = args[0]
                self.preview(s)
            elif action == 'edition':
                self.show(s, '请回复此消息输入电影版本名，如「加长版」。',
                          [[('不加版本', 'clear'), ('返回', 'preview')]], 'edition')
            elif action == 'browse':
                self.browse(s, *args)
            elif action == 'execute':
                self.execute(s)
            else:
                if action == 'clear':
                    s.edition = ''
                elif action == 'pick':
                    key, folder = args
                    if folder is None:
                        s.picks.pop(key, None)
                    else:
                        s.picks[key] = folder
                self.preview(s)
        except Exception as e:
            if action == 'execute':
                confirmed = '、'.join(s.verified) or '暂无已核实的批次'
                self.finish(s, '整理已停止。' + self.error(e) + '\n已核实：' + confirmed +
                            '\n未核实的操作也可能已完成。请重新预览，不会自动重试。')
            else:
                s.policy = 'ask'
                s.picks.clear()
                self.show(s, self.error(e) + '\n尚未移动文件。已重置选择。',
                          [[('重新匹配', 'search'), ('取消', 'cancel')]])

    def candidates(self, s):
        s.picks.clear()
        s.policy, s.edition = 'ask', ''
        client = TMDB.configured()
        works = []
        if s.query:
            for kind in ('tv', 'movie'):
                works.extend(client.search(kind, s.query)[:5])
        rows, posters = [], []
        for index, w in enumerate(works):
            number = '①②③④⑤⑥⑦⑧⑨⑩'[index]
            title = w.title if len(w.title) <= 24 else w.title[:23] + '…'
            label = f'{number} {w.category} · {title} ({w.year or "年份未知"})'
            if w.poster_url:
                posters.append((w.poster_url, label))
            else:
                label += ' · 无海报'
            rows.append([(f'{label} · {w.id}', 'work', w.kind, w.id)])
        prompt = '请选择 TMDB 作品' if rows else '未找到作品'
        rows.append([('取消', 'cancel')])
        text = f'{prompt} · {s.query}\n来源：{s.source.item.name}\n源目录剩余正片 {len(s.source.videos)} 个。可回复此消息改用其他片名。'
        if posters:
            text += '\n海报与按钮按相同编号对应。' if self.send_posters(s, tuple(posters)) else '\n海报加载失败，仍可按类型和年份选择。'
        self.show(s, text, rows, 'search')

    def send_posters(self, s, posters):
        # Keep the original selection message (and its one-use callbacks) independent
        # from the album. Telegram albums don't accept an inline keyboard.
        if s.posters == posters:
            return True
        fields = {'chat_id': self.owner, 'disable_notification': True}
        try:
            if len(posters) == 1:
                url, label = posters[0]
                self.telegram('sendPhoto', {**fields, 'photo': url, 'caption': label})
            else:
                media = [{'type': 'photo', 'media': url} for url, _ in posters]
                # Only the first caption is shown below a grouped album on some clients.
                media[0]['caption'] = '海报顺序 · TMDB\n' + '\n'.join(label for _, label in posters)
                self.telegram('sendMediaGroup', {**fields, 'media': media})
        except Exception as exc:
            log.warning('TMDB posters: %s', type(exc).__name__)
            return False
        s.posters = posters
        return True

    def choose(self, s, kind, work_id, offset=0):
        s.work, seasons = TMDB.configured().details(kind, work_id)
        s.season, s.numbers = None, set()
        if kind == 'movie':
            self.preview(s)
            return
        rows = [[(f'第 {i["season_number"]} 季 · {i["episode_count"]} 集', 'season', i['season_number'])]
                for i in seasons[offset:offset + 10]]
        rows.append([(label, 'work', kind, work_id, pos) for label, pos in
                     [('上一页', offset - 10), ('下一页', offset + 10)] if 0 <= pos < len(seasons)])
        rows.append([('重新匹配', 'search'), ('取消', 'cancel')])
        self.show(s, f'{s.work.title} ({s.work.year}) · TMDB {work_id}\n请选择季度（源目录剩余正片 {len(s.source.videos)} 个）', rows)

    def preview(self, s):
        s.plan = p = s.preview(s.tree)
        counts = Counter(a.group for a in p.moves)
        existing = list(s.tree.list(p.target).values())
        videos_here = sum(f.video for f in existing)
        subs_here = sum(not f.folder and f.name.lower().endswith(tuple(SUBS)) for f in existing)
        text = [f'{s.work.title} ({s.work.year}) · TMDB {s.work.id}', f'来源：{s.source.path}',
                f'目标：{p.target}', f'目标已有：正片 {videos_here} · 字幕 {subs_here}',
                f'本次待移动：正片 {counts["正片"]} · 字幕 {counts["字幕"]}']
        videos = [a.name for a in p.moves if a.group == '正片']
        if videos:
            text.append(videos[0] + (' … ' + videos[-1] if len(videos) > 1 else ''))
        if counts['CDs']:
            text.append('将移动专辑文件夹：' + '、'.join(a.name for a in p.moves if a.group == 'CDs'))
        if p.unmatched:
            text.append(f'{p.unmatched} 个未配对字幕保留原位')
        rows = []
        if p.conflicts:
            text.append(f'已有 {len(p.conflicts)} 个相同集号或电影版本。')
            if s.policy == 'backup':
                text.append('先将原正片移至：' + str(next(a.dst for a in p.moves if a.group == '备份原正片'))
                            + '\n已有字幕不动，需另核对时间轴。')
            elif s.policy == 'both':
                text.append('新文件加「 - 新版」后缀，原版不动。Emby 不一定合并显示。')
            rows.append([('替换并备份原片', 'policy', 'backup'), ('保留两版', 'policy', 'both')])
            rows.append([('跳过正片和字幕', 'policy', 'skip')])
        elif s.policy == 'skip':
            text.append('已跳过正片和字幕')
            rows.append([('重新选择正片', 'policy', 'ask')])
        if s.work.kind == 'movie':
            rows.append([('指定电影版本', 'edition')])
        for key in s.source.extras:
            src = s.source.path / key
            size = sum(i.folder for i in s.tree.list(src).values()) if key == 'CDs' else len(s.tree.list(src))
            if key == 'CDs' and not size:
                text.append('CDs：无待移动的专辑目录')
                continue
            label = f'{size} 个专辑目录' if key == 'CDs' else f'{size} 个直接子项'
            dest = s.picks.get(key)
            text.append(f'{key}（{label}）→ ' + (str(dest if key == 'CDs' else dest / key) if dest else '保持原位'))
            rows.append([(f'{key} · 选择位置', 'browse', key, ROOT, 0), ('保持原位', 'pick', key, None)])
        if p.moves and not (p.conflicts and s.policy == 'ask'):
            if self.library and any(a.group == '正片' for a in p.moves):
                text.append('确认后将同步本次正片及字幕，并通知 Emby 扫描。')
            rows.append([(f'确认执行 · {len(p.moves)} 项', 'execute')])
        if not p.moves:
            text.append('本次未选择任何移动操作。')
        rows.append([('重新匹配', 'search'), ('取消', 'cancel')])
        content = '\n'.join(text)
        if len(content.encode('utf-16-le')) > 7400:
            raise Review('预览过长，无法完整确认，请减少本次选择。')
        self.show(s, content, rows)

    def browse(self, s, key, path, offset):
        src = s.source.path
        folders = sorted(i.name for i in s.tree.list(path).values()
                         if i.folder and not (path / i.name).is_relative_to(src))
        rows = []
        if path == ROOT:
            if key == 'CDs' and 'Music' in folders:
                rows.append([('专辑直接移至 /Music', 'pick', key, ROOT / 'Music')])
            elif key != 'CDs' and 'Resources' in folders:
                dst = ROOT / 'Resources' / f'{s.work.title}.{s.work.year}'
                rows.append([(f'放至 {dst}/{key}', 'pick', key, dst)])
        else:
            rows.append([('选用当前目录', 'pick', key, path), ('上一级', 'browse', key, path.parent, 0)])
        rows.extend([('📁 ' + name, 'browse', key, path / name, 0)] for name in folders[offset:offset + 8])
        rows.append([(label, 'browse', key, path, pos) for label, pos in
                     [('上一页', offset - 8), ('下一页', offset + 8)] if 0 <= pos < len(folders)])
        rows.append([('保持原位', 'pick', key, None), ('返回预览', 'preview')])
        what = '只移动 CDs 内的各专辑文件夹' if key == 'CDs' else f'将整个 {key} 文件夹移入所选目录'
        self.show(s, f'{what}\n当前位置：{path}\n选择后返回预览，不立即执行。', rows)

    def finish(self, s, text):
        # This button always starts a new read-only preview, never an old action.
        self.sessions.pop(s.message, None)
        button = {'text': '重新预览', 'callback_data': 'org:' + s.key}
        self.telegram('editMessageText', {'chat_id': self.owner, 'message_id': s.message,
                                          'text': text, 'reply_markup': {'inline_keyboard': [[button]]}})

    def execute(self, s):
        # Tokens are consumed before the first write. Never auto-resume an interrupted move.
        self.sessions.pop(s.message, None)
        self.show(s, '正在重新核对源文件、目标目录及冲突…')
        tree = Tree(self.jobs.drive)
        if s.preview(tree) != s.plan:
            self.finish(s, '文件或目标已变化，未执行。请重新预览。')
            return

        def progress(text):
            try:
                self.show(s, text)
            except Exception as exc:
                log.warning('organize progress: %s', type(exc).__name__)

        total = apply(tree, s.plan, progress, lambda group, n: s.verified.append(f'{group} {n} 项'))
        destinations = '\n'.join(sorted({str(a.dst) for a in s.plan.moves}))
        summary = f'✅ 115 整理完成 · 已核对 {total} 项\n{s.work.title}\n{destinations}'
        if not self.library or not any(a.group == '正片' for a in s.plan.moves):
            reason = '未配置 OpenStrm 自动入库。' if not self.library else '本次无正片变动，不触发扫描。'
            self.finish(s, summary + '\n' + reason)
            return

        def notify(status, url=None):
            rows = [[{'text': '重新预览', 'callback_data': 'org:' + s.key}]]
            if url:
                rows.insert(0, [{'text': '▶ 在 Emby 中播放', 'url': url}])
            self.telegram('editMessageText', {'chat_id': self.owner, 'message_id': s.message,
                                               'text': summary + '\n\n' + status,
                                               'reply_markup': {'inline_keyboard': rows}})

        # Leave the organizer lock free during the potentially slow Emby scan.
        try:
            self.library.submit(s.plan, s.work, notify)
        except Exception as exc:
            log.warning('library queue: %s', type(exc).__name__)
            self.finish(s, summary + '\n自动入库尚未开始，无需重复移动文件。')
