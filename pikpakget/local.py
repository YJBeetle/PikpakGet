"""Private per-task transfer paths inside a series journal."""
import hashlib
import os
import shutil

from .errors import PikPakError
from .state import file_key


def partial_path(state_dir, record):
    key = file_key(record.get('link_key'), record['source_id'])
    name = hashlib.sha256(key.encode()).hexdigest() + '.part'
    return os.path.join(state_dir, 'partials', name)


def segment_dirs(target):
    parent = os.path.dirname(target) or '.'
    prefix = os.path.basename(target) + '.segs'
    if os.path.isdir(parent):
        for name in os.listdir(parent):
            if name.startswith(prefix) and name[len(prefix):].isdigit():
                yield os.path.join(parent, name)


def check_partial(target):
    parent = os.path.dirname(target)
    if os.path.islink(parent) or os.path.islink(target):
        raise PikPakError('下载片段路径不能是符号链接')
    for directory in segment_dirs(target):
        if os.path.islink(directory) or not os.path.isdir(directory):
            raise PikPakError('分段路径不是普通目录')
        with os.scandir(directory) as entries:
            if any(entry.is_symlink() for entry in entries):
                raise PikPakError('下载分段不能是符号链接')


def discard_partial(target):
    check_partial(target)
    if os.path.isfile(target):
        os.unlink(target)
    for directory in segment_dirs(target):
        shutil.rmtree(directory)
