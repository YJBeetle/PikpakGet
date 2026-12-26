"""Per-series journal, portable paths and atomic persistence."""
import json
import os
import shutil
import sys
import tempfile
import time

from .api import PikPakError


STATE_VERSION = 5
LOCAL_PATH_FIELDS = ('local', 'home', 'quarantined')


def job_key(job):
    """Each series owns its journal, so a share URL identifies a link within it."""
    return job['url']


def file_key(link_key, file_id):
    return f'{link_key}\t{file_id}'


class State:
    """`state.json` holds the plan and per-file progress. Written atomically, and
    a file that cannot be parsed is moved aside rather than silently ignored."""

    def __init__(self, path, root=None, read_only=False):
        self.path = path
        self.root = os.path.abspath(root) if root else None
        self.data = {'version': STATE_VERSION, 'updated': None, 'links': {}, 'files': {}}
        if path and os.path.exists(path):
            try:
                with open(path, encoding='utf-8') as handle:
                    loaded = json.load(handle)
            except (ValueError, OSError) as error:
                if read_only:
                    raise PikPakError(f'状态文件读不了：{path}（{error}）') from error
                backup = f'{path}.corrupt-{time.strftime("%Y%m%d-%H%M%S")}'
                descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with open(path, 'rb') as source, os.fdopen(descriptor, 'wb') as target:
                    os.fchmod(target.fileno(), 0o600)
                    shutil.copyfileobj(source, target)
                # stderr, so it cannot pollute a machine-read progress listing
                print(f'状态文件无法解析（{error}），已备份到 {backup}，本次从头规划',
                      file=sys.stderr)
            else:
                if not isinstance(loaded, dict) or loaded.get('version') != STATE_VERSION:
                    raise PikPakError(f'状态版本不受支持：{path}；请自行移走旧文件后重跑')
                if not isinstance(loaded.get('links'), dict) or not isinstance(loaded.get('files'), dict):
                    raise PikPakError(f'状态结构不完整：{path}；请先检查文件')
                if self.root:
                    for record in loaded['files'].values():
                        for field in LOCAL_PATH_FIELDS:
                            record[field] = self._absolute(record.get(field))
                self.data = loaded

    def _absolute(self, value):
        if value is None:
            return None
        if not isinstance(value, str) or os.path.isabs(value):
            raise PikPakError(f'进度文件包含非相对路径：{self.path}')
        path = os.path.abspath(os.path.join(self.root, value))
        if os.path.commonpath((self.root, path)) != self.root:
            raise PikPakError(f'进度文件路径超出系列目录：{self.path}')
        return path

    def _relative(self, value):
        if value is None:
            return None
        path = os.path.abspath(value)
        if os.path.commonpath((self.root, path)) != self.root:
            raise PikPakError(f'本地文件路径超出系列目录：{path}')
        return os.path.relpath(path, self.root)

    def link(self, link_key):
        return self.data['links'].setdefault(link_key, {'status': 'pending', 'attempts': 0})

    def file(self, file_id, link_key=None):
        key = file_key(link_key, file_id) if link_key is not None else file_id
        if link_key is None and key not in self.data['files']:
            matches = [rec for rec in self.data['files'].values()
                       if rec.get('source_id') == file_id]
            if len(matches) == 1:
                return matches[0]
        return self.data['files'].setdefault(key, {
            'state': 'pending', 'attempts': 0, 'link_key': link_key, 'restored_id': None,
            'source_id': file_id,
            'local': None, 'home': None, 'quarantined': None,
            'size': 0, 'seconds': None, 'error': None,
            'verified_hash': None, 'verified_mtime': None})

    def files_of(self, link_key):
        return [rec for rec in self.data['files'].values() if rec.get('link_key') == link_key]

    def reset_transient_failures(self):
        """Give files that failed last time a full budget again.

        `attempts` decides when a file is abandoned; accumulating it across runs
        would let three transient hiccups anywhere in a file's life condemn it
        permanently, after which every re-run skips it on the first glitch."""
        for record in self.data['files'].values():
            if record.get('state') in ('failed', 'retry'):
                record['state'] = 'pending'
                record['attempts'] = 0
        for info in self.data['links'].values():
            if info.get('status') == 'error':
                info['status'] = 'pending'
                info['attempts'] = 0

    def save(self):
        if self.path is None:
            return
        directory = os.path.dirname(self.path) or '.'
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.data['updated'] = time.strftime('%Y-%m-%d %H:%M:%S')
        serialised = self.data
        if self.root:
            serialised = dict(self.data)
            serialised['files'] = {}
            for key, record in self.data['files'].items():
                copy = dict(record)
                for field in LOCAL_PATH_FIELDS:
                    copy[field] = self._relative(copy.get(field))
                serialised['files'][key] = copy
        descriptor, tmp = tempfile.mkstemp(prefix='.state-', dir=directory)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
                json.dump(serialised, handle, ensure_ascii=False, indent=1)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
