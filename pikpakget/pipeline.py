"""Sequential grab pipeline: restore one file, download it, verify it, hand the
cloud space back, move on.

The order is forced by the drive quota, not by taste: a shared folder can be tens
of gigabytes while a free account has 6 GB of cloud space, and trashed bytes still
count against it. So each file gets its own restore → download → delete cycle, with
the plan written to disk before every side effect, which is what makes an
interrupted run resumable and a re-run harmless.
"""
import collections
import csv
import fnmatch
import json
import os
import re
import shutil
import sys
import tempfile
import time
import threading
import unicodedata

from .progress import TransferProgress

from .api import (CLOUD_FOLDER_NAME, DOT_DIR_NAME, Client, PikPakError,
                 TrafficCapped, account_dir,
                 parse_share_url, share_root_id)
from .stream import (PIECE_SIZES, SegmentRefused, download_segments, download_stream,
                     verify_content)
from .errors import MutationOutcomeUnknown
from .network import (NETWORK_RETRY_WAITS, MAX_CONSECUTIVE_FAILURES, RecoveryState,
                      require_complete)

SPACE_HEADROOM = 400_000_000          # keep this much cloud space free
LOCAL_HEADROOM = 20_000_000_000       # ... and this much on the target volume
POLL_INTERVAL = 4
POLL_TIMEOUT = 1800
LOG_PROGRESS_INTERVAL = 300           # plain progress line into the log file, terminal mode
MAX_ATTEMPTS = 3
QUARANTINE_SUFFIX = '.unverified'     # bytes we keep but cannot vouch for
THROTTLE_STOP = 3                     # consecutive refusals before giving up
AUTH_STOP = 3                         # ... and consecutive 401/403s before blaming the session

STATE_VERSION = 5
LOCAL_PATH_FIELDS = ('local', 'home', 'quarantined')


def job_key(job):
    """Each series owns its journal, so a share URL identifies a link within it."""
    return job['url']


def file_key(link_key, file_id):
    return f'{link_key}\t{file_id}'


def human(nbytes):
    """Binary units, labelled as such.

    PikPak's own quota is 6442450944 bytes, i.e. exactly 6 GiB, so reporting the
    same number as "6 GB" understates it by 7% and makes two tools' figures refuse
    to reconcile."""
    value, unit = float(nbytes), 'B'
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if abs(value) < 1024 or unit == 'PiB':
            return f'{value:.1f}{unit}'
        value /= 1024


def disk_free(path):
    """Bytes free on the volume that would hold `path`, which need not exist yet.

    statvfs on a missing directory raises FileNotFoundError, and a read-only command
    like `--status` must not create `--dest` just to measure it — a fresh machine that
    has never downloaded anything is the normal case there."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:                       # climbed to a root with nothing above
            return None
        probe = parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _clip_bytes(text, limit):
    """Cut a string to at most `limit` UTF-8 bytes without splitting a character."""
    encoded = text.encode('utf-8')
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode('utf-8', 'ignore')


def size_on_disk(path):
    """Size of a local file, or None when it is not there.

    A finished download is free to leave the library (that is the point of a
    library), and a moved file must not crash every later run on the same record."""
    if not path:
        return None
    try:
        return os.path.getsize(path) if os.path.isfile(path) else None
    except OSError:
        return None


def safe_name(name, limit=200):
    """Turn a remote file or folder name into one safe local path component,
    without tripping over NAME_MAX or path separators coming from the server."""
    text = re.sub(r'[/\x00]', '_', str(name)).strip()
    text = re.sub(r'\s+', ' ', text).strip()
    # only a name that *is* '.' or '..' names another directory; once separators are
    # flattened a pair of dots inside a title is just two dots, and rewriting those
    # mangled filenames for protection nobody needed
    if text in ('.', '..'):
        text = '_' + text
    # a series keeps its journal in <dest>/<series>/.pikpakget, so a share folder or file that
    # arrives with exactly that name would otherwise be written into (or over) it
    if text == DOT_DIR_NAME:
        text = '_' + text
    text = text.strip(' ')
    if len(text.encode('utf-8')) > limit:
        stem, dot, ext = text.rpartition('.')
        keep = max(limit - len(ext.encode('utf-8')) - 9, 8)
        if dot:
            text = f'{_clip_bytes(stem, keep)}….{ext}'
        else:
            text = _clip_bytes(text, limit - 3) + '…'
    return text or 'untitled'


def load_folder_map(path):
    """Optional `url,folder` mapping (CSV or TSV) used when the links file has no
    second column. The header line is skipped if it is not a link."""
    mapping = {}
    if not path:
        return mapping
    try:
        with open(path, encoding='utf-8-sig', newline='') as handle:
            sample = handle.read(4096)
            handle.seek(0)
            first_line = next((line for line in sample.splitlines() if line.strip()), '')
            delimiter = '\t' if '\t' in first_line else ','
            for row in csv.reader(handle, delimiter=delimiter):
                if len(row) < 2 or '://' not in row[0]:
                    continue
                try:
                    share_id, _ = parse_share_url(row[0])
                except ValueError:
                    continue
                mapping[share_id] = row[1].strip()
    except OSError as error:
        raise PikPakError(f'映射文件读不了：{path}（{error}）') from error
    if not mapping:
        raise PikPakError(f'映射文件没有可用的 url,folder 记录：{path}')
    return mapping


DEFAULT_LINK_FOLDER = '未分组'      # direct URLs have no input file name to fall back to


def parse_link_line(line, folder_map, default_folder):
    """One share link line, optionally "<url>\\t<folder>". Returns (job, problem);
    blank and comment lines yield (None, None)."""
    line = line.rstrip('\n').strip()
    if not line or line.startswith('#'):
        return None, None
    override = ''
    if '\t' in line:
        line, override = (part.strip() for part in line.split('\t', 1))
    try:
        share_id, pass_code = parse_share_url(line)
    except ValueError as error:
        return None, str(error)
    folder = override or folder_map.get(share_id) or default_folder
    job = {'url': line.split('?')[0].rstrip('/'), 'share_id': share_id,
           'pass_code': pass_code, 'folder': safe_name(folder),
           'root_id': share_root_id(line), 'order': 0}
    job['key'] = job_key(job)
    return job, None


def read_links(path, folder_map=None, default_folder=None):
    """Parse the ordered job list: one share link per line, optionally followed by
    a tab and the destination folder name. Returns (jobs, problems)."""
    folder_map = folder_map or {}
    default_folder = default_folder or os.path.splitext(os.path.basename(path))[0]
    jobs, problems = [], []
    with open(path, encoding='utf-8') as handle:
        for number, raw in enumerate(handle, 1):
            job, problem = parse_link_line(raw, folder_map, default_folder)
            if problem:
                problems.append(f'{path}:{number}: {problem}')
            if job:
                job['order'] = len(jobs) + 1
                jobs.append(job)
    return jobs, problems


def parse_skip_ext(text):
    """`--skip-ext txt,.NFO` -> {'txt', 'nfo'}: leading dots and letter case are
    typing habits, not part of the match."""
    exts = set()
    for part in (text or '').split(','):
        ext = part.strip().lstrip('.').casefold()
        if ext:
            exts.add(ext)
    return frozenset(exts)


class Log:
    def __init__(self, path=None, quiet=False, verbose=False):
        self.quiet = quiet
        self.verbose = verbose
        self.handle = None
        self.is_terminal = sys.stdout.isatty()
        self._transfer_visible = False
        self._last_sparse = 0.0
        self._output_lock = threading.RLock()
        if path:
            os.makedirs(os.path.dirname(path) or '.', mode=0o700, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(descriptor, 0o600)
            self.handle = os.fdopen(descriptor, 'a', encoding='utf-8')

    def close(self):
        # idempotent: main closes the log it opened on every exit path, while a
        # library caller keeps writing to the one it built itself
        handle, self.handle = self.handle, None
        if handle:
            handle.close()

    def __call__(self, message, level='info'):
        with self._output_lock:
            self.clear_transfer()
            self._write(message, level)

    def clear_transfer(self):
        with self._output_lock:
            if self._transfer_visible:
                print('\r\033[2K', end='', flush=True)
                self._transfer_visible = False

    def transfer(self, message):
        if self.quiet:
            return
        with self._output_lock:
            if self.is_terminal:
                # Keep the line within the terminal width, avoiding wrapped remnants.
                try:
                    width = os.get_terminal_size(sys.stdout.fileno()).columns
                except (OSError, ValueError):
                    width = 100
                visible, used = [], 0
                for char in message:
                    used += 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1
                    if used >= width:
                        break
                    visible.append(char)
                print('\r\033[2K' + ''.join(visible), end='', flush=True)
                self._transfer_visible = True
                now = time.monotonic()
                if now - self._last_sparse >= LOG_PROGRESS_INTERVAL:
                    self._last_sparse = now
                    self._file_line(message)
            else:
                self._write(message)

    def _file_line(self, message, level='info'):
        if self.handle:
            self.handle.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} '
                              f'{level.upper()[:4]} {message}\n')
            self.handle.flush()

    def _write(self, message, level='info'):
        stamp = time.strftime('%H:%M:%S')
        if level == 'debug' and not self.verbose:
            return
        # --quiet still surfaces warnings, otherwise a stalled run looks healthy
        if not (self.quiet and level not in ('warn', 'error')):
            print(f'{stamp} {level.upper()[:4]} {message}', flush=True)
        self._file_line(message, level)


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


class Pipeline:
    def __init__(self, args, log, stop=lambda: False, client=None,
                 account_id=None, workspace_id=None, confirm_cleanup=None,
                 account_label=None):
        self.args = args
        self.log = log
        self.stop = stop
        # no makedirs here: State.save and the lock create the journal directory when
        # something has to be written, and a read-only report must not fail because a
        # library path turned out to be unbuildable
        #
        # The CLI supplies the selected account's client. Direct callers receive an
        # in-memory, unauthenticated client and cannot accidentally use an old login.
        self.account_dir = getattr(args, 'account_dir', None) or account_dir()
        self.client = client or Client(session_path=None, logger=log)
        self.account_id = account_id
        self.account_label = account_label
        self.workspace_id = workspace_id
        self.confirm_cleanup = confirm_cleanup
        self.auto_yes = getattr(args, 'yes', False)
        self.skip_ext = parse_skip_ext(getattr(args, 'skip_ext', ''))
        self.file_pattern = getattr(args, 'file_pattern', None)
        self.workspace_checked = False
        self.traffic_capped = False
        self.transient_failures = 0
        self.recovery = getattr(args, 'recovery_state', None) or RecoveryState()
        self.initialized = False
        self.state = State(os.path.join(args.state_dir, 'state.json')
                           if getattr(args, 'state_dir', None) else None,
                           root=getattr(args, 'series_root', None),
                           read_only=getattr(args, 'dry_run', False)
                           or getattr(args, 'status_only', False)
                           or getattr(args, 'doctor', False))
        self.created = set()          # drive ids we made: the only ones we may delete
        for rec in self.state.data['files'].values():
            if (rec.get('restored_id') and rec.get('state') not in ('done', 'too_big')
                    and (not account_id or rec.get('account_id') == account_id)):
                self.created.add(rec['restored_id'])
        self.quota_limit = 0
        # (folder, filename) -> source ID inside the share, so two files that
        # happen to share a name inside one cluster cannot overwrite each other
        self._case_folded = None
        self.used_names = {}
        for rec in self.state.data['files'].values():
            if rec.get('local'):
                self.used_names[self._name_key(os.path.dirname(rec['local']),
                                               os.path.basename(rec['local']))] = (
                                                   rec.get('source_id') or rec.get('path', ''))
        self.files_left = args.max_files or 1 << 30
        self.files_done = 0
        self.bytes_done = 0
        self.throttle_hits = 0
        self.auth_hits = 0
        self.hash_hint = None           # block size the last file verified at
        self.starved_files = 0

    # -------------------------------------------------------------------- quota
    def space(self):
        return self.client.space()

    def wait_space_freed(self, expect_drop, before=None, timeout=150):
        """The server is seconds behind `batchDelete`, and until the bytes come
        back the next restore will not fit."""
        if before is not None and before < expect_drop:
            # The just-restored copy was not yet reflected in the quota reading.
            # Subtracting its size from that stale baseline would demand that
            # unrelated cloud files disappear, which can never happen here.
            return self.space()
        floor = max((before or 0) - expect_drop, 0)
        # accept a near-miss: an unrelated copy parked in the drive (an interrupted
        # file that a later pass will reuse) keeps the absolute figure from ever
        # landing exactly, and waiting it out costs 150s per file for nothing
        tolerance = max(expect_drop * 0.02, 2_000_000)
        deadline = time.time() + timeout
        started = time.monotonic()
        waiting_reported = False
        while time.time() < deadline:
            if self.stop():
                return None
            space = self.space()
            if space['usage'] <= floor + tolerance:
                elapsed = time.monotonic() - started
                if elapsed > 30:
                    self.log(f'等待空间释放用了 {int(elapsed)}s')
                return space
            if not waiting_reported:
                self.log(f'等待空间释放：云端占用 {human(space["usage"])}，最多等待 {timeout}s',
                         'debug')
                waiting_reported = True
            time.sleep(POLL_INTERVAL)
        space = self.space()
        self.log(f'云端空间未在 {timeout}s 内回落，当前占用 {human(space["usage"])}', 'warn')
        return space

    def wait_gap(self, seconds):
        """Return promptly when Ctrl+C arrives between two files."""
        deadline = time.monotonic() + seconds
        while not self.stop():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.2, remaining))
        return True

    def note_throttle(self, error):
        """Decide whether to stop the run, with advice that matches the cause.

        A rate limit, a refused byte range and an expired session all arrive as a
        failed file, but they want opposite responses: back off, keep going on one
        connection, or re-login."""
        status = getattr(error, 'status', None)
        if self.client.session_dead:
            self.log('会话续期被服务器拒绝，停止本轮：请重新运行 --login '
                     '后重跑同一命令（进度已保存）', 'error')
            return True
        if isinstance(error, TrafficCapped):
            self.traffic_capped = True
            self.log('该账号今日下行流量已用满，停止使用此账号；进度已保存', 'error')
            return True
        if getattr(error, 'throttled', False) or status in (429, 503):
            self.throttle_hits += 1
            if self.throttle_hits >= THROTTLE_STOP:
                self.log(f'连续 {self.throttle_hits} 次被限流，停止本轮以免触发风控；'
                         '请至少 1 小时后再重跑同一命令（进度已保存）', 'error')
                return True
            return False
        if status in (401, 403) and not isinstance(error, SegmentRefused):
            # PikPak answers 403 both for a dead session and for one share that has
            # since been revoked or reported, and they look identical here. Dropping
            # that single link costs the rest of a multi-day run nothing, so stop only
            # once the refusals are the common factor rather than the exception.
            self.auth_hits += 1
            if self.auth_hits >= AUTH_STOP:
                self.log(f'连续 {self.auth_hits} 次 HTTP {status} 被拒，更像会话或账号问题：'
                         '请重新运行 --login 后重跑同一命令（进度已保存）', 'error')
                return True
            self.log(f'HTTP {status} 被拒，按本链接不可用处理后继续'
                     f'（连续第 {self.auth_hits}/{AUTH_STOP} 次）', 'warn')
            return False
        return False

    # ----------------------------------------------------------------- planning
    def inventory(self, job):
        walked = self.client.walk_share(job['share_id'], job['pass_code'],
                                        root_id=job.get('root_id') or '')
        files = [node for node in walked['nodes'] if not node['is_folder']]
        skipped = 0
        if self.skip_ext:
            kept = []
            for node in files:
                if os.path.splitext(node['name'])[1].lstrip('.').casefold() in self.skip_ext:
                    skipped += 1
                else:
                    kept.append(node)
            files = kept
        all_files = files
        folders = [node for node in walked['nodes'] if node['is_folder']]
        if self.file_pattern is not None:
            if walked.get('truncated'):
                raise PikPakError('分享清单被截断，无法完整匹配 --file')
            # Brackets are common in filenames. Only * and ? are special.
            pattern = self.file_pattern.replace('[', '[[]').split('/')
            files = []
            for node in all_files:
                parts = node['path'].split('/')
                if len(parts) == len(pattern) and all(
                        fnmatch.fnmatchcase(part, glob) for part, glob in zip(parts, pattern)):
                    files.append(node)
            if not files:
                raise PikPakError(f'--file 未匹配到可下载文件：{self.file_pattern}，'
                                  '请检查相对路径和 --skip-ext')
            if len({node['path'] for node in files}) != len(files):
                raise PikPakError('--file 匹配到重复的相对路径，无法区分同名文件')
            needed = {node.get('parent_id') for node in files}
            for folder in reversed(folders):
                if folder['id'] in needed:
                    needed.add(folder.get('parent_id'))
            folders = [folder for folder in folders if folder['id'] in needed]
        return {'title': walked.get('title') or '', 'token': walked['pass_code_token'],
                'all_files': all_files,
                'files': files, 'total': sum(node['size'] for node in files),
                'folders': len(folders), 'folder_nodes': folders,
                'skipped': skipped,
                'truncated': bool(walked.get('truncated'))}

    # ------------------------------------------------------------- one file step
    def reuse_or_restore(self, job, node, record, token):
        """Reuse an interrupted run's cloud copy only if it is provably the right
        file; otherwise drop it and restore again."""
        restored = record.get('restored_id')
        if self.account_id and record.get('account_id') != self.account_id:
            restored = None
            record['restored_id'] = None
        if restored:
            try:
                info = self.client.file(restored)
                exact = (info.get('kind') == 'drive#file'
                         and int(info.get('size') or 0) == node['size']
                         and not info.get('trashed'))
            except PikPakError:
                exact = False
            if exact:
                self.created.add(restored)
                return restored
            self.forget([restored], node['size'])
            record['restored_id'] = None
        return self.restore_one(job, node, record, token)

    def restore_one(self, job, node, record, token):
        """Identify the new copy in the one folder used for restores.

        A name collision can rename the copy, so compare IDs, size and hash,
        never the display name. An interruption before the ID is saved leaves
        an unknown entry that requires confirmation if space later runs short.
        """
        if not self.workspace_id:
            raise PikPakError('没有网盘临时目录 ID，停止转存')
        workspace = self.workspace_id
        workspace_before = {item['id'] for item in self.client.list_folder(workspace)}
        made = self.client.restore(job['share_id'], token, [node['id']], workspace)
        record['restore_task_id'] = made.get('restore_task_id')
        status = str(made.get('restore_status') or '')
        if 'FAIL' in status.upper() or 'ERROR' in status.upper():
            raise PikPakError(f'转存被拒: {status} {json.dumps(made, ensure_ascii=False)[:200]}')

        def candidates():
            return [item for item in self.client.list_folder(workspace)
                    if item['id'] not in workspace_before and item.get('kind') == 'drive#file'
                    and not item.get('trashed')
                    and (not node['size'] or int(item.get('size') or 0) == node['size'])
                    and (not node.get('hash') or not item.get('hash')
                         or item['hash'].upper() == node['hash'].upper())]

        deadline = time.time() + POLL_TIMEOUT
        while True:
            if self.stop():
                raise PikPakError('已中断（云端副本与本地进度已保留）')
            fresh = candidates()
            if len(fresh) > 1:
                raise PikPakError('临时目录出现多个同大小的新文件，无法确认转存副本')
            if fresh:
                restored = fresh[0]['id']
                self.created.add(restored)
                record['restored_id'] = restored
                record['account_id'] = self.account_id
                self.state.save()
                return restored
            if time.time() > deadline:
                raise PikPakError(f'转存后 {POLL_TIMEOUT // 60} 分钟内没看到新文件')
            time.sleep(POLL_INTERVAL)

    def wait_ready(self, file_id, expect_size):
        deadline = time.time() + POLL_TIMEOUT
        while time.time() < deadline:
            if self.stop():
                raise PikPakError('已中断（云端副本与本地进度已保留）')
            info = self.client.file(file_id)
            phase = str(info.get('phase') or '')
            size = int(info.get('size') or 0)
            if 'FAIL' in phase.upper():
                raise PikPakError(f'云端文件状态异常 {phase}')
            if phase.endswith('COMPLETE') or (expect_size and size == expect_size):
                if expect_size and size and size != expect_size:
                    raise PikPakError(f'云端文件大小不符 {size} != {expect_size}')
                return info
            if self.wait_gap(POLL_INTERVAL):
                raise PikPakError('已中断（云端副本与本地进度已保留）')
        raise PikPakError('等待云端文件就绪超时')

    def dest_path(self, node, dest_dir):
        """Final path for a share node, made unique inside its local parent.

        Names come from someone else's folder layout, so collisions are normal;
        the chosen name is remembered in state, which keeps a resumed run writing
        to the same file instead of creating a second copy of it."""
        name = safe_name(node['name'])
        identity = node.get('id') or node['path']
        taken = self.used_names.get(self._name_key(dest_dir, name))
        if taken and taken != identity:
            parent = node['path'].rsplit('/', 2)[-2] if '/' in node['path'] else ''
            name = safe_name(f'{parent} - {node["name"]}' if parent else node['path'])
            bump = 2
            while self.used_names.get(self._name_key(dest_dir, name)) not in (None, identity):
                stem, dot, ext = name.rpartition('.')
                name = f'{stem} ({bump}).{ext}' if dot else f'{name} ({bump})'
                bump += 1
            self.log(f'同名冲突，另存为 {name}', 'debug')
        self.used_names[self._name_key(dest_dir, name)] = identity
        return os.path.join(dest_dir, name)

    def _name_key(self, dest_dir, name):
        return (dest_dir, name.casefold() if self.case_insensitive() else name)

    def local_folder_paths(self, report, root):
        """Map share folder IDs to local paths; the share title is not a folder."""
        paths = {'': root}
        for node in report.get('folder_nodes', []):
            parent = paths.get(node.get('parent_id') or '')
            if parent is None:
                raise PikPakError(f'分享文件夹缺少父目录：{node["name"][:60]}')
            paths[node['id']] = self.dest_path(node, parent)
        return paths

    def ensure_local_dir(self, path):
        """Create share folders without following a symlink out of the library."""
        base = os.path.abspath(self.args.dest)
        target = os.path.abspath(path)
        if os.path.commonpath((base, target)) != base:
            raise PikPakError(f'目标目录越出下载库：{path}')
        current = base
        for part in os.path.relpath(target, base).split(os.sep):
            if part == '.':
                continue
            current = os.path.join(current, part)
            if os.path.lexists(current):
                if os.path.islink(current) or not os.path.isdir(current):
                    raise PikPakError(f'目标目录不是普通文件夹：{current}')
            else:
                os.mkdir(current)

    def case_insensitive(self):
        """Whether the destination volume folds letter case in filenames.

        macOS's default APFS and most SMB/CIFS mounts (the usual way a NAS share
        reaches a desktop) treat `Movie.mp4` and `movie.mp4` as the same path, while
        ext4 treats them as two. Comparing names exactly therefore hands both files
        the same destination on a folded volume: the second download overwrites the
        first and state records two finished files where one exists. Probed once,
        because a rename probe costs a filesystem round trip we do not want per file."""
        if self._case_folded is None:
            probe = None
            try:
                os.makedirs(self.args.dest, exist_ok=True)
                descriptor, probe = tempfile.mkstemp(prefix='.pikpakget-case-',
                                                      suffix='Aa', dir=self.args.dest)
                os.close(descriptor)
                self._case_folded = os.path.exists(probe[:-2] + 'aA')
            except OSError:
                self._case_folded = False      # cannot tell: assume the strict case
            finally:
                if probe:
                    try:
                        os.remove(probe)
                    except FileNotFoundError:
                        pass
        return self._case_folded

    def partial_bytes(self, final):
        segments = f'{final}.part.segs{self.args.connections}'
        if self.args.connections > 1 and os.path.isdir(segments):
            return sum(size_on_disk(os.path.join(segments, name)) or 0
                       for name in os.listdir(segments) if name.isdigit())
        return size_on_disk(final + '.part') or 0

    def fetch_to(self, file_id, node, dest_dir, record=None):
        final = self.dest_path(node, dest_dir)
        # Callers may supply a simple logging function instead of the CLI logger.
        if not isinstance(self.log, Log):
            local, how = self._fetch_to(file_id, node, dest_dir, record)
        else:
            with TransferProgress(self.log, node['size'], self.partial_bytes(final)) as progress:
                local, how = self._fetch_to(file_id, node, dest_dir, record, progress.update)
        if how == 'transfer-ready':
            return self.promote(local, final, node, record)
        return local, how

    def _fetch_to(self, file_id, node, dest_dir, record=None, on_progress=None):
        """Stream the file to its final folder. Downloading straight into the
        destination (via `.part`) means an interrupted run never leaves a partial
        file that looks complete."""
        self.ensure_local_dir(dest_dir)
        final = self.dest_path(node, dest_dir)
        part = f'{final}.part'
        expected = node['size']
        # isfile, not exists: a stray directory at that path is not a finished file
        if os.path.isfile(final):
            local = os.path.getsize(final)
            if local == expected and self.existing_matches(final, node, record):
                return final, 'existing'
            if os.path.islink(final):
                reason = '是符号链接'
            elif local != expected:
                reason = f'大小不同（本地 {local:,} 字节，分享 {expected:,} 字节）'
            else:
                reason = '未通过已有文件检查'
            owned = (record is not None and record.get('local') == final
                     and record.get('state') in ('downloaded', 'done')
                     and not getattr(self.args, 'verify', False))
            if not owned:
                # anything else sitting in the library belongs to the user: a share
                # reusing that filename is not licence to delete it
                base = f'{final}.conflict-{time.strftime("%Y%m%d-%H%M%S")}'
                clash = base
                suffix = 2
                while os.path.lexists(clash):
                    clash = f'{base}-{suffix}'
                    suffix += 1
                os.rename(final, clash)
                self.log(f'已有同名文件{reason}，原文件已改名保留为 {os.path.basename(clash)}',
                         'warn')
            else:
                self.log(f'已有同名文件{reason}，重新下载', 'warn')
                os.remove(final)
        seg_dir = f'{part}.segs{self.args.connections}'
        # a half-finished single-stream .part keeps its progress: resume it as-is
        # instead of restarting the file over segments
        partial_stream = (os.path.exists(part) and os.path.getsize(part) > 0
                          and not os.path.isdir(seg_dir))
        if self.args.connections > 1 and expected and not partial_stream:
            try:
                got = download_segments(lambda: self.client.download_url(file_id)[0], part,
                                        expected, self.args.connections, stop=self.stop,
                                        log=self.log, on_progress=on_progress)
            except SegmentRefused as error:
                # stop knocking on a refused door: finish this file on one
                # connection and stay there for the rest of the run
                self.log(f'{error}；本轮后续改用单连接', 'warn')
                self.args.connections = 1
                shutil.rmtree(seg_dir, ignore_errors=True)
            except PikPakError as error:
                # starved lanes cost 60+300+900s of back-off per file for bytes one
                # connection would have delivered sooner; after two such files, stop
                # paying that tuition for the rest of the run
                if '分段多次未完成' not in str(error):
                    raise
                self.starved_files += 1
                self.log(f'{error}；本文件改走单连接'
                         + ('，后续所有文件也用单连接' if self.starved_files >= 2 else ''), 'warn')
                if self.starved_files >= 2:
                    self.args.connections = 1
                shutil.rmtree(seg_dir, ignore_errors=True)
            else:
                if got != expected:
                    raise PikPakError(f'拼装后大小不符 {got}/{expected}')
                return part, 'transfer-ready'
        resume = os.path.getsize(part) if os.path.exists(part) else 0
        url = self.client.download_url(file_id)[0]
        written = download_stream(url, part, expected, resume, stop=self.stop,
                                  on_progress=on_progress)
        require_complete(written, expected)
        return part, 'transfer-ready'

    def discard_partial(self, final):
        """Drop download fragments that have no matching progress record."""
        partial = final + '.part'
        removed = False
        if os.path.isfile(partial) or os.path.islink(partial):
            os.unlink(partial)
            removed = True
        parent = os.path.dirname(partial)
        prefix = os.path.basename(partial) + '.segs'
        for name in os.listdir(parent):
            if not name.startswith(prefix):
                continue
            segments = os.path.join(parent, name)
            if os.path.isdir(segments) and not os.path.islink(segments):
                shutil.rmtree(segments)
            else:
                os.unlink(segments)
            removed = True
        if removed:
            self.log(f'没有可信进度，已删除旧下载片段：{os.path.basename(final)[:56]}', 'warn')

    def existing_matches(self, path, node, record=None):
        """Adopt by path and size; --verify also checks a reported content hash,
        reusing the last verification while source hash, size and mtime all agree."""
        if os.path.islink(path) or size_on_disk(path) != node['size']:
            return False
        if not getattr(self.args, 'verify', False):
            return True
        expected = node.get('hash')
        if not expected:
            self.log(f'云端未提供 hash，按路径和大小确认：{node["path"][:70]}', 'warn')
            return True
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return False
        if (record is not None and record.get('verified_hash') == expected
                and record.get('verified_mtime') == mtime and record.get('hash_piece')):
            self.log(f'已有文件上次核对后未变化，跳过重算：{node["path"][:70]}', 'debug')
            return True
        piece = verify_content(path, expected, self.hash_sizes(record))
        if piece is None:
            self.log(f'已有文件内容 hash 不符：{node["path"][:70]}', 'warn')
            return False
        if record is not None:
            record['hash_piece'] = piece
            record['verified_hash'] = expected
            record['verified_mtime'] = mtime
        self.log(f'已有文件内容 hash 已核对：{node["path"][:70]}')
        return True

    def hash_sizes(self, record=None):
        """Remembered block sizes first. One share is usually one client with one
        size, so the size this file (or the file before it) actually verified at beats
        starting the search at 1 MiB again for every 500 MiB."""
        for size in ((record or {}).get('hash_piece'), self.hash_hint):
            if size:
                return (size, *(candidate for candidate in PIECE_SIZES if candidate != size))
        return PIECE_SIZES

    def quarantine(self, path, reason, record=None, home=None):
        """Move bytes the server's hash does not explain out of the way **without
        deleting them**, and keep them reachable from the record.

        The hash rule is reverse engineered and the block size is the uploader's
        client's choice, so "no candidate reproduced it" is unproven rather than
        proven bad — and those bytes may be an hour of quota that nobody can fetch
        again on a whim. The `.unverified` name is what a human sees in the folder.

        `home` is the name the file is *supposed* to have. It has to be passed in
        rather than derived from `path`: at download time the bytes are still in a
        `.part`, and stripping the suffix later would hand the library a permanent
        `movie.mp4.part` that `fetch_to` mistakes for resumable progress. The doomed
        path also lives in its own record field, because a sweep that reported a file
        and dropped the reference left orphans nobody could find again."""
        home = home or path
        doomed = home + QUARANTINE_SUFFIX
        if os.path.exists(doomed):
            doomed = f'{doomed}-{time.strftime("%Y%m%d-%H%M%S")}'
        os.replace(path, doomed)
        if record is not None:
            record.update({'state': 'unverified', 'local': doomed, 'home': home,
                           'quarantined': doomed, 'hash_piece': None,
                           'verified_hash': None, 'verified_mtime': None,
                           'error': reason[:300]})
        self.log(f'内容核对不过（{reason}），字节保留为 {os.path.basename(doomed)}', 'error')
        return doomed

    def promote(self, part, final, node, record=None):
        """Let the bytes become the real file only once the server's content hash
        reproduces, and remember which block size did it.

        While retries remain, a mismatch deletes the `.part`: the damage two writers
        on one segment leave behind is a file of the right length with a shifted
        middle, and refetching is what clears it. On the last attempt the bytes are
        quarantined instead of deleted, because a block size nobody has seen is not
        evidence of damage."""
        expected = (node or {}).get('hash')
        if expected:
            self.log('校验中：正在核对下载文件的内容 hash', 'debug')
            piece = verify_content(part, expected, self.hash_sizes(record))
            if piece is None:
                reason = f'云端 {expected[:16]}… 无候选分片命中'
                if record is not None and record.get('attempts', 0) >= MAX_ATTEMPTS:
                    return self.quarantine(part, reason, record, home=final), 'unverified'
                os.remove(part)
                raise PikPakError(f'内容 hash 与云端不符（{reason}），丢弃重下')
            if record is not None:
                record['hash_piece'] = piece
            self.hash_hint = piece
            self.log(f'内容 hash 已核对（{piece >> 10} KiB 分片）', 'debug')
        os.replace(part, final)
        if expected and record is not None:
            try:
                record['verified_hash'] = expected
                record['verified_mtime'] = os.stat(final).st_mtime_ns
            except OSError:
                pass
        return final, 'downloaded'

    def forget(self, ids, size=0):
        """Remove copies we created. Anything not ours is left alone, always."""
        mine = [item for item in ids if item and item in self.created]
        if not mine or self.args.no_delete:
            return
        before = self.space()['usage'] if not self.stop() else None
        self.log('清理云端：正在删除已下载的副本', 'debug')
        self.client.cleanup(mine)
        self.created.difference_update(mine)
        if not self.stop():
            self.wait_space_freed(size, before)

    def reclaim_workspace(self, needed):
        """Ask before deleting anything, and touch only Pack From Shared."""
        if not self.workspace_id:
            return False
        items = self.client.list_folder(self.workspace_id)
        if not items:
            return False
        owned = {rec['restored_id'] for rec in self.state.data['files'].values()
                 if rec.get('account_id') == self.account_id and rec.get('restored_id')}
        if self.auto_yes:
            self.log(f'-y 自动确认：清理 Pack From Shared 中全部 {len(items)} 项', 'warn')
        else:
            if not self.confirm_cleanup or not self.confirm_cleanup(items, owned):
                self.log('用户未确认清理 Pack From Shared，保留其中内容', 'warn')
                return False
        ids = [item['id'] for item in items]
        before = self.space()['usage']
        self.client.cleanup(ids)
        self.created.difference_update(ids)
        for rec in self.state.data['files'].values():
            if rec.get('account_id') == self.account_id and rec.get('restored_id') in ids:
                rec['restored_id'] = None
        self.state.save()
        self.wait_space_freed(sum(int(item.get('size') or 0) for item in items
                                  if item['id'] in ids), before)
        left = [item['id'] for item in self.client.list_folder(self.workspace_id)
                if item['id'] in ids]
        if left:
            raise PikPakError(f'Pack From Shared 清理后仍有 {len(left)} 项')
        return self.space()['free'] >= needed

    # --------------------------------------------------------------------- drive
    @property
    def consecutive_failures(self):
        return self.recovery.failures

    @property
    def transient_limit_reached(self):
        return self.recovery.exhausted

    def _retry_temporary(self, operation, context):
        """Recover the current operation without consuming a catalogue pass."""
        while not self.stop():
            if self.transient_limit_reached:
                return 'network_exhausted'
            before = self.transient_failures
            try:
                result = operation()
            except PikPakError as error:
                if not error.transient or not error.replay_safe:
                    raise
                self._note_temporary_failure(error, context)
                result = 'retry'
            if self.stop():
                return 'stopped'
            if self.transient_failures == before:
                return result
            if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                self.log(f'连续 {MAX_CONSECUTIVE_FAILURES} 次临时失败且无进展，停止本次任务；'
                         '进度、片段和云端副本已保留', 'error')
                return 'network_exhausted'
            delay = NETWORK_RETRY_WAITS[max(0, self.consecutive_failures - 1)]
            self.log(f'{delay}s 后重试当前任务（连续无进展失败 '
                     f'{self.consecutive_failures}/{MAX_CONSECUTIVE_FAILURES}，不占补扫轮次）', 'warn')
            if self.wait_gap(delay):
                return 'stopped'
        return 'stopped'

    def _note_temporary_failure(self, error, context, *, partial_growth=0):
        self.transient_failures += 1
        if partial_growth > 0:
            self.recovery.progressed()
            detail = f'片段增加 {human(partial_growth)}，连续失败计数已清零'
        else:
            self.recovery.failed()
            detail = f'连续无进展 {self.consecutive_failures}/{MAX_CONSECUTIVE_FAILURES}'
        self.log(f'{context}临时请求失败（{detail}），'
                 f'已保留进度等待重试：{error}', 'warn')

    def _temporary_failure(self, job, error, *, partial_growth=0):
        link = self.state.link(job.get('key') or job_key(job))
        link.update({'status': 'retry', 'error': str(error)[:300]})
        self.state.save()
        self._note_temporary_failure(error, f'分享 {job["share_id"][-8:]} ',
                                     partial_growth=partial_growth)
        return 'retry'

    def run_link(self, job):
        """Route failures from every phase, including quota checks and cleanup."""
        try:
            return self._run_link(job)
        except PikPakError as error:
            if self.stop():
                self.state.link(job.get('key') or job_key(job))['status'] = 'partial'
                self.state.save()
                return 'stopped'
            if error.transient and error.replay_safe:
                return self._temporary_failure(job, error)
            raise

    def _run_link(self, job):
        key = job.get('key') or job_key(job)
        link = self.state.link(key)
        link['order'] = job['order']
        link.setdefault('folder', job['folder'])
        # A share can gain files after a previous run. Re-list even completed links;
        # the per-file journal below skips files whose local copies are intact.
        try:
            report = self.inventory(job)
        except PikPakError as error:
            if self.stop():
                link['status'] = 'partial'
                self.state.save()
                return 'stopped'
            if error.transient and error.replay_safe:
                return self._temporary_failure(job, error)
            link.update({'status': 'error', 'error': str(error)[:300],
                         'attempts': link['attempts'] + 1})
            self.state.save()
            self.log(f'读取分享失败 {job["share_id"][-8:]}: {error}', 'error')
            return 'throttled' if self.note_throttle(error) else 'error'
        # a listing that answers is proof the credentials work, so anything refused
        # further down is about that one file, not about the session
        self.auth_hits = 0
        files = sorted(report['files'], key=lambda node: node['size'])
        all_files = report.get('all_files', files)
        link.update({'status': 'active', 'folder': job['folder'], 'title': report['title'],
                     'total_bytes': sum(node['size'] for node in all_files), 'file_count': len(all_files),
                     'truncated': report['truncated']})
        if report['truncated']:
            # a capped listing must not be mistaken for "everything is done"
            self.log(f'{job["folder"]}: 枚举被 max_nodes 截断，可能有文件未列入，'
                     '请加大上限后重跑', 'warn')
        self.state.save()
        biggest = max((node['size'] for node in files), default=0)
        self.log(f'{job["folder"]}: {len(files)} 个文件 / {human(report["total"])}，'
                 f'最大单文件 {human(biggest)}'
                 + (f'，后缀过滤跳过 {report["skipped"]} 个' if report.get('skipped') else ''))
        if self.args.dry_run:
            return 'planned'
        if self.file_pattern is not None and not self.workspace_checked:
            if self.account_id and not self.workspace_id:
                self.workspace_id = self.client.prepare_workspace()
            if self.workspace_id:
                self.reclaim_workspace(0)
            self.workspace_checked = True
        dest_dir = os.path.join(self.args.dest, job['folder'])
        try:
            folder_paths = self.local_folder_paths(report, dest_dir)
            for local_dir in folder_paths.values():
                self.ensure_local_dir(local_dir)
        except (OSError, PikPakError) as error:
            link.update({'status': 'error', 'error': f'建立本地目录失败：{error}'})
            self.state.save()
            self.log(link['error'], 'error')
            return 'error'
        adopted = 0
        for position, node in enumerate(files, 1):
            previous_state = self.state.data['files'].get(file_key(key, node['id']), {}).get('state')
            if self.stop() or (self.files_left <= 0 and previous_state not in
                               ('done', 'downloaded', 'unverified')):
                link['status'] = 'partial'
                self.state.save()
                return 'stopped'
            recorded = file_key(key, node['id']) in self.state.data['files']
            record = self.state.file(node['id'], key)
            parent_dir = folder_paths.get(node.get('parent_id') or '')
            if parent_dir is None:
                link.update({'status': 'error', 'error': f'文件缺少父目录：{node["path"]}'})
                self.state.save()
                self.log(link['error'], 'error')
                return 'error'
            planned_local = self.dest_path(node, parent_dir)
            if not recorded:
                self.discard_partial(planned_local)
            if record.get('local') != planned_local and not (
                    record.get('state') == 'unverified'
                    and record.get('home') == planned_local):
                record['state'] = 'pending'
                record['local'] = planned_local
                record['home'] = planned_local
                record['quarantined'] = None
                record['verified_hash'] = None
                record['verified_mtime'] = None
            previous_hash = record.get('source_hash')
            changed_source = bool(previous_hash and node.get('hash')
                                  and previous_hash != node['hash'])
            changed_account_without_hash = bool(
                self.account_id and record.get('account_id')
                and record['account_id'] != self.account_id
                and (not previous_hash or not node.get('hash')))
            if changed_source or changed_account_without_hash:
                # Range-resuming bytes from an unidentified source can produce a
                # right-sized splice of two different files.
                home = record.get('home') or record.get('local')
                if home:
                    self.discard_partial(home)
                record['state'] = 'pending'
            record['source_hash'] = node.get('hash')
            record.update({'name': node['name'], 'size': node['size'], 'path': node['path'],
                           'local': record.get('local') or planned_local})
            if record['state'] == 'unverified':
                if size_on_disk(record.get('local')):
                    self.forget([record.get('restored_id')], node['size'])
                    # an hour of quota is not worth re-litigating an unproven rule on
                    # every pass, so the quarantined copy stays put until a human
                    # deletes it
                    continue
                # the quarantine was deleted: that is the ask to fetch it again
                record['state'] = 'pending'
                record['attempts'] = 0
                record['local'] = record.get('home') or record.get('local')
            if self.existing_matches(planned_local, node, record):
                adopted += 1
                if record['state'] == 'done':
                    continue
                finishing_download = record['state'] == 'downloaded'
                self.forget([record.get('restored_id')], node['size'])
                record['local'] = planned_local
                record['home'] = planned_local
                record['state'] = 'done'
                record['error'] = None
                self.state.save()
                if finishing_download:
                    self.recovery.progressed()
                self.log(f'已识别本地文件，跳过下载：{node["path"][:70]}', 'debug')
                continue
            if record['state'] in ('done', 'downloaded'):
                record['state'] = 'pending'
            if self.files_left <= 0:
                link['status'] = 'partial'
                self.state.save()
                return 'stopped'
            if self.quota_limit and node['size'] > self.quota_limit - SPACE_HEADROOM:
                # restoring this would fail half-way and leave the drive full
                record.update({'state': 'too_big',
                               'error': f'单文件 {human(node["size"])} 超过云盘配额'})
                self.state.save()
                self.log(f'  [{position}/{len(files)}] 跳过：{human(node["size"])} 超过云盘配额 '
                         f'{node["name"][:40]}', 'warn')
                continue
            space = self.space()
            needed = node['size'] + SPACE_HEADROOM
            resumed = False
            if record.get('restored_id') and record.get('account_id') == self.account_id:
                try:
                    cloud_file = self.client.file(record['restored_id'])
                    resumed = (cloud_file.get('kind') == 'drive#file'
                               and int(cloud_file.get('size') or 0) == node['size']
                               and not cloud_file.get('trashed'))
                except PikPakError as error:
                    if error.transient:
                        raise
            if not resumed and space['limit'] and space['free'] < needed:
                self.log(f'云盘空间不足：转存 {human(node["size"])} 需要约 {human(needed)}，'
                         f'可用 {human(space["free"])}', 'warn')
                try:
                    reclaimed = self.reclaim_workspace(needed)
                except PikPakError as error:
                    if error.transient:
                        raise
                    reclaimed = False
                    self.log(f'Pack From Shared 清理失败：{error}', 'warn')
                if not reclaimed:
                    record.update({'state': 'failed', 'error': '云盘空间不足，当前文件无法转存'})
                    link['status'] = 'partial'
                    self.state.save()
                    self.log(f'  [{position}/{len(files)}] 失败：云盘空间不足，无法转存 '
                             f'{node["name"][:40]}', 'error')
                    continue
            if shutil.disk_usage(self.args.dest).free < node['size'] + LOCAL_HEADROOM:
                self.log(f'目标盘空间不足（还差 {human(node["size"])}），停止', 'error')
                link['status'] = 'partial'
                self.state.save()
                return 'blocked'
            if self.files_done and self.args.gap:
                if self.wait_gap(self.args.gap):
                    link['status'] = 'partial'
                    self.state.save()
                    return 'stopped'
            if self.stop():
                link['status'] = 'partial'
                self.state.save()
                return 'stopped'
            self.files_left -= 1
            self.log(f'  [{position}/{len(files)}] {human(node["size"])} {node["path"][:70]}')
            partial_before = None
            try:
                started = time.time()
                record['state'] = 'restoring'
                record['attempts'] += 1
                self.state.save()
                self.log('转存中：正在准备云端副本', 'debug')
                restored = self.reuse_or_restore(job, node, record, report['token'])
                self.log('等待云端文件就绪', 'debug')
                self.wait_ready(restored, node['size'])
                if self.stop():
                    raise PikPakError('已中断（云端副本与本地进度已保留）')
                partial_before = self.partial_bytes(planned_local)
                local, how = self.fetch_to(restored, node, parent_dir, record)
                if how == 'unverified':
                    self.forget([restored], node['size'])
                    self.files_done += 1          # bytes landed; the verdict is separate
                    self.state.save()
                    continue
                record.update({'state': 'downloaded', 'local': local,
                               'seconds': round(time.time() - started, 1)})
                self.state.save()
                self.forget([restored], node['size'])
                record['state'] = 'done'
                record['error'] = None
                # a good copy is in place, so the bytes we could not vouch for are now
                # provably waste; drop them rather than leave a second copy forever
                stale = record.get('quarantined')
                if stale and os.path.exists(stale):
                    os.remove(stale)
                    self.log(f'  旧的未通过副本已清掉 {os.path.basename(stale)[:44]}')
                record['quarantined'] = None
                self.state.save()
                self.files_done += 1
                self.bytes_done += node['size']
                self.recovery.progressed()
                self.throttle_hits = 0      # the counter means *consecutive*
                secs = record.get('seconds') or 0
                detail = f'，均速 {human(node["size"] / secs)}/s' if secs else ''
                piece = record.get('hash_piece')
                if piece:
                    detail += f'，{piece >> 10} KiB 分片核对'
                self.log(f'    完成（{int(secs) // 60}分{int(secs) % 60:02d}秒{detail}），'
                         '云端已清理')
            except (PikPakError, OSError) as error:
                if isinstance(error, MutationOutcomeUnknown):
                    record['attempts'] = max(record['attempts'] - 1, 0)
                    record['state'] = 'retry'
                    record['error'] = str(error)[:300]
                    self.state.save()
                    self.log(f'云端写入结果未知，停止重发；下次启动检查副本：{error}', 'error')
                    return 'throttled'
                if self.stop():
                    record['state'] = 'retry'
                    record['error'] = str(error)[:300]
                    link['status'] = 'partial'
                    self.state.save()
                    self.log('本轮已中断；本地片段和已识别的云端副本保留供续传', 'warn')
                    return 'stopped'
                if isinstance(error, PikPakError) and error.transient:
                    partial_growth = 0
                    if record['state'] in ('downloaded', 'unverified'):
                        # The transfer used its file slot even if cloud cleanup
                        # failed. Later passes only need to finish that cleanup.
                        self.files_done += 1
                        self.bytes_done += node['size']
                    else:
                        if partial_before is not None:
                            partial_growth = self.partial_bytes(planned_local) - partial_before
                        record['attempts'] = max(record['attempts'] - 1, 0)
                        record['state'] = 'retry'
                        self.files_left += 1
                    record['error'] = str(error)[:300]
                    return self._temporary_failure(job, error, partial_growth=partial_growth)
                if isinstance(error, TrafficCapped):
                    # the cap is not this file's fault: hand back the attempt just
                    # spent so the next run still has the full budget for it
                    record['attempts'] = max(record['attempts'] - 1, 0)
                    record['state'] = 'pending'
                else:
                    record['state'] = 'failed' if record['attempts'] >= MAX_ATTEMPTS else 'retry'
                record['error'] = str(error)[:300]
                link['status'] = 'partial'
                self.state.save()
                self.log(f'    失败（{record["state"]}）: {error}', 'warn')
                try:
                    self.forget([record.get('restored_id')], node['size'])
                except PikPakError as cleanup_error:      # keep the reason, not the noise
                    self.log(f'    云端清理也没成功，稍后重试: {cleanup_error}', 'warn')
                if self.note_throttle(error):
                    return 'throttled'
                if record['state'] == 'failed':
                    continue
                return 'retry'
        if adopted:
            self.log(f'{job["folder"]}: 已识别 {adopted} 个本地文件，跳过下载')
        # decided from the ids this listing produced, not from the url field on the
        # records: a key format change must never be able to hide unfinished work
        selected = {node['id'] for node in files} if self.file_pattern is not None else set()
        pending = []
        for item in all_files:
            node_id = item['id']
            status = self.state.data['files'].get(file_key(key, node_id), {}).get('state')
            if status == 'done' or (status == 'too_big' and node_id not in selected):
                continue
            pending.append(node_id)
        link['status'] = 'done' if not pending and not report['truncated'] else 'incomplete'
        link['pending_files'] = len(pending)
        self.state.save()
        if selected:
            pending = [node_id for node_id in pending if node_id in selected]
        if pending:
            self.log(f'{job["folder"]}: 仍有 {len(pending)} 个文件未完成', 'warn')
        return 'ok' if not pending else 'incomplete'

    def run(self, jobs):
        if self.args.dry_run:
            if getattr(self.args, 'verify', False):
                return self.audit_existing(jobs[:self.args.limit or len(jobs)])
            for job in jobs[:self.args.limit or len(jobs)]:
                report = self.inventory(job)
                if self.file_pattern is not None:
                    for node in report['files']:
                        self.log(f'匹配：{node["path"]}（{human(node["size"])}）')
                self.log(f'{job["folder"]}: 计划 {len(report["files"])} 个文件 / '
                         f'{human(report["total"])}'
                         + (f'，后缀过滤跳过 {report["skipped"]} 个'
                            if report.get('skipped') else ''))
            return 0
        if self.args.inventory_only:
            self.quota_limit = self.space()['limit']
            return self.report(jobs)
        try:
            os.makedirs(self.args.dest, exist_ok=True)
        except OSError as error:
            self.log(f'目标目录建不出来：{self.args.dest}（{error}）', 'error')
            return 2
        if not os.access(self.args.dest, os.W_OK):
            self.log(f'目标目录不可写: {self.args.dest}', 'error')
            return 2
        self.state.reset_transient_failures()
        self.state.save()
        self.initialized = False
        if self.args.limit:
            jobs = jobs[:self.args.limit]

        def prepare():
            if self.file_pattern is None and jobs and self.account_id and not self.workspace_id:
                self.workspace_id = self.client.prepare_workspace()
            space = self.space()
            self.quota_limit = space['limit']
            account = f'账号 {self.account_label} | ' if self.account_label else ''
            self.log(f'{account}{len(jobs)} 个链接 -> {self.args.dest} | 云盘 '
                     f'{human(space["usage"])}/{human(space["limit"])} 已用'
                     f'（回收站 {human(space["in_trash"])}）| '
                     f'本地可用 {human(shutil.disk_usage(self.args.dest).free)} | '
                     f'并发 {self.args.connections} 段')
            if self.file_pattern is None and self.workspace_id:
                self.reclaim_workspace(0)
            self.initialized = True
            return 'ready'

        if self._retry_temporary(prepare, '下载准备 ') != 'ready':
            return 1
        pass_number = 1
        while not self.args.repeat or pass_number <= self.args.repeat:
            tally, before_done, before_bytes = collections.Counter(), self.files_done, self.bytes_done
            self.transient_failures = 0
            for position, job in enumerate(jobs, 1):
                if self.stop():
                    break
                self.log(f'— 第{pass_number}轮 [{position}/{len(jobs)}] {job["url"]}')
                result = self._retry_temporary(lambda: self.run_link(job),
                                               f'{job["folder"]} ')
                tally[result] += 1
                if result in ('throttled', 'network_exhausted', 'stopped') or self.stop():
                    break
            if self.stop():
                self.log(f'第 {pass_number} 轮已中断；进度已保存')
                return 1
            if tally.get('throttled'):
                return 4 if self.traffic_capped else 1
            if tally.get('network_exhausted') or tally.get('stopped'):
                return 1
            try:
                quota_note = ('云盘用量暂未刷新（临时请求失败）' if self.consecutive_failures
                              else f'云盘占用 {human(self.space()["usage"])}')
            except PikPakError as error:
                if not error.transient:
                    raise
                quota_note = '云盘用量暂不可读（网络异常，进度已保留）'
                self.log(f'查询轮末云盘用量失败：{error}', 'warn')
            self.log(f'第 {pass_number} 轮结束：{dict(tally)} | {quota_note}')
            if self.stop():
                return 1
            # only this run's list: leftovers from earlier link files, or links the
            # user has since dropped, must not force another pass and a non-zero exit
            if self.file_pattern is not None:
                unfinished = len(jobs) - tally['ok']
            else:
                unfinished = sum(self.state.link(job.get('key') or job_key(job))['status'] != 'done'
                                 for job in jobs)
            if not unfinished:
                return 0
            if self.files_done == before_done and self.bytes_done == before_bytes:
                # nothing landed this pass: circling again would only burn quota and
                # goodwill, so stop and let a human look
                self.log(f'{unfinished} 个链接仍未完成，且本轮零进展，停止重试。'
                         '请看上面的失败原因后重跑同一命令', 'error')
                return 1
            if self.args.repeat and pass_number >= self.args.repeat:
                break
            self.log(f'{unfinished} 个链接未完成，进入下一轮补齐')
            pass_number += 1
        self.log('仍有链接未完成；重跑同一命令即可从断点继续', 'warn')
        return 1

    def audit_existing(self, jobs):
        """Read-only check of local files against the current share listing."""
        # Path planning normally probes the volume by creating a temporary file.
        # An audit must be read-only; casefolded matching is the conservative choice.
        self._case_folded = True
        checked = missing = wrong = no_hash = failed = skipped = 0
        for job in jobs:
            try:
                report = self.inventory(job)
                folders = self.local_folder_paths(report,
                                                  os.path.join(self.args.dest, job['folder']))
            except PikPakError as error:
                failed += 1
                self.log(f'{job["folder"]}: 清单读取失败：{error}', 'error')
                continue
            skipped += report.get('skipped', 0)
            for node in report['files']:
                parent = folders.get(node.get('parent_id') or '')
                if parent is None:
                    failed += 1
                    self.log(f'文件缺少父目录：{node["path"]}', 'error')
                    continue
                path = self.dest_path(node, parent)
                if os.path.islink(path) or size_on_disk(path) is None:
                    missing += 1
                    self.log(f'本地缺失：{node["path"]}', 'warn')
                elif size_on_disk(path) != node['size']:
                    wrong += 1
                    self.log(f'大小不符：{node["path"]}', 'warn')
                elif not node.get('hash'):
                    no_hash += 1
                    self.log(f'云端无 hash，仅大小相符：{node["path"]}', 'warn')
                elif verify_content(path, node['hash'], self.hash_sizes()) is None:
                    wrong += 1
                    self.log(f'内容 hash 不符：{node["path"]}', 'warn')
                else:
                    checked += 1
        self.log(f'只读复核：{checked} 个 hash 相符，{missing} 个缺失，'
                 f'{wrong} 个不符，{no_hash} 个云端无 hash，{failed} 个无法检查'
                 + (f'，后缀过滤跳过 {skipped} 个' if skipped else ''))
        return 1 if missing or wrong or failed else 0

    def report(self, jobs):
        rows = []
        failed = 0
        skipped = 0
        for job in jobs:
            try:
                report = self.inventory(job)
            except PikPakError as error:
                failed += 1
                self.log(f'{job["share_id"][-10:]}: {error}', 'error')
                rows.append({'folder': job['folder'], 'share_id': job['share_id'],
                             'files': 0, 'bytes': 0, 'largest': 0, 'unfetchable': 0,
                             'title': '', 'error': str(error)[:160]})
                continue
            skipped += report.get('skipped', 0)
            files = report['files']
            largest = max((node['size'] for node in files), default=0)
            rows.append({'folder': job['folder'], 'share_id': job['share_id'],
                         'files': len(files), 'bytes': report['total'], 'largest': largest,
                         'unfetchable': sum(1 for node in files
                                            if node['size'] > self.quota_limit - SPACE_HEADROOM),
                         'title': report['title'], 'error': ''})
            self.log(f'  {job["folder"]:<24}{len(files):>5} 个  {human(report["total"]):>10}'
                     f'  最大 {human(largest)}')
        fields = ('folder', 'share_id', 'files', 'bytes', 'largest', 'unfetchable', 'title', 'error')
        directory = os.path.dirname(self.args.inventory_out)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(self.args.inventory_out, 'w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        total = sum(row['bytes'] for row in rows)
        blocked = sum(row['unfetchable'] for row in rows)
        self.log(f'清单写出 {self.args.inventory_out}: {len(rows)} 链接 / {human(total)}'
                 f' | 单文件超过云盘配额、无法下载 {blocked} 个'
                 + (f' | 后缀过滤跳过 {skipped} 个' if skipped else ''))
        return 1 if failed else 0

    def doctor(self):
        """Preflight a machine before a long unattended run.

        Everything in here has broken a deployment somewhere: a missing `curl`, a FIPS
        build that refuses SHA-1, a destination volume that folds case, an expired
        session noticed only after the fourth hour. Costs no cloud space, and takes no
        lock, so it is safe to run while a download is in flight. Returns 1 when
        something has to be fixed first, which makes it usable from a cron wrapper."""
        try:
            import fcntl
        except ImportError:
            fcntl = None
        import hashlib

        rows = []

        def check(name, level, detail):
            rows.append((name, level))
            print(f'  {name:<11}{level:<6}{detail}')

        print('环境预检（不占云盘额度，可在下载进行中跑）')
        check('python', 'ok' if sys.version_info >= (3, 10) else 'FAIL',
              f'{sys.version.split()[0]}，需要 >= 3.10')
        try:
            hashlib.sha1(b'probe').hexdigest()
            check('sha1', 'ok', '内容核对可用')
        except ValueError as error:                       # FIPS builds
            check('sha1', 'FAIL', f'SHA-1 被解释器拒绝，内容核对不可用：{error}')
        if fcntl is None:
            check('平台', 'FAIL', '没有 fcntl，本工具不支持这个平台（Windows 请用 WSL）')
        else:
            check('平台', 'ok', 'fcntl 单实例锁可用')
        curl = shutil.which('curl')
        if self.args.connections > 1:
            check('curl', 'ok' if curl else 'FAIL',
                  (curl + '（分段下载要用它）') if curl
                  else '缺 curl，而 --connections > 1 需要它：装 curl 或用 --connections 1')
        else:
            check('curl', 'ok' if curl else 'note',
                  '单流用 urllib，不需要 curl' if not curl else curl)
        # Each series holds its own progress; the account directory holds sessions.
        wanted, by_path = [], {}
        for label, path, needs_space in (('库目录', self.args.dest, True),
                                         ('账号目录', self.account_dir, False)):
            key = os.path.abspath(path)
            if key in by_path:
                by_path[key][0] += f'+{label}'
                continue
            row = [label, path, needs_space]
            by_path[key] = row
            wanted.append(row)
        for label, path, needs_space in wanted:
            if not os.path.isdir(path):
                # creating it is what a run would do anyway; doing it here turns
                # "no such path" into a reported failure instead of a traceback
                try:
                    os.makedirs(path, exist_ok=True)
                except OSError as error:
                    check(label, 'FAIL', f'{path} 建不出来：{error}')
                    continue
                check(label, 'ok', f'{path} 已创建')
            if not os.access(path, os.W_OK):
                check(label, 'FAIL', f'{path} 不可写')
                continue
            check(label, 'ok', f'{path} 可写')
            if needs_space:
                free = shutil.disk_usage(path).free
                check('剩余空间', 'ok' if free >= LOCAL_HEADROOM else 'FAIL',
                      f'{human(free)} 可用，{label}所在卷至少需要 {human(LOCAL_HEADROOM)}')
        series = []
        if os.path.isdir(self.args.dest):
            for name in os.listdir(self.args.dest):
                root = os.path.join(self.args.dest, name)
                state_path = os.path.join(root, DOT_DIR_NAME, 'state.json')
                if os.path.isdir(root) and not os.path.islink(root) and os.path.isfile(state_path):
                    series.append((root, State(state_path, root=root, read_only=True)))
        records = [rec for _, state in series for rec in state.data['files'].values()]
        done = [rec for rec in records if rec.get('state') == 'done']
        check('已有进度', 'ok', f'{len(series)} 个系列，{len(done)} 个完成记录 / {len(records)} 条')
        if self.case_insensitive():
            check('目的卷', 'note', '大小写不敏感：重名的不同大小写会改名让路（已按此处理）')
        if fcntl:
            busy = []
            for root, _ in series:
                lock_path = os.path.join(root, DOT_DIR_NAME, 'lock')
                if not os.path.isfile(lock_path):
                    continue
                with open(lock_path) as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        busy.append(os.path.basename(root))
            check('并发实例', 'warn' if busy else 'ok',
                  f'正在下载：{", ".join(busy)}' if busy else '没有系列被其他进程占用')
        proxies = {key: value for key, value in os.environ.items() if 'proxy' in key.lower()}
        if proxies:
            check('出口', 'ok', '、'.join(f'{key}={value}' for key, value in sorted(proxies.items())))
        else:
            # observed: a login worked only after the user exported *_proxy by hand —
            # neither urllib nor curl reads a system or desktop proxy configuration
            check('出口', 'note', '无 *_proxy 环境变量（urllib 与 curl 都不读系统/桌面代理'
                              '设置，只读环境变量；被 PikPak 按地址拒绝时看这里）')
        session = self.client.session
        if not session.access_token:
            check('会话', 'FAIL', '还没有可用会话；先运行 --login')
            return self._doctor_verdict(rows)
        minutes = int(session.expires_in() // 60)
        check('会话', 'ok' if session.data.get('refresh_token') else 'warn',
              f'user {session.user_id}，access_token 还有 {minutes} 分钟'
              + ('' if session.data.get('refresh_token') else '，且没有 refresh_token（到点就得重登）'))
        try:
            space = self.client.space()
            slots = self.client.offline_task_slots()
            check('账号', 'ok', f'云盘 {human(space["usage"])}/{human(space["limit"])}'
                              f'（回收站 {human(space["in_trash"])}）'
                              f'，离线任务位 {slots["usage"]}/{slots["limit"]}')
        except PikPakError as error:
            check('账号', 'FAIL', f'API 走不通：{error}')
            return self._doctor_verdict(rows)
        try:
            folders = [item for item in self.client.list_folder('*')
                       if item.get('kind') == 'drive#folder'
                       and item.get('name') == CLOUD_FOLDER_NAME]
            if len(folders) > 1:
                check('临时目录', 'FAIL', f'网盘根目录有 {len(folders)} 个 {CLOUD_FOLDER_NAME}')
                return self._doctor_verdict(rows)
            leftovers = self.client.list_folder(folders[0]['id']) if folders else []
        except PikPakError as error:
            check('云端残留', 'warn', f'列不出来：{error}')
        else:
            size = sum(int(item.get('size') or 0) for item in leftovers)
            check('云端残留', 'warn' if leftovers else 'ok',
                  f'{CLOUD_FOLDER_NAME} 内 {len(leftovers)} 项、{human(size)}；'
                  '只有空间不足时才会询问是否清理'
                  if leftovers else f'{CLOUD_FOLDER_NAME} 内没有待清理内容')
        return self._doctor_verdict(rows)

    @staticmethod
    def _doctor_verdict(rows):
        failed = [name for name, level in rows if level == 'FAIL']
        warned = [name for name, level in rows if level == 'warn']
        print(f'结论：{len(failed)} 项必须先处理'
              + (f'（{", ".join(failed)}）' if failed else '')
              + (f'，{len(warned)} 项提醒' if warned else ''))
        return 1 if failed else 0

    def status(self):
        """Per-folder progress plus an ETA from the throughput this run actually
        got, not a theoretical one."""
        by_link = collections.defaultdict(list)
        for rec in self.state.data['files'].values():
            by_link[rec.get('link_key')].append(rec)
        links = sorted(self.state.data['links'].items(), key=lambda kv: kv[1].get('order') or 999)
        if links:
            # a header with no rows underneath reads as broken output, which is exactly
            # what it looks like when --dest names a library that has no journal yet
            print(f"{'folder':<26}{'status':<12}{'files':>7}{'done':>6}"
                  f"{'bytes':>11}{'planned':>11}  progress")
        totals = {'got': 0, 'planned': 0, 'spent': 0.0, 'skipped': 0}
        for link_key, info in links:
            records = by_link.get(link_key, [])
            recorded_bytes = sum(rec['size'] for rec in records)
            planned = max(int(info.get('total_bytes') or 0), recorded_bytes)
            file_count = max(int(info.get('file_count') or 0), len(records))
            got = sum(rec['size'] for rec in records if rec['state'] == 'done')
            spent = sum(rec.get('seconds') or 0 for rec in records if rec['state'] == 'done')
            skipped = sum(rec['size'] for rec in records if rec['state'] == 'too_big')
            over = sum(1 for rec in records if rec['state'] == 'too_big')
            done = sum(1 for rec in records if rec['state'] == 'done')
            share = (got / planned * 100) if planned else 0
            note = f'  ({over} over quota)' if over else ''
            unverified = sum(1 for rec in records if rec['state'] == 'unverified')
            if unverified:
                note += f'  ({unverified} unverified)'
            folder = (info.get('folder') or link_key[-10:])[:25]
            print(f'{folder:<26}{(info.get("status") or "-"):<12}{file_count:>7}{done:>6}'
                  f'{human(got):>11}{human(planned):>11}  {share:5.1f}% '
                  f"{'#' * int(share / 4)}{note}")
            totals['got'] += got
            totals['planned'] += planned
            totals['spent'] += spent
            totals['skipped'] += skipped
        remaining = max(totals['planned'] - totals['got'] - totals['skipped'], 0)
        if totals['spent'] and totals['got']:
            rate = totals['got'] / totals['spent']
            hours = remaining / rate / 3600 if rate else 0
            print(f"合计 {human(totals['got'])} / {human(totals['planned'])}，"
                  f"实测 {human(rate)}/s，剩余 {human(remaining)} 约需 "
                  f'{hours:.0f} 小时（{hours / 24:.1f} 天）')
        partial = sorted({path + '.part' for rec in self.state.data['files'].values()
                          for path in (rec.get('local'), rec.get('home')) if path
                          and os.path.isfile(path + '.part')})
        for path in partial:
            age = time.time() - os.path.getmtime(path)
            print(f'下载中: {os.path.basename(path)[:52]}… {human(os.path.getsize(path))}'
                  f'（{age:.0f}s 前还在写）')
        if not links and not partial:
            print(f'{self.args.state_dir} 里没有任何进度记录：这个库还没跑过，'
                  '或者 --dest 没指到那个库（进度跟着库走）')
        free = disk_free(self.args.dest)
        print(f'本地剩余 {human(free)}' if free is not None else
              f'本地 {self.args.dest} 还没法测量')
        return 0
