"""115 Open Platform client with device authorization or manual token import."""
import argparse
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings

PASSPORT = 'https://passportapi.115.com/open/'
API = 'https://proapi.115.com/open/'
QR_STATUS = 'https://qrcodeapi.115.com/get/status/'


class Rejected(Exception):
    """A definite negative response (as opposed to a lost HTTP response)."""
    def __init__(self, code):
        self.code = str(code)
        if self.code in ('40140116', '40140119', '40140120', '40140125', 'auth'):
            reason = '请重新授权 115'
        elif self.code in ('40140117', '429'):
            reason = '115 请求受限，请稍后再试'
        else:
            reason = f'115 拒绝请求（{self.code}）'
        super().__init__(reason)


def request(url, *, query=None, form=None, token=None, transport=None, envelope=False):
    if query:
        url += '?' + urllib.parse.urlencode(query)
    headers = {'User-Agent': 'HongyuBot/1.0'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    body = urllib.parse.urlencode(form).encode() if form is not None else None
    # Only API reads may be retried. The bot can reuse its HTTPS connections;
    # the standalone authorization command does not need bot credentials.
    read = form is None and url.startswith(API)
    if transport:
        if body is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        status, raw = transport(url, data=body, headers=headers, timeout=6 if read else 15, retry=read)
        if status >= 500:
            raise OSError('115 service unavailable')
        result = json.loads(raw)
    else:
        status, result = _standalone_request(url, body, headers, read)
    code = str(result.get('code', 0))
    if status >= 400 or code != '0' or result.get('state', True) in (False, '0'):
        raise Rejected(code if code != '0' else status)
    if 'data' not in result and not result.get('state'):
        raise ValueError('missing 115 response data')
    return result if envelope else result.get('data')


def _standalone_request(url, body, headers, read):
    req = urllib.request.Request(url, data=body, headers=headers)
    for attempt in range(2):
        try:
            response = urllib.request.urlopen(req, timeout=6 if read else 15)
            break
        except urllib.error.HTTPError as exc:
            if exc.code >= 500:
                raise
            response = exc
            break
        except (TimeoutError, urllib.error.URLError) as exc:
            if attempt or not read or not isinstance(getattr(exc, 'reason', exc), TimeoutError):
                raise
    with response:
        return response.status, json.load(response)


class Drive:
    def __init__(self, directory, app_id, folder='/云下载', *, transport=None):
        self.transport = transport
        self.path = Path(directory) / '115-token.json'
        self.app_id = app_id
        self.folder = folder
        self.lock = threading.Lock()
        self.cooldown = 0

    @classmethod
    def from_env(cls, *, transport=None):
        return cls(os.getenv('DATA_DIR', '/data'), os.getenv('DRIVE115_APP_ID', '').strip(),
                   os.getenv('DRIVE115_DIR', '/云下载'), transport=transport)

    @property
    def configured(self):
        # Once imported, never fall back to OpenList on a transient 115 failure.
        return bool(self.app_id) or self.path.is_file()

    def import_tokens(self, access, refresh):
        if self.app_id:
            raise ValueError('请先将 DRIVE115_APP_ID 留空，再导入令牌。')
        access, refresh = access.strip(), refresh.strip()
        if not access or not refresh or access == refresh:
            raise ValueError('请分别填写同一次授权的 Access Token 和 Refresh Token。')
        # Probe the exact read permission the monitor needs. Never rotate an unverified pair.
        page = request(API + 'offline/get_task_list', query={'page': 1}, token=access)
        self._task_rows(page)
        self._save({'access_token': access, 'refresh_token': refresh})

    def _save(self, data):
        if not data.get('access_token') or not data.get('refresh_token'):
            raise Rejected('auth')
        ttl = int(data.get('expires_in') or 0)
        tokens = dict(app_id=self.app_id, access_token=data['access_token'],
                      refresh_token=data['refresh_token'], expires=time.time() + ttl if ttl else 0)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        with open(tmp, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as f:
            json.dump(tokens, f)
        os.replace(tmp, self.path)
        return tokens

    def authorize(self, show):
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode()
        device = request(PASSPORT + 'authDeviceCode', form={
            'client_id': self.app_id, 'code_challenge': challenge, 'code_challenge_method': 'sha256'})
        show(device['qrcode'])
        params = {key: device[key] for key in ('uid', 'time', 'sign')}
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                status = request(QR_STATUS, query=params)
            except (TimeoutError, urllib.error.URLError):
                continue
            state = int((status or {}).get('status') or 0)
            if state == 2:
                self._save(request(PASSPORT + 'deviceCodeToToken', form={
                    'uid': device['uid'], 'code_verifier': verifier}))
                return
            if state < 0:
                break
        raise Rejected('auth')

    def _refresh(self, tokens):
        data = request(PASSPORT + 'refreshToken', form={'refresh_token': tokens['refresh_token']})
        return self._save(data)

    def call(self, endpoint, **params):
        # Only this client refreshes its credentials; serialize rotation and token use.
        with self.lock:
            if time.monotonic() < self.cooldown:
                raise Rejected(429)
            try:
                tokens = json.loads(self.path.read_text())
            except FileNotFoundError:
                raise Rejected('auth') from None
            if tokens['app_id'] != self.app_id:
                raise Rejected('auth')
            refreshed = False
            params['transport'] = self.transport
            try:
                if tokens['expires'] and tokens['expires'] <= time.time() + 60:
                    tokens = self._refresh(tokens)
                    refreshed = True
                try:
                    return request(API + endpoint, token=tokens['access_token'], **params)
                except Rejected as exc:
                    if refreshed or exc.code not in ('99', '40140125'):
                        raise
                    tokens = self._refresh(tokens)
                    return request(API + endpoint, token=tokens['access_token'], **params)
            except Rejected as exc:
                if exc.code in ('40140117', '429'):
                    self.cooldown = time.monotonic() + 300
                raise

    def folder_id(self):
        info = self.call('folder/get_info', query={'path': self.folder})
        fid = info.get('file_id')
        if not str(fid).isdigit() or (not int(fid) and self.folder != '/'):
            raise ValueError('missing 115 folder id')
        return str(fid)

    def submit(self, url, folder_id):
        result = self.call('offline/add_task_urls', form={'urls': url, 'wp_path_id': folder_id})
        # Some responses contain a separate result per link, even for a single task.
        if isinstance(result, list):
            result = result[0] if result else None
        if not isinstance(result, dict):
            raise ValueError('missing 115 submission result')
        code = str(result.get('errcode') or result.get('code') or 0)
        if result.get('state') is False or code != '0':
            raise Rejected(code)
        if not result.get('state') and not result.get('info_hash'):
            raise ValueError('missing 115 submission confirmation')
        return result.get('info_hash')

    @staticmethod
    def _task_rows(data):
        if isinstance(data, dict) and str(data.get('count')) == '0':
            return []
        if not isinstance(data, dict) or not isinstance(data.get('tasks'), list):
            raise ValueError('missing 115 task list')
        return data['tasks']

    def task_page(self, page):
        data = self.call('offline/get_task_list', query={'page': page})
        return self._task_rows(data), int(data.get('page_count') or 1)

    def tasks(self):
        page = 1
        while True:
            rows, count = self.task_page(page)
            yield from rows
            if page >= count:
                break
            page += 1

    def usage(self):
        space = self.call('user/info')['rt_space_info']
        quota = self.call('offline/get_quota_info')
        return (f"115 已用 {space['all_use']['size_format']} / {space['all_total']['size_format']}\n"
                f"剩余空间：{space['all_remain']['size_format']}\n"
                f"离线配额已用：{quota['used']} / {quota['count']}")


def show_qr(value):
    import qrcode
    qr = qrcode.QRCode(border=2)
    qr.add_data(value)
    qr.print_ascii(invert=True)
    print('请用 115 App 扫码并确认。')


def main(argv=None):
    parser = argparse.ArgumentParser(description='115 授权（默认使用 App ID 扫码）')
    parser.add_argument('--import-token', action='store_true', help='在终端输入独立的 115 令牌')
    args = parser.parse_args(argv)
    drive = Drive.from_env()
    if args.import_token and drive.app_id:
        parser.error('手动导入时请将 DRIVE115_APP_ID 留空。')
    if not args.import_token and not drive.app_id:
        parser.error('请设置 DRIVE115_APP_ID 或使用 --import-token。')
    try:
        if args.import_token:
            print('请输入专供 HongyuBot 的同一对 115 令牌，不要复用正在挂载的令牌。')
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                access = getpass.getpass('Access Token: ')
                refresh = getpass.getpass('Refresh Token: ')
            drive.import_tokens(access, refresh)
            print('导入完成，已验证 115 任务列表读取权限。')
        else:
            drive.authorize(show_qr)
            print('115 授权完成。')
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except (getpass.GetPassWarning, EOFError):
        raise SystemExit('请在交互式终端中输入令牌。') from None
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit('授权未保存，请检查网络、令牌和数据目录。') from None


if __name__ == '__main__':
    main()
