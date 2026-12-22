"""Build an immutable 115 move plan, then apply only that confirmed plan."""
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath as Path
import re
import time

from downloads import btih, remote_state
from tmdb import plan_names


class Review(Exception):
    pass


VIDEO = {'.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.m2ts', '.webm'}
SUBS = {'.ass', '.ssa', '.srt', '.vtt', '.sup', '.sub', '.idx'}
EXTRAS = ('CDs', 'SPs', 'Scans')
ROOT = Path('/')


@dataclass(frozen=True)
class File:
    id: str
    name: str
    folder: bool

    @property
    def video(self):
        return not self.folder and Path(self.name).suffix.lower() in VIDEO


def check_name(name):
    if not name or name in ('.', '..') or '/' in name or '\x00' in name:
        raise Review('目录或文件名无法安全识别。')
    return name


class ListingChanged(Review):
    """A paginated listing shifted while being read."""


class Tree:
    """Short-lived listing cache. Missing leaf folders are virtual until approval."""
    def __init__(self, drive):
        self.drive = drive
        self.cache = {}
        self.ids = {ROOT: '0'}

    def read(self, fid):
        # A just-completed move can invalidate the second page. Discard all
        # partial results and retry only the list, never the preceding write.
        for delay in (0, 1, 2):
            if delay:
                time.sleep(delay)
            try:
                return self._read_pages(fid)
            except ListingChanged:
                if delay == 2:
                    raise

    def _read_pages(self, fid):
        result = {}
        total = None
        while True:
            page = self.drive.call('ufile/files', envelope=True, query={
                'cid': fid, 'offset': len(result), 'limit': 500, 'cur': 1, 'show_dir': 1})
            rows = page['data']
            if str(page['cid']) != fid or not isinstance(rows, list):
                raise Review('目录身份或列表响应异常，请重新预览。')
            if int(page['offset']) != len(result) or (total is not None and int(page['count']) != total):
                raise ListingChanged('分页结果持续变化，请重新预览。')
            total = int(page['count'])
            for r in rows:
                name = check_name(r['fn'])
                if str(r['pid']) != fid or not str(r['fid']).isdigit() or str(r['fc']) not in ('0', '1'):
                    raise Review('文件身份不明确，请核对目录。')
                if name in result:
                    raise ListingChanged('分页出现重名或重复文件，请重新预览。')
                result[name] = File(str(r['fid']), name, str(r['fc']) == '0')
            if len(result) == total:
                return result
            if not rows or len(result) > total:
                raise ListingChanged('目录列表不完整，已停止。')

    def folder(self, path):
        if not path.is_absolute() or '..' in path.parts or path.anchor != '/':
            raise Review('请确认绝对路径。')
        if path not in self.ids:
            item = self.list(path.parent).get(path.name)
            if item and not item.folder:
                raise Review(f'{path} 已有同名文件。')
            self.ids[path] = item.id if item else None
        return self.ids[path]

    def list(self, path):
        if path not in self.cache:
            fid = self.folder(path)
            self.cache[path] = self.read(fid) if fid else {}
        return self.cache[path]

    def ensure(self, path):
        if self.folder(path):
            return self.ids[path]
        parent = self.ensure(path.parent)
        if path.name in self.read(parent):
            raise Review(f'{path} 刚刚出现，请重新预览。')
        self.drive.call('folder/add', form={'pid': parent, 'file_name': path.name})
        self.cache[path.parent] = self.read(parent)
        self.ids.pop(path, None)
        self.cache.pop(path, None)
        fid = self.folder(path)
        if not fid or self.list(path):
            raise Review(f'新目录 {path} 未能核实。')
        return fid


def job_file(jobs, chat, key):
    rows = jobs.run_sql("SELECT * FROM jobs WHERE chat=? AND key=? AND state='done'", (chat, key))
    if not rows or not btih(key):
        raise Review('未找到对应的已完成任务。')
    if rows[0]['file_id']:
        return rows[0]['file_id']
    # Older records predate file_id. Never infer a source directory from a release name.
    hashes = {key, rows[0]['remote_hash']} - {None, ''}
    for page in range(1, 4):
        tasks, pages = jobs.drive.task_page(page)
        for task in tasks:
            if btih(task.get('info_hash')) in hashes or btih(task.get('url')) in hashes:
                fid = str(task.get('file_id') or '')
                if remote_state(task)[0] == 'done' and fid.isdigit():
                    jobs.run_sql('UPDATE jobs SET file_id=? WHERE key=? AND chat=?', (fid, key, chat))
                    return fid
        if page >= pages:
            break
    raise Review('近期 115 任务中未找到原文件 ID，不按标题猜测目录。')


@dataclass(frozen=True)
class Source:
    item: File
    path: Path
    videos: tuple
    subtitles: tuple
    extras: tuple


def locate(tree, fid):
    base = Path(tree.drive.folder)
    item = next((f for f in tree.list(base).values() if f.id == fid), None)
    if not item:
        raise Review('原文件已移动，或不在云下载目录。')
    path = base / item.name if item.folder else base
    files = list(tree.list(path).values()) if item.folder else [item]
    videos = tuple(sorted((f for f in files if f.video), key=lambda f: f.name))
    subs = tuple(f for f in files if not f.folder and Path(f.name).suffix.lower() in SUBS)
    extras = tuple(k for k in EXTRAS if any(f.folder and f.name == k for f in files))
    # The original release folder can be empty after a successful sort. Keep
    # it selectable so the user can inspect the target without replaying it.
    if not item.folder and not videos:
        raise Review('未找到可整理的正片。')
    return Source(item, path, videos, subs, extras)


def search_title(source):
    title = source.item.name if source.item.folder else Path(source.item.name).stem
    title = re.sub(r'\[[^\]]*\]|【[^】]*】', ' ', title)
    title = re.split(r'(?i)(?:^|[ ._-])(?:S\d{1,2}(?:E\d+)?|Season\s*\d+|\d{3,4}p|BluRay|WEB-DL)\b', title)[0]
    title = re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', title)
    return ' '.join(title.replace('.', ' ').replace('_', ' ').split()).strip(' -')


def library_target(tree, work, season):
    tv = work.kind == 'tv'
    base = ROOT / ('Anime' if tv else 'Film')
    if not tree.folder(base):
        raise Review(f'缺少现有媒体库 {base}，请先确认挂载。')
    stem = f'{work.title}.{work.year}' if tv else f'{work.title} ({work.year})'
    match = {stem.casefold(), f'{work.title} ({work.year})'.casefold(),
             f'{work.title} ({work.year}) {{tmdbid-{work.id}}}'.casefold()}
    folders = [f.name for f in tree.list(base).values() if f.folder and f.name.casefold() in match]
    if len(folders) > 1:
        raise Review('发现多个同作品目录，不能自动确定目标。')
    path = base / (folders[0] if folders else stem)
    if tv:
        options = ['Specials' if not season else f'Season {season}', f'S{season:02d}', f'Season {season:02d}']
        hits = {name for name in tree.list(path) if name.casefold() in {k.casefold() for k in options}}
        if len(hits) > 1:
            raise Review('存在多个同季目录，请先确认。')
        path /= next(iter(hits), options[0])
    return path


@dataclass(frozen=True)
class Move:
    item: File
    src: Path
    dst: Path
    name: str
    group: str


@dataclass(frozen=True)
class Plan:
    moves: tuple
    folders: tuple
    conflicts: tuple
    target: Path
    unmatched: int
    policy: str


def build(tree, source, work, season, numbers, edition, choices, policy='ask'):
    target = library_target(tree, work, season)
    actions, conflicts = [], []
    existing = tree.list(target)
    unmatched = set(source.subtitles)
    if source.videos and policy != 'skip':
        names = plan_names(work, [f.name for f in source.videos], season, numbers, edition, existing)
        for video, rename in zip(source.videos, names):
            dest = Path(rename.target)
            code = re.search(r'S\d+E\d+$', dest.stem) if work.kind == 'tv' else None
            old = [f for f in existing.values() if f.video and (
                work.kind == 'movie' or Path(f.name).stem.casefold() == dest.stem.casefold()
                or (code and re.search(r'(?i)(?<![a-z0-9])' + code[0] + r'(?!\d)', f.name)))]
            if old:
                conflicts.extend(old)
                if policy == 'backup':
                    if len(old) != 1 or Path(old[0].name).stem.casefold() != dest.stem.casefold():
                        raise Review('原版本名称或数量不明确，不能替换。请选择保留两版或跳过。')
                    archive = Path(tree.drive.folder) / '旧版' / target.relative_to(ROOT)
                    actions.append(Move(old[0], target, archive, old[0].name, '备份原正片'))
                elif policy == 'both':
                    dest = Path(dest.stem + ' - 新版' + dest.suffix)
            actions.append(Move(video, source.path, target, dest.name, '正片'))
            stem = Path(video.name).stem
            for sub in source.subtitles:
                if sub.name.casefold().startswith(stem.casefold() + '.'):
                    actions.append(Move(sub, source.path, target, dest.stem + sub.name[len(stem):], '字幕'))
                    unmatched.discard(sub)
    for kind, parent in choices.items():
        if kind not in source.extras:
            raise Review('附属目录已变化，请重新预览。')
        if kind == 'CDs':
            albums = [f for f in tree.list(source.path / kind).values() if f.folder]
            if not albums:
                raise Review('CDs 下没有专辑目录。')
            actions.extend(Move(f, source.path / kind, parent, f.name, kind) for f in albums)
        else:
            actions.append(Move(tree.list(source.path)[kind], source.path, parent, kind, kind))
    # Include directory IDs in the approval, not just mutable path strings.
    if len({a.item.id for a in actions}) != len(actions):
        raise Review('文件对应多条整理操作，请先确认文件名。')
    seen, leaving = set(), {a.item.id for a in actions if a.group == '备份原正片'}
    for a in actions:
        if a.src == a.dst or (a.dst.is_relative_to(source.path) and source.item.folder):
            raise Review('目标与下载目录重叠，请重新选择。')
        key = (a.dst, check_name(a.name).casefold())
        if key in seen:
            raise Review('同一目标出现多次，不会覆盖。')
        seen.add(key)
        hits = [f for f in tree.list(a.dst).values() if f.name.casefold() == key[1] and f.id not in leaving]
        if hits and not (policy == 'ask' and conflicts and a.group in ('正片', '字幕')):
            raise Review(f'目标已存在：{a.dst / a.name}，不会覆盖。')
        if a.name != a.item.name and a.name.casefold() in {n.casefold() for n in tree.list(a.src)}:
            raise Review(f'源目录已有同名文件：{a.name}')
    paths = {p for a in actions for path in (a.src, a.dst) for p in (path, *path.parents)}
    folders = tuple(sorted((str(p), tree.folder(p)) for p in paths))
    order = ('备份原正片', '正片', '字幕', *EXTRAS)
    actions.sort(key=lambda a: (order.index(a.group), a.name))
    return Plan(tuple(actions), folders, tuple(sorted(conflicts, key=lambda f: f.id)),
                target, len(unmatched), policy)


def apply(tree, plan, notify, verified=None):
    """Run exactly once after a fresh preview matches. No deletes or retry of writes."""
    if not plan.moves or (plan.conflicts and plan.policy not in ('backup', 'both')):
        raise Review('同集冲突尚未确认。')
    groups = defaultdict(list)
    for a in plan.moves:
        groups[(a.group, a.src, a.dst)].append(a)
    done = 0
    for (label, src, dst), batch in groups.items():
        notify(f'{label} · 正在核对 {len(batch)} 项 → {dst}')
        src_id, dst_id = tree.folder(src), tree.ensure(dst)
        current = tree.read(src_id)
        if any(current.get(a.item.name) != a.item for a in batch):
            raise Review('源文件发生变化，请重新检查。')
        if {f.casefold() for f in tree.read(dst_id)} & {a.name.casefold() for a in batch}:
            raise Review('目标出现同名文件，已停止。')
        for i, a in enumerate(batch, 1):
            if a.name != a.item.name:
                if a.name in current:
                    raise Review('源目录已有同名文件，已停止。')
                if i == 1 or i % 5 == 0:
                    notify(f'{label} · 重命名 {i}/{len(batch)}')
                tree.drive.call('ufile/update', form={'file_id': a.item.id, 'file_name': a.name})
        current = tree.read(src_id)
        if any(a.name not in current or current[a.name].id != a.item.id for a in batch):
            raise Review('文件名核验未通过，请到网盘核对。')
        if {f.casefold() for f in tree.read(dst_id)} & {a.name.casefold() for a in batch}:
            raise Review('移动前发现同名文件，已停止。')
        notify(f'{label} · 正在移动 {len(batch)} 项')
        tree.drive.call('ufile/move', form={'file_ids': ','.join(a.item.id for a in batch), 'to_cid': dst_id})
        for delay in (0, 1, 2):
            if delay:
                time.sleep(delay)
            target = tree.read(dst_id)
            if all(a.name in target and target[a.name].id == a.item.id for a in batch):
                break
        else:
            raise Review('目标文件尚未核实，请到网盘核对，不要重复操作。')
        done += len(batch)
        if verified is not None:
            verified(label, len(batch))
    return done
