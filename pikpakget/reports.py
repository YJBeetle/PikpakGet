"""Inventory CSV, environment diagnostics and local progress reports."""
import collections
import csv
import ipaddress
import json
import urllib.parse
import urllib.request
import os
import shutil
import sys
import time

from .fragments import partial_path
from .api import CLOUD_FOLDER_NAME, DOT_DIR_NAME, PikPakError
from .network import TRANSPORT_ERRORS
from .output import human
from .state import State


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


def write_inventory(jobs, inventory, output, capacity, log):
    rows = []
    failed = 0
    skipped = 0
    for job in jobs:
        try:
            report = inventory(job)
        except PikPakError as error:
            failed += 1
            log(f'{job["share_id"][-10:]}: {error}', 'error')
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
                                        if node['size'] > capacity),
                     'title': report['title'], 'error': ''})
        log(f'  {job["folder"]:<24}{len(files):>5} 个  {human(report["total"]):>10}'
                 f'  最大 {human(largest)}')
    fields = ('folder', 'share_id', 'files', 'bytes', 'largest', 'unfetchable', 'title', 'error')
    directory = os.path.dirname(output)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(output, 'w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    total = sum(row['bytes'] for row in rows)
    blocked = sum(row['unfetchable'] for row in rows)
    log(f'清单写出 {output}: {len(rows)} 链接 / {human(total)}'
             f' | 单文件超过云盘配额、无法下载 {blocked} 个'
             + (f' | 后缀过滤跳过 {skipped} 个' if skipped else ''))
    return 1 if failed else 0


def _proxy_route(host):
    value = urllib.request.getproxies().get('https')
    if not value:
        return '未配置 HTTPS 代理，透明代理另计'
    if urllib.request.proxy_bypass(host):
        return '已配置 HTTPS 代理，但此域名绕过代理'
    try:
        proxy = urllib.parse.urlsplit(value if '://' in value else '//' + value)
        if proxy.hostname:
            return f'{proxy.hostname}:{proxy.port}' if proxy.port else proxy.hostname
    except ValueError:
        pass
    return '代理地址格式异常'


def _area_access():
    # Use the public check without session headers or third-party IP services.
    url = 'https://access.mypikpak.com/access_controller/v1/area_accessible'
    try:
        with urllib.request.urlopen(url, timeout=6) as response:
            data = json.loads(response.read(16384))
        if not isinstance(data, dict) or type(data.get('accessible')) is not bool:
            raise ValueError
        ip = ipaddress.ip_address(data['ip'])
        prefix = 24 if ip.version == 4 else 48
        network = ipaddress.ip_network((ip, prefix), strict=False)
    except TRANSPORT_ERRORS + (ValueError, KeyError, TypeError):
        return 'warn', '地区检测未返回有效结果，无法判断分享是否可用'
    if data['accessible']:
        return 'ok', f'地区检测通过，检测服务看到的出口网段为 {network}'
    return 'warn', (f'地区检测未通过，检测服务看到的出口网段为 {network}。'
                    '请核对 access.mypikpak.com 和 api-drive.mypikpak.com 的实际分流')


def doctor(args, account_dir, client, case_insensitive, headroom):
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
    if args.connections > 1:
        check('curl', 'ok' if curl else 'FAIL',
              (curl + '（分段下载要用它）') if curl
              else '缺 curl，而 --connections > 1 需要它：装 curl 或用 --connections 1')
    else:
        check('curl', 'ok' if curl else 'note',
              '单流用 urllib，不需要 curl' if not curl else curl)
    # Each series holds its own progress; the account directory holds sessions.
    wanted, by_path = [], {}
    for label, path, needs_space in (('库目录', args.dest, True),
                                     ('账号目录', account_dir, False)):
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
            check('剩余空间', 'ok' if free >= headroom else 'FAIL',
                  f'{human(free)} 可用，{label}所在卷至少需要 {human(headroom)}')
    series = []
    if os.path.isdir(args.dest):
        for name in os.listdir(args.dest):
            root = os.path.join(args.dest, name)
            state_path = os.path.join(root, DOT_DIR_NAME, 'state.json')
            if os.path.isdir(root) and not os.path.islink(root) and os.path.isfile(state_path):
                series.append((root, State(state_path, root=root, read_only=True)))
    records = [rec for _, state in series for rec in state.data['files'].values()]
    done = [rec for rec in records if rec.get('state') == 'done']
    check('已有进度', 'ok', f'{len(series)} 个系列，{len(done)} 个完成记录 / {len(records)} 条')
    if case_insensitive():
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
    check('分享 API 代理', 'note', _proxy_route('api-drive.mypikpak.com'))
    check('地区检测代理', 'note', _proxy_route('access.mypikpak.com'))
    session = client.session
    if not session.access_token:
        check('会话', 'FAIL', '还没有可用会话；先运行 --login')
        return _doctor_verdict(rows)
    check('PikPak 地区', *_area_access())
    minutes = int(session.expires_in() // 60)
    check('会话', 'ok' if session.data.get('refresh_token') else 'warn',
          f'user {session.user_id}，access_token 还有 {minutes} 分钟'
          + ('' if session.data.get('refresh_token') else '，且没有 refresh_token（到点就得重登）'))
    try:
        space = client.space()
        slots = client.offline_task_slots()
        check('账号', 'ok', f'云盘 {human(space["usage"])}/{human(space["limit"])}'
                          f'（回收站 {human(space["in_trash"])}）'
                          f'，离线任务位 {slots["usage"]}/{slots["limit"]}')
    except PikPakError as error:
        check('账号', 'FAIL', f'API 走不通：{error}')
        return _doctor_verdict(rows)
    try:
        folders = [item for item in client.list_folder('*')
                   if item.get('kind') == 'drive#folder'
                   and item.get('name') == CLOUD_FOLDER_NAME]
        if len(folders) > 1:
            check('临时目录', 'FAIL', f'网盘根目录有 {len(folders)} 个 {CLOUD_FOLDER_NAME}')
            return _doctor_verdict(rows)
        leftovers = client.list_folder(folders[0]['id']) if folders else []
    except PikPakError as error:
        check('云端残留', 'warn', f'列不出来：{error}')
    else:
        size = sum(int(item.get('size') or 0) for item in leftovers)
        check('云端残留', 'warn' if leftovers else 'ok',
              f'{CLOUD_FOLDER_NAME} 内 {len(leftovers)} 项、{human(size)}；'
              '只有空间不足时才会询问是否清理'
              if leftovers else f'{CLOUD_FOLDER_NAME} 内没有待清理内容')
    return _doctor_verdict(rows)


def _doctor_verdict(rows):
    failed = [name for name, level in rows if level == 'FAIL']
    warned = [name for name, level in rows if level == 'warn']
    print(f'结论：{len(failed)} 项必须先处理'
          + (f'（{", ".join(failed)}）' if failed else '')
          + (f'，{len(warned)} 项提醒' if warned else ''))
    return 1 if failed else 0


def show_status(state, args):
    """Per-folder progress plus an ETA from the throughput this run actually
    got, not a theoretical one."""
    by_link = collections.defaultdict(list)
    for rec in state.data['files'].values():
        by_link[rec.get('link_key')].append(rec)
    links = sorted(state.data['links'].items(), key=lambda kv: kv[1].get('order') or 999)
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
    partial = []
    for rec in state.data['files'].values():
        path = partial_path(args.state_dir, rec)
        if rec.get('local') and os.path.isfile(path):
            partial.append((rec['local'], path))
    for local, path in sorted(partial):
        age = time.time() - os.path.getmtime(path)
        print(f'下载中: {os.path.basename(local)[:52]}.part… {human(os.path.getsize(path))}'
              f'（{age:.0f}s 前还在写）')
    if not links and not partial:
        print(f'{args.state_dir} 里没有任何进度记录：这个库还没跑过，'
              '或者 --dest 没指到那个库（进度跟着库走）')
    free = disk_free(args.dest)
    print(f'本地剩余 {human(free)}' if free is not None else
          f'本地 {args.dest} 还没法测量')
    return 0
