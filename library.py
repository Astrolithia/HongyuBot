"""Index only the confirmed primary media. No drive writes or library-wide scans."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import PurePosixPath as Path
import re
import time
from urllib.parse import urlencode

log = logging.getLogger(__name__)


class Unverified(Exception):
    pass


class Library:
    def __init__(self, endpoint, token, root, request, emby, post, link):
        self.endpoint = endpoint
        self.token = token
        self.root = Path(root)
        self.request = request
        self.emby = emby
        self.post = post
        self.link = link
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='library')

    @classmethod
    def configured(cls, request, emby, post, link):
        endpoint, token = os.getenv('OPENSTRM_SYNC_URL'), os.getenv('OPENSTRM_SYNC_TOKEN')
        if endpoint and token:
            return cls(endpoint, token, os.getenv('EMBY_MEDIA_ROOT', '/media/AutoFilm'), request, emby, post, link)
        return None

    def sync(self, plan):
        files = [a.name for a in plan.moves if a.dst == plan.target and a.group in ('正片', '字幕')]
        payload = {'target': str(plan.target), 'files': files}
        status, body = self.request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode(),
                                    headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.token},
                                    timeout=240, fresh=True)
        if status != 200:
            raise Unverified('OpenStrm 正在同步，请稍后核对。' if status == 409 else
                             'OpenStrm 未确认同步，请核对目标文件及服务状态。')
        result = json.loads(body)
        if any(result.get(k) != v for k, v in payload.items()):
            raise Unverified('OpenStrm 返回的目录或文件清单不一致。')

    def items(self, **query):
        result = self.emby('/Items', Recursive='true', Fields='Path,ProviderIds,MediaSources', **query)
        return result['Items']

    def find(self, kind, path):
        rows = [r for r in self.items(IncludeItemTypes=kind, Path=str(path), Limit=3)
                if r.get('Path') == str(path) and r.get('Type') == kind]
        return rows[0] if len(rows) == 1 else None

    def scan(self, tv, folder, paths):
        # Existing series: refresh its subtree. New shows/movies must notify the
        # monitor by path, as they have no item ID yet. Never refresh a library.
        existing = self.find('Series', folder.parent) if tv else self.find('Movie', paths[0])
        if existing:
            params = urlencode({'Recursive': 'true', 'MetadataRefreshMode': 'Default',
                                'ImageRefreshMode': 'Default', 'ReplaceAllMetadata': 'false',
                                'ReplaceAllImages': 'false'})
            self.post('/Items/' + str(existing['Id']) + '/Refresh?' + params, {})
        else:
            self.post('/Library/Media/Updated', {'Updates': [
                {'Path': str(p), 'UpdateType': 'Created'} for p in paths]})

    @staticmethod
    def matches(item, work):
        return str((item.get('ProviderIds') or {}).get('Tmdb', '')) == str(work.id)

    @staticmethod
    def has_source(item, local, source):
        sources = item.get('MediaSources') or []
        return (item.get('Path') == str(local) and any(s.get('Path') == str(source) for s in sources)
                or any(s.get('Path') == str(source) for s in sources if s.get('Type') == 'Grouping'))

    def verify(self, work, folder, expected):
        if work.kind == 'tv':
            series = self.find('Series', folder.parent)
            if not series or not self.matches(series, work):
                return 0, None
            rows = self.items(IncludeItemTypes='Episode', ParentId=series['Id'])
            item_id = series['Id']
        else:
            rows = self.items(IncludeItemTypes='Movie', AnyProviderIdEquals=f'Tmdb.{work.id}')
            item_id = None
        count = 0
        for local, src in expected.items():
            matches = [r for r in rows if self.has_source(r, local, src)]
            if len(matches) != 1:
                continue
            item = matches[0]
            if work.kind == 'tv':
                code = re.search(r'S(\d+)E(\d+)(?: - 新版)?$', local.stem, re.I)
                if (not code or item.get('Type') != 'Episode' or item.get('SeriesId') != item_id
                        or (item.get('ParentIndexNumber'), item.get('IndexNumber')) != tuple(map(int, code.groups()))):
                    continue
            else:
                if item.get('Type') != 'Movie' or not self.matches(item, work):
                    continue
                item_id = item['Id']
            count += 1
        return count, item_id

    def submit(self, plan, work, notify):
        return self.worker.submit(self.run, plan, work, notify)

    def run(self, plan, work, notify):
        def show(text, url=None):
            try:
                notify(text, url)
            except Exception as exc:
                log.warning('library message: %s', type(exc).__name__)

        videos = [a.name for a in plan.moves if a.group == '正片' and a.dst == plan.target]
        if not videos:
            return
        folder = self.root / plan.target.relative_to('/')
        expected = {(folder / f).with_suffix('.strm'): Path('/115') / plan.target.relative_to('/') / f for f in videos}
        phase = 'OpenStrm 同步'
        try:
            if len(expected) != len(videos):
                raise Unverified('同名正片对应同一个 STRM，无法确认入库。')
            show('正在同步本次正片和字幕到 OpenStrm…')
            self.sync(plan)
            phase = 'Emby 扫描'
            show('✅ OpenStrm 已核对索引和字幕\n正在通知 Emby 扫描…')
            self.scan(work.kind == 'tv', folder, list(expected))
            phase = 'Emby 入库核验'
            start = time.monotonic()
            last = None
            while True:
                count, item_id = self.verify(work, folder, expected)
                if count == len(expected) and item_id:
                    phase = 'Emby 播放入口'
                    show(f'✅ Emby 已入库 · 正片 {count}/{count}', self.link(item_id))
                    return
                if time.monotonic() - start >= 180:
                    raise Unverified(f'Emby 仅核实 {count}/{len(expected)}，请稍后核对路径、TMDB 匹配和集数。')
                if last != count:
                    show(f'✅ OpenStrm 同步完成\n等待 Emby 入库 · 已核实 {count}/{len(expected)}')
                    last = count
                time.sleep(4 if time.monotonic() - start < 20 else 10)
        except Unverified as exc:
            show('⚠️ ' + str(exc) + '\n无需重复移动文件。')
        except Exception as exc:
            log.warning('%s: %s', phase, type(exc).__name__)
            show(f'⚠️ {phase}未能确认，请稍后核对。无需重复移动文件。')
