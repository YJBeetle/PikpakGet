"""Local share layout, partial accounting and content verification."""
import os
import tempfile
import time

from .catalogue import safe_name
from .errors import PikPakError
from .fragments import partial_path
from .stream import PIECE_SIZES, verify_content

MAX_ATTEMPTS = 3
QUARANTINE_SUFFIX = '.unverified'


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


class LocalFilesMixin:
    """Plan paths and commit verified transfers within one series."""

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

    def partial_bytes(self, record):
        part = partial_path(self.args.state_dir, record)
        segments = f'{part}.segs{self.args.connections}'
        if self.args.connections > 1 and os.path.isdir(segments):
            return sum(size_on_disk(os.path.join(segments, name)) or 0
                       for name in os.listdir(segments) if name.isdigit())
        return size_on_disk(part) or 0

    def existing_matches(self, path, node, record=None):
        """Adopt by path and size; --verify also checks a reported content hash,
        reusing the last verification while source hash, size and mtime all agree."""
        if os.path.islink(path) or size_on_disk(path) != node['size']:
            return False
        changed = (record or {}).get('verify_changed_source')
        if not changed and not getattr(self.args, 'verify', False):
            return True
        if changed and not node.get('hash'):
            return False
        expected = node.get('hash')
        if not expected:
            self.log(f'云端未提供 hash，按路径和大小确认：{node["path"][:70]}', 'warn')
            return True
        try:
            stat = os.stat(path)
            mtime = stat.st_mtime_ns
        except OSError:
            return False
        if (record is not None and record.get('verified_hash') == expected
                and record.get('verified_mtime') == mtime and record.get('hash_piece')):
            self.log(f'已有文件上次核对后未变化，跳过重算：{node["path"][:70]}', 'debug')
            return True
        # A second check just before moving a conflict should only reread
        # the file if it changed during cloud preparation.
        identity = (path, expected, stat.st_dev, stat.st_ino, stat.st_size, mtime, stat.st_ctime_ns)
        if self._last_mismatch == identity:
            return False
        piece = verify_content(path, expected, self.hash_sizes(record))
        self._last_mismatch = identity if piece is None else None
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
        """Keep unverified bytes beside their intended destination."""
        home = home or path
        doomed = home + QUARANTINE_SUFFIX
        if os.path.lexists(doomed):
            base = f'{doomed}-{time.strftime("%Y%m%d-%H%M%S")}'
            doomed = base
            suffix = 2
            while os.path.lexists(doomed):
                doomed = f'{base}-{suffix}'
                suffix += 1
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
