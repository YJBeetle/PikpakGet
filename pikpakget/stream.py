"""Byte transfer: one resumable stream, or several concurrent ranged curl
segments spliced together afterwards.

The CDN throttles each connection (~0.5-0.7 MB/s on a free account) and appears to
cap the account too, so extra segments buy a sublinear gain at best. Both paths
survive interruption: the stream keeps a `.part` file, segments keep their own
partial bytes, and either resumes where it stopped.

Refusals and starvation are logged apart on purpose. They look the same from a
non-zero exit code, but the right reaction is the opposite: an HTTP refusal means
back off and lower concurrency, a starved lane means segmentation is pointless here
and a single stream will be faster.
"""
import hashlib
import http.client
import re
import os
import shutil
import subprocess
import threading
import time

from .fragments import segment_dirs
from .api import PikPakError
from .network import (TRANSPORT_ERRORS, check_stop, interruptible_wait, transport_error,
                      require_complete)

CHUNK = 1 << 20
LAUNCH_STAGGER = 3                 # seconds between opening connections
STALL_LIMIT = 2048                 # bytes/s
STALL_SECONDS = 90                 # ... sustained, after which curl gives up
SEGMENT_RETRY_WAITS = (60, 300, 900)
PROBE_BYTES = 1

# PikPak's `hash` is not the SHA-1 of the file: it is the SHA-1 of the concatenated
# SHA-1s of each fixed-size block, the size being whatever the uploader's client used.
# There is no documented set of sizes and no upper bound on it — a downloaded library
# of 26 files came back as 1 MiB (15), 2 MiB (8) and 512 KiB (1), so the list below is
# a best guess at "what clients do", and `verify_content` returning None means *not
# proven*, which the caller must not read as "proven corrupt".
PIECE_SIZES = (1 << 20, 2 << 20, 512 << 10, 4 << 20, 8 << 20, 16 << 20, 32 << 20,
               256 << 10, 128 << 10, 64 << 10)


def _sha1(data=b''):
    """FIPS builds of Python refuse `hashlib.sha1` unless the caller says the use is
    not security-related; this is a content fingerprint, so it honestly can."""
    if _sha1.supports_flag is None:
        try:
            hashlib.sha1(usedforsecurity=False)
            _sha1.supports_flag = True
        except TypeError:
            _sha1.supports_flag = False
    if _sha1.supports_flag:
        return hashlib.sha1(data, usedforsecurity=False)
    return hashlib.sha1(data)


_sha1.supports_flag = None


def _read_block(handle, size):
    """`read` may come back short, and a Merkle fold needs exact block boundaries."""
    chunks = []
    want = size
    while want:
        part = handle.read(want)
        if not part:
            break
        chunks.append(part)
        want -= len(part)
    return b''.join(chunks)


def content_hash(path, piece):
    """SHA-1 over the concatenation of the SHA-1 of each `piece`-sized block."""
    outer = _sha1()
    with open(path, 'rb') as handle:
        while True:
            block = _read_block(handle, piece)
            if not block:
                break
            outer.update(_sha1(block).digest())
    return outer.hexdigest().upper()


def verify_content(path, expected, piece_sizes=PIECE_SIZES):
    """Which block size reproduces the server's hash, or None when none of them do.

    None is *not* proof of damage: it means the uploader used a block size this list
    does not contain. The caller decides what that costs — see Pipeline.promote, which
    keeps the bytes once no retries are left rather than deleting a file over a guess.
    A damaged file is the case where the size that used to work now folds to
    something else, and `piece_sizes` puts that remembered size first."""
    if not expected:
        return None
    wanted = expected.upper()
    for piece in piece_sizes:
        if piece and content_hash(path, piece) == wanted:
            return piece
    return None


class SegmentRefused(PikPakError):
    """The CDN answered a ranged request with 4xx/5xx. That is a policy signal, not
    a slow lane, so the caller should drop to a single connection and back off."""


def _segment_path(target, connections):
    """Segment ranges depend on the connection count, so each width gets its own
    directory and a narrower plan can never read another plan's partial bytes."""
    return f'{target}.segs{connections}'


def plan_segments(total, connections, seg_dir):
    """Split `total` bytes into `connections` ranges and report how much of each
    is already on disk, so every segment resumes independently."""
    if connections < 1:
        raise ValueError('connections must be >= 1')
    os.makedirs(seg_dir, exist_ok=True)
    _check_segment_size(seg_dir, total)
    edges = [total * i // connections for i in range(connections)] + [total]
    plan = []
    for index in range(connections):
        start, end = edges[index], edges[index + 1] - 1
        if end < start:
            continue
        path = os.path.join(seg_dir, f'{index:03d}')
        want = end - start + 1
        have = os.path.getsize(path) if os.path.exists(path) else 0
        if have > want:              # same rule as wipe_overshot, applied across processes
            os.remove(path)
            have = 0
        plan.append({'index': index, 'path': path, 'start': start, 'end': end,
                     'want': want, 'have': have, 'total': total})
    return plan


def _check_segment_size(seg_dir, total):
    """Wipe a segment directory that was built for a different file size.

    A resume assumes the bytes on disk are the prefix of the same content. If the
    sharer replaced the file behind the same id, that assumption is false and the
    old prefix would splice into the new file as corruption, so start clean."""
    marker = os.path.join(seg_dir, '.total')
    recorded = None
    if os.path.exists(marker):
        with open(marker, encoding='utf-8') as handle:
            recorded = handle.read().strip()
    if recorded is not None and recorded != str(total):
        for name in os.listdir(seg_dir):
            os.remove(os.path.join(seg_dir, name))
    # always record the current size, otherwise a wipe would repeat forever
    with open(marker, 'w', encoding='utf-8') as handle:
        handle.write(str(total))


def _segment_have(item):
    """Bytes usable for this segment *as an accounting figure*. A segment longer than
    its own range is corrupt and gets wiped by `wipe_overshot`; the cap here only
    keeps the round's progress arithmetic honest until that runs."""
    if not os.path.exists(item['path']):
        return 0
    return min(os.path.getsize(item['path']), item['want'])


def segment_request(item):
    """Range and size limit for the next attempt at a segment, read from disk so a
    retry resumes at the true current length instead of the length planned earlier.
    `--max-filesize` is the guard: if the CDN ever ignores the Range header, curl
    aborts rather than letting us append a whole second copy onto the segment."""
    have = _segment_have(item)
    remaining = item['want'] - have
    return {'have': have, 'remaining': remaining,
            'range': f"{item['start'] + have}-{item['end']}",
            'max_filesize': remaining}


def build_command(item, url):
    request = segment_request(item)
    return ['curl', '-sS', '--fail', '--speed-limit', str(STALL_LIMIT),
            '--speed-time', str(STALL_SECONDS), '--include', '--suppress-connect-headers',
            '--max-filesize', str(request['max_filesize']),
            '-r', request['range'], '-o', '-', '-A', 'Mozilla/5.0', url]


def wipe_overshot(plan, log=None):
    """Throw away any segment that ended up longer than its own range.

    This is the authoritative statement of the rule; `plan_segments` applies it to a
    segment left over from another process, and `_segment_have` merely refuses to
    count the tail.

    The extra bytes are the evidence of two writers appending the same file: the
    second started at an offset the first had already passed, so the middle is a
    shifted copy and only the *prefix* is right. Truncating to the range length then
    yields a file of the correct size with wrong bytes — observed on a 399 MB file,
    which was right up to byte 17,276,928 and wrong for the rest of its first
    segment. Two guards keep the state from recurring: `reap` terminates *and waits*
    for every curl before a new round opens the file, and `build_command` sends
    `--max-filesize` for the exact remaining count so a CDN that ignored the Range
    header cannot append a second copy. Refetching a whole segment is expensive;
    silently wrong bytes are worse."""
    wiped = []
    for item in plan:
        if os.path.exists(item['path']) and os.path.getsize(item['path']) > item['want']:
            os.remove(item['path'])
            item['have'] = 0
            wiped.append(item['index'])
    if wiped and log:
        log(f'段 {wiped} 写得比自身范围还长（两个写入者），整段丢弃重下', 'warn')
    return wiped


def reap(processes):
    """Terminate *and wait*: returning while a curl is still alive lets the next
    round open the same file in append mode alongside it, which is exactly how
    segments end up longer than their range."""
    for process in processes:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass  # a failed sink may terminate curl concurrently
    for process in processes:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _check_range(header, start, end, total):
    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', header or '', re.I)
    if match:
        first, last, length = map(int, match.groups())
        if (first == start and first <= last < length and last == (end if end is not None else length - 1)
                and (not total or length == total)):
            return length
    raise PikPakError('响应 Content-Range 与请求区间不符，保留原片段',
                      network=True, action='download')


def _read_segment_headers(pipe, bounds):
    # curl emits headers before body bytes. Do not let a retry append another
    # header block to the payload. The segment scheduler handles retries.
    status = pipe.readline(65536).split()
    if not status:
        return False  # no HTTP response, leave diagnosis to the existing probe
    if len(status) < 2 or status[1] != b'206':
        raise PikPakError('分段请求未返回 HTTP 206', network=True, action='download')
    try:
        headers = http.client.parse_headers(pipe)
    except http.client.HTTPException as error:
        raise PikPakError('分段响应头损坏', network=True, action='download') from error
    _check_range(headers.get('Content-Range'), *bounds)
    return True


def _drain(process, path):
    """Re-block curl's output into CHUNK-sized writes.

    curl's write callback emits ~16 KiB pieces; the destination volume (a ZFS
    dataset tuned for 1 MiB records, typically) sees far fewer, larger writes
    this way."""
    try:
        bounds = getattr(process, 'bounds', None)
        if bounds and not _read_segment_headers(process.stdout, bounds):
            return
        with open(path, 'ab') as handle:
            shutil.copyfileobj(process.stdout, handle, CHUNK)
    except (OSError, PikPakError) as error:
        process.sink_error = error
        try:
            process.terminate()
        except ProcessLookupError:
            pass  # curl may already have exited while its pipe was being drained
    finally:
        try:
            process.stdout.close()
        except OSError as error:
            if getattr(process, 'sink_error', None) is None:
                process.sink_error = error


def _finish_segment_processes(processes):
    """Retire every producer and writer before files can be reused or removed."""
    reap(processes)
    for process in processes:
        sink = getattr(process, 'sink', None)
        if sink:
            # A timeout would leave an old writer racing the next retry or cleanup.
            # Filesystem writes cannot safely be cancelled from another thread.
            sink.join()
    for process in processes:
        error = getattr(process, 'sink_error', None)
        if error is not None:
            raise error


def _spawn(item, url):
    """Fetch one segment's remaining bytes in append mode."""
    request = segment_request(item)
    if request['remaining'] <= 0:
        return None
    process = subprocess.Popen(build_command(item, url), stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    process.bounds = (item['start'] + request['have'], item['end'], item['total'])
    process.sink_error = None
    process.sink = threading.Thread(target=_drain, args=(process, item['path']),
                                    daemon=True)
    process.sink.start()
    return process


def probe_status(url, start=0, log=None, note=''):
    """Ask the CDN for one byte to learn *why* a segment failed. A 206 means the
    lane was simply starved; 4xx/5xx means it was refused."""
    command = ['curl', '-s', '-o', os.devnull, '-w', '%{http_code}', '--max-time', '25',
               '-r', f'{start}-{start + PROBE_BYTES - 1}', '-A', 'Mozilla/5.0', url]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=40)
        code = result.stdout.strip() or f'exit{result.returncode}'
    except (subprocess.TimeoutExpired, OSError) as error:
        code = f'{type(error).__name__}'
    verdict = '被拒' if code and code[0] in '45' else '可达'
    if log:
        log(f'探测 HTTP {code} -> {verdict}（{note}）', 'warn')
    return code


def download_stream(url, target, expected_size=0, resume_from=0, timeout=STALL_SECONDS,
                    on_progress=None, stop=lambda: False):
    """Fetch a whole file into `target`, resuming with Range when the server
    honours it. Returns the number of bytes on disk.

    `stop` is checked between blocks: this is the path README recommends
    (`--connections 1`) and the one the tool falls back to after refusals or
    starvation, so an unchecked loop made Ctrl-C mean hours on a large file. The
    socket timeout bounds the rest of it — a read that has seen no byte for that
    long is a dead connection anyway, so waiting longer only delays the interrupt."""
    import urllib.error
    import urllib.request
    headers = {'User-Agent': 'Mozilla/5.0', 'Accept-Encoding': 'identity'}
    written = resume_from
    if resume_from:
        headers['Range'] = f'bytes={resume_from}-'
    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        raise PikPakError(f'下载被拒: HTTP {error.code}', status=error.code,
                          throttled=error.code in (403, 429, 503)) from error
    except TRANSPORT_ERRORS as error:
        raise transport_error(error, action='download') from error
    with response:
        if response.status == 206:
            expected_size = _check_range(response.headers.get('Content-Range'),
                                         resume_from, None, expected_size)
        elif response.status == 200 or (request.type == 'file' and response.status is None):
            written = 0  # full response, restart from the beginning
        else:
            raise PikPakError(f'下载响应状态异常 HTTP {response.status}', network=True)
        started = time.time()
        # Filesystem failures must reach the pipeline as OSError, not as a
        # network failure that refunds the attempt and encourages more traffic.
        with open(target, 'ab' if written else 'wb') as handle:
            while True:
                if stop():
                    raise PikPakError('已中断（.part 已保留，重跑即续传）')
                try:
                    block = response.read(CHUNK)
                except TRANSPORT_ERRORS as error:
                    raise transport_error(error, action='download') from error
                if not block:
                    break
                handle.write(block)
                written += len(block)
                if on_progress:
                    on_progress(written, time.time() - started)
    require_complete(written, expected_size)
    return written


def download_segments(url_of, target, total, connections, wait=time.sleep,
                      stop=lambda: False, log=lambda message, level='info': None,
                      on_progress=None):
    """Download `total` bytes with several concurrent segments, then splice them
    into `target` in order.

    Connections open one at a time, and a round that makes no progress gives up on
    segmentation instead of paying another back-off wait for it."""
    def pause(seconds):
        interruptible_wait(seconds, stop, sleep=wait, interval=0.2)

    check_stop(stop)
    seg_dir = _segment_path(target, connections)
    for stale in segment_dirs(target):
        if stale != seg_dir:
            shutil.rmtree(stale, ignore_errors=True)
    plan = plan_segments(total, connections, seg_dir)
    started = time.monotonic()

    def report_progress():
        if on_progress:
            on_progress(sum(_segment_have(item) for item in plan),
                        time.monotonic() - started)

    report_progress()
    last_progress = True        # back off only when a round actually got nowhere
    for attempt in range(len(SEGMENT_RETRY_WAITS) + 1):
        check_stop(stop)
        wait_seconds = 0 if last_progress else SEGMENT_RETRY_WAITS[attempt - 1]
        missing = [item for item in plan if _segment_have(item) < item['want']]
        if not missing:
            break
        before = sum(_segment_have(item) for item in plan)
        if wait_seconds:
            log(f'{len(missing)} 段未完成，等待 {wait_seconds}s 后第 {attempt} 次退避重试', 'warn')
            pause(wait_seconds)
        elif attempt:
            log(f'{len(missing)} 段继续（上一轮有进展，不退避）', 'debug')
        running = []
        try:
            for position, item in enumerate(missing):
                if position:
                    pause(LAUNCH_STAGGER)
                check_stop(stop)
                url = url_of()
                check_stop(stop)
                process = _spawn(item, url)
                if process is not None:
                    running.append((item, process))
            for item, process in running:
                while process.poll() is None:
                    for _, active in running:
                        error = getattr(active, 'sink_error', None)
                        if error is not None:
                            raise error
                    report_progress()
                    pause(2)
        finally:
            _finish_segment_processes([process for _, process in running])
        check_stop(stop)
        wipe_overshot(plan, log)
        gained = sum(_segment_have(item) for item in plan)
        report_progress()
        last_progress = gained > before
        if gained <= before:
            # one probe turns "unknown failure" into a decision we can act on: a
            # refusal means stop, a starved lane merely means this round was unlucky
            code = probe_status(url_of(), log=log,
                                note=f'段 {missing[0]["index"] if missing else "-"} 无进展')
            if code[:1] in ('4', '5'):
                raise SegmentRefused(f'分段被拒（HTTP {code}），改用单连接并退避', status=int(code or 0))
    short = [item for item in plan if _segment_have(item) < item['want']]
    if short:
        raise PikPakError('分段多次未完成，暂停本文件: 段 '
                          + ','.join(str(item['index']) for item in short), network=True)
    check_stop(stop)
    with open(target, 'wb') as out:
        for item in plan:
            remaining = item['want']
            with open(item['path'], 'rb') as handle:
                while remaining > 0:                # never read the overshoot tail
                    check_stop(stop)
                    block = handle.read(min(8 << 20, remaining))
                    if not block:
                        break
                    out.write(block)
                    remaining -= len(block)
            if remaining:
                raise PikPakError(f"段 {item['index']} 实际字节不足 {item['want'] - remaining}")
    shutil.rmtree(seg_dir, ignore_errors=True)
    return os.path.getsize(target)
