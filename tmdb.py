"""Read-only TMDB lookups and proposed media names. No cloud filesystem writes."""
import argparse
from dataclasses import dataclass
from getpass import getpass
import http.client
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode


class TMDBError(Exception):
    pass


def credential_path():
    return Path(os.getenv('DATA_DIR', '/data')) / 'tmdb.key'


def component(value):
    text = re.sub(r'[\x00-\x1f\x7f]', '', value).strip().rstrip('. ')
    text = text.translate(str.maketrans('/\\:*?"<>|', '／＼：＊？＂＜＞｜'))
    if not text:
        raise TMDBError('缺少可用名称，请手动确认。')
    return text


@dataclass(frozen=True)
class Work:
    kind: str
    id: int
    title: str
    year: str
    poster_url: str = ''
    animation: bool = False

    @property
    def category(self):
        return ('动画' if self.animation else '') + ('剧集' if self.kind == 'tv' else '电影')

    @classmethod
    def parse(cls, kind, data):
        title, date = ('name', 'first_air_date') if kind == 'tv' else ('title', 'release_date')
        value = data.get(date) or ''
        year = value[:4] if re.fullmatch(r'[12]\d{3}-\d\d-\d\d', value) else ''
        # Search responses use genre_ids; detail responses use genres.
        genres = data.get('genre_ids') or [g.get('id') for g in data.get('genres') or []]
        poster = data.get('poster_path') or ''
        url = ''
        if isinstance(poster, str) and re.fullmatch(r'/[A-Za-z0-9_-]+[.](?:jpg|jpeg|png)', poster, re.I):
            url = 'https://image.tmdb.org/t/p/w342' + poster
        return cls(kind, int(data['id']), component(data.get(title) or ''), year, url, 16 in genres)


@dataclass(frozen=True)
class Rename:
    original: str
    target: str
    conflict: bool


class TMDB:
    def __init__(self, credential):
        self._credential = credential.strip()
        if not self._credential or not self._credential.isascii() or not self._credential.isprintable():
            raise TMDBError('凭证格式不正确。')

    @classmethod
    def configured(cls):
        try:
            return cls(credential_path().read_text())
        except FileNotFoundError:
            raise TMDBError('尚未配置 TMDB，请先运行 --import-key。') from None

    def install(self):
        if not self._get('configuration').get('images', {}).get('secure_base_url'):
            raise TMDBError('TMDB 配置响应无效，未保存。')
        path = credential_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile('w', dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(self._credential)
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def _get(self, endpoint, **params):
        headers = {'Accept': 'application/json'}
        if re.fullmatch(r'[a-fA-F0-9]{32}', self._credential):
            params['api_key'] = self._credential
        else:
            headers['Authorization'] = 'Bearer ' + self._credential
        path = '/3/' + endpoint
        if params:
            path += '?' + urlencode(params)
        # No redirects; never log query strings, headers or remote error bodies.
        conn = http.client.HTTPSConnection('api.themoviedb.org', timeout=10)
        try:
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            if response.status in (401, 403):
                raise TMDBError('TMDB 授权失败，请核对 API Key 或 API Read Access Token。')
            if response.status != 200:
                raise TMDBError(f'TMDB 请求失败（HTTP {response.status}）。')
            data = json.loads(response.read())
            if not isinstance(data, dict):
                raise TMDBError('TMDB 响应无效。')
            return data
        except (OSError, http.client.HTTPException, ValueError):
            raise TMDBError('TMDB 网络或响应异常，请稍后重试。') from None
        finally:
            conn.close()

    def search(self, kind, query):
        if kind not in ('tv', 'movie') or not query.strip():
            raise TMDBError('请选择剧集或电影并提供片名。')
        data = self._get('search/' + kind, language='zh-CN', query=query.strip())
        return [Work.parse(kind, item) for item in data['results']]

    def details(self, kind, work_id):
        if kind not in ('tv', 'movie') or not isinstance(work_id, int) or work_id < 1:
            raise TMDBError('请确认作品类型和 TMDB ID。')
        data = self._get(f'{kind}/{work_id}', language='zh-CN')
        work = Work.parse(kind, data)
        if work.id != work_id or not work.year:
            raise TMDBError('作品或年份不明确，暂不生成文件名。')
        return work, data.get('seasons', [])

    def episodes(self, work, season):
        detail = self._get(f'tv/{work.id}/season/{season}', language='zh-CN')
        if detail.get('season_number') != season:
            raise TMDBError('季度不符，请手动确认。')
        return {ep['episode_number'] for ep in detail['episodes']}

    def preview(self, kind, work_id, files, *, season=None, edition='', existing=()):
        if kind not in ('tv', 'movie') or not isinstance(work_id, int) or work_id < 1:
            raise TMDBError('请确认作品类型和 TMDB ID。')
        if kind == 'tv' and (not isinstance(season, int) or season < 0 or edition):
            raise TMDBError('剧集需指定季度，版本字段只用于电影。')
        if kind == 'movie' and (season is not None or len(files) != 1):
            raise TMDBError('每次预览一部电影，无需指定季度。')
        work, _ = self.details(kind, work_id)
        numbers = self.episodes(work, season) if kind == 'tv' else set()
        return work, plan_names(work, files, season, numbers, edition, existing)


def episode(stem, season):
    # Only explicit SxxEyy or one [xx] as used by VCB; never infer from file order.
    explicit = re.findall(r'(?i)(?<![a-z0-9])S(\d{1,3})E(\d{1,4})(?!\d)', stem)
    bracket = re.findall(r'\[(\d{1,3})\]', stem)
    if len(explicit) == 1 and not re.search(r'(?i)E\d+(?:E\d|\s*[-~+]\s*E?\d)', stem):
        s, e = map(int, explicit[0])
        if s == season and all(int(n) == e for n in bracket):
            return e
    if not explicit and len(bracket) == 1 and not re.search(r'(?i)S\d+E\d+', stem):
        return int(bracket[0])
    raise TMDBError('集号或季度不明确，请手动确认。')


def plan_names(work, files, season, numbers, edition, existing):
    """Main features only. A conflict requires a decision, never an overwrite."""
    occupied = {Path(f).stem.casefold() for f in existing}
    planned = set()
    result = []
    for filename in files:
        src = Path(filename)
        if src.name != filename or src.suffix.lower() not in ('.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.m2ts', '.webm'):
            raise TMDBError('请只提供正片文件名。')
        if work.kind == 'tv':
            number = episode(src.stem, season)
            if number not in numbers:
                raise TMDBError('TMDB 本季未找到对应集号，请确认分季。')
            stem = f'{work.title}.{work.year}.S{season:02d}E{number:02d}'
        else:
            stem = f'{work.title} ({work.year})'
            if edition.strip():
                stem += ' - ' + component(edition)
        key = stem.casefold()
        if key in planned:
            raise TMDBError('多个源文件指向同一目标，请确认版本。')
        planned.add(key)
        result.append(Rename(filename, stem + src.suffix, key in occupied))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='TMDB 授权、候选查询与只读命名预览')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--import-key', action='store_true')
    mode.add_argument('--search', metavar='TITLE')
    mode.add_argument('--preview', type=int, metavar='TMDB_ID')
    parser.add_argument('--type', choices=['tv', 'movie'])
    parser.add_argument('--season', type=int)
    parser.add_argument('--edition', default='')
    parser.add_argument('files', nargs='*')
    args = parser.parse_args(argv)
    try:
        if args.import_key:
            if not sys.stdin.isatty():
                raise TMDBError('请在交互式终端中导入凭证。')
            TMDB(getpass('TMDB API Key 或 API Read Access Token（输入隐藏）: ')).install()
            print('导入完成，已验证 TMDB 读取权限。')
        elif args.search is not None:
            matches = TMDB.configured().search(args.type, args.search)
            if not matches:
                print('未找到候选，请尝试中文名、原名或 TMDB ID。')
            for item in matches:
                print(item.id, item.title, item.year or '年份未知')
        else:
            if not args.files:
                raise TMDBError('请提供待预览的正片文件名。')
            _, names = TMDB.configured().preview(args.type, args.preview, args.files,
                                                  season=args.season, edition=args.edition)
            for name in names:
                print(name.original, '→', name.target)
        return 0
    except TMDBError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, EOFError, ValueError, TypeError, KeyError):
        print('配置或数据异常，操作未完成。', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
