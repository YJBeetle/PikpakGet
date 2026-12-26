"""Parse input links and select files from a share listing."""
import csv
import fnmatch
import os
import re

from .api import DOT_DIR_NAME, PikPakError, parse_share_url, share_root_id
from .state import job_key


def _clip_bytes(text, limit):
    """Cut a string to at most `limit` UTF-8 bytes without splitting a character."""
    encoded = text.encode('utf-8')
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode('utf-8', 'ignore')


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
    if text.casefold() == DOT_DIR_NAME:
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


def select_files(walked, skip_ext, file_pattern):
    files = [node for node in walked['nodes'] if not node['is_folder']]
    skipped = 0
    if skip_ext:
        kept = []
        for node in files:
            if os.path.splitext(node['name'])[1].lstrip('.').casefold() in skip_ext:
                skipped += 1
            else:
                kept.append(node)
        files = kept
    all_files = files
    folders = [node for node in walked['nodes'] if node['is_folder']]
    if file_pattern is not None:
        if walked.get('truncated'):
            raise PikPakError('分享清单被截断，无法完整匹配 --file')
        # Brackets are common in filenames. Only * and ? are special.
        pattern = file_pattern.replace('[', '[[]').split('/')
        files = []
        for node in all_files:
            parts = node['path'].split('/')
            if len(parts) == len(pattern) and all(
                    fnmatch.fnmatchcase(part, glob) for part, glob in zip(parts, pattern)):
                files.append(node)
        if not files:
            raise PikPakError(f'--file 未匹配到可下载文件：{file_pattern}，'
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
