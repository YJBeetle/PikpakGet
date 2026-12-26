"""Sequential grab pipeline: restore one file, download it, verify it, hand the
cloud space back, move on.

The order is forced by the drive quota, not by taste: a shared folder can be tens
of gigabytes while a free account has 6 GB of cloud space, and trashed bytes still
count against it. So each file gets its own restore → download → delete cycle, with
the plan written to disk before every side effect, which is what makes an
interrupted run resumable and a re-run harmless.
"""
import collections
import os
import shutil
import time

from . import reports
from .fragments import check_partial, discard_partial, partial_path
from .api import Client, PikPakError, TrafficCapped, account_dir
from .catalogue import parse_skip_ext, select_files
from .output import Log, human
from .progress import TransferProgress
from .state import State, file_key, job_key
from .local import LocalFilesMixin, MAX_ATTEMPTS, size_on_disk
from .workspace import SPACE_HEADROOM, WorkspaceMixin
from .stream import SegmentRefused, download_segments, download_stream, verify_content
from .errors import MutationOutcomeUnknown
from .network import (NETWORK_RETRY_WAITS, MAX_CONSECUTIVE_FAILURES, RecoveryState,
                      require_complete)

LOCAL_HEADROOM = 20_000_000_000       # ... and this much on the target volume
THROTTLE_STOP = 3                     # consecutive refusals before giving up
AUTH_STOP = 3                         # ... and consecutive 401/403s before blaming the session


class Pipeline(WorkspaceMixin, LocalFilesMixin):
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
        self._last_mismatch = None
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
        return select_files(walked, self.skip_ext, self.file_pattern)

    def fetch_to(self, file_id, node, dest_dir, record=None):
        final = self.dest_path(node, dest_dir)
        if record is None:
            record = {'source_id': node.get('id') or node['path']}
        # Callers may supply a simple logging function instead of the CLI logger.
        if not isinstance(self.log, Log):
            local, how = self._fetch_to(file_id, node, dest_dir, record)
        else:
            with TransferProgress(self.log, node['size'], self.partial_bytes(record)) as progress:
                local, how = self._fetch_to(file_id, node, dest_dir, record, progress.update)
        if how == 'transfer-ready':
            return self.promote(local, final, node, record)
        return local, how

    def _fetch_to(self, file_id, node, dest_dir, record=None, on_progress=None):
        self.ensure_local_dir(dest_dir)
        final = self.dest_path(node, dest_dir)
        part = partial_path(self.args.state_dir, record)
        check_partial(part)
        os.makedirs(os.path.dirname(part), mode=0o700, exist_ok=True)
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

    def _prepare_record(self, node, record, planned_local, recorded):
        if not recorded:
            discard_partial(partial_path(self.args.state_dir, record))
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
                              and previous_hash.upper() != node['hash'].upper())
        changed_account_without_hash = bool(
            self.account_id and record.get('account_id')
            and record['account_id'] != self.account_id
            and (not previous_hash or not node.get('hash')))
        if changed_source:
            record['verify_changed_source'] = True
            self.created.discard(record.get('restored_id'))
            record['restored_id'] = None
        resized = record.get('size') and record['size'] != node['size']
        if changed_source or changed_account_without_hash or resized:
            # Range-resuming bytes from an unidentified source can produce a
            # right-sized splice of two different files.
            discard_partial(partial_path(self.args.state_dir, record))
            record['state'] = 'pending'
        record['source_hash'] = node.get('hash')
        record.update({'name': node['name'], 'size': node['size'], 'path': node['path'],
                       'local': record.get('local') or planned_local})

    def _check_capacity(self, node, record, link, position):
        result = self._check_cloud_capacity(node, record, link, position)
        if result != 'ready':
            return result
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
        return 'ready'

    def _transfer_file(self, job, node, record, link, token, planned_local):
        restored = None
        partial_before = None
        try:
            started = time.time()
            record['state'] = 'restoring'
            record['attempts'] += 1
            self.state.save()
            self.log('转存中：正在准备云端副本', 'debug')
            restored = self.reuse_or_restore(job, node, record, token)
            self.log('等待云端文件就绪', 'debug')
            self.wait_ready(restored, node['size'])
            if self.stop():
                raise PikPakError('已中断（云端副本与本地进度已保留）')
            partial_before = self.partial_bytes(record)
            local, how = self.fetch_to(restored, node, os.path.dirname(planned_local), record)
            if how == 'unverified':
                self.forget([restored], node['size'])
                self.files_done += 1          # bytes landed; the verdict is separate
                self.state.save()
                return None
            record.pop('verify_changed_source', None)
            record.update({'state': 'downloaded', 'local': local,
                           'seconds': round(time.time() - started, 1)})
            self.state.save()
            cleaned = self.forget([restored], node['size'])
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
            cleanup = ('云端已清理' if cleaned else
                       '云端副本已保留' if self.args.no_delete else '已跳过云端清理')
            self.log(f'    完成（{int(secs) // 60}分{int(secs) % 60:02d}秒{detail}），{cleanup}')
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
                        partial_growth = self.partial_bytes(record) - partial_before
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
                if restored:
                    self.forget([restored], node['size'])
            except PikPakError as cleanup_error:      # keep the reason, not the noise
                self.log(f'    云端清理也没成功，稍后重试: {cleanup_error}', 'warn')
            if self.note_throttle(error):
                return 'throttled'
            if record['state'] == 'failed':
                return None
            return 'retry'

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
            self._prepare_record(node, record, planned_local, recorded)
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
                record.pop('verify_changed_source', None)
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
            capacity = self._check_capacity(node, record, link, f'{position}/{len(files)}')
            if capacity == 'skip':
                continue
            if capacity != 'ready':
                return capacity
            self.files_left -= 1
            self.log(f'  [{position}/{len(files)}] {human(node["size"])} {node["path"][:70]}')
            outcome = self._transfer_file(job, node, record, link, report['token'], planned_local)
            if outcome is not None:
                return outcome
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
        return reports.write_inventory(jobs, self.inventory, self.args.inventory_out,
                                       self.quota_limit - SPACE_HEADROOM, self.log)

    def doctor(self):
        return reports.doctor(self.args, self.account_dir, self.client,
                              self.case_insensitive, LOCAL_HEADROOM)

    def status(self):
        return reports.show_status(self.state, self.args)
