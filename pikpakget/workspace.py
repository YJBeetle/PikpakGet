"""Cloud workspace operations for a single account and series journal."""
import json
import time

from .errors import PikPakError, RestoreOutcomeUnknown
from .output import human

SPACE_HEADROOM = 400_000_000
POLL_INTERVAL = 4
POLL_TIMEOUT = 1800


class WorkspaceMixin:
    """Manage Pack From Shared using the pipeline's client, state and stop signal."""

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

    def _pack_file(self, file_id):
        """Only a confirmed current child is eligible for reuse or deletion."""
        if not self.workspace_id:
            return None
        try:
            info = self.client.file(file_id)
        except PikPakError as error:
            if error.status == 404:
                return None
            raise
        if (info.get('kind') == 'drive#file' and not info.get('trashed')
                and info.get('parent_id') == self.workspace_id
                and info.get('id', file_id) == file_id):
            return info
        return None

    def _reusable_copy(self, record, node):
        restored = record.get('restored_id')
        if not restored:
            return None
        if record.get('account_id') == self.account_id:
            info = self._pack_file(restored)
            if (info and int(info.get('size') or 0) == node['size']
                    and (not node.get('hash') or not info.get('hash')
                         or node['hash'].upper() == info['hash'].upper())):
                return restored
            self.created.discard(restored)
        record['restored_id'] = None
        self.state.save()
        return None

    def reuse_or_restore(self, job, node, record, token):
        restored = self._reusable_copy(record, node)
        if restored:
            self.created.add(restored)
            return restored
        return self.restore_one(job, node, record, token)

    def _pending_restore(self, record):
        pending = record.get('pending_restore')
        if (pending and pending['account'] == self.account_id
                and pending['folder'] == self.workspace_id):
            return pending
        return None

    def restore_one(self, job, node, record, token):
        """Journal the directory snapshot before POST and reconcile before replay."""
        workspace = self.workspace_id
        if not workspace:
            raise PikPakError('没有网盘临时目录 ID，停止转存')
        pending = self._pending_restore(record)
        if pending and (pending['size'], pending['hash']) != (node['size'], node.get('hash')):
            raise RestoreOutcomeUnknown('分享内容已变，无法自动识别上次转存，请检查云端副本')
        if not pending:
            pending = dict(account=self.account_id, folder=workspace,
                           size=node['size'], hash=node.get('hash'),
                           before=[item['id'] for item in self.client.list_folder(workspace)],
                           deadline=time.time() + POLL_TIMEOUT)
            record['pending_restore'] = pending
            record.pop('restore_task_id', None)
            self.state.save()
            try:
                made = self.client.restore(job['share_id'], token, [node['id']], workspace)
                status = str(made.get('restore_status') or '').upper()
                if 'FAIL' in status or 'ERROR' in status:
                    raise PikPakError(f'转存被拒: {status} {json.dumps(made, ensure_ascii=False)[:200]}')
            except PikPakError as error:
                if error.replay_safe and not self.stop():
                    record.pop('pending_restore')
                    self.state.save()
                raise
            record['restore_task_id'] = made.get('restore_task_id')
            self.state.save()
        else:
            self.log('继续检查上次转存结果，暂不重复转存')
        workspace_before = set(pending['before'])

        def candidates():
            return [item for item in self.client.list_folder(workspace)
                    if item['id'] not in workspace_before and item.get('kind') == 'drive#file'
                    and not item.get('trashed')
                    and (not node['size'] or int(item.get('size') or 0) == node['size'])
                    and (not node.get('hash') or not item.get('hash')
                         or item['hash'].upper() == node['hash'].upper())]

        deadline = pending['deadline']
        while True:
            if self.stop():
                raise PikPakError('已中断（云端副本与本地进度已保留）')
            fresh = candidates()
            if len(fresh) > 1:
                raise RestoreOutcomeUnknown('临时目录出现多个匹配项，无法确认转存副本')
            if fresh:
                restored = fresh[0]['id']
                self.created.add(restored)
                record.pop('pending_restore')
                record['restored_id'] = restored
                record['account_id'] = self.account_id
                self.state.save()
                return restored
            if time.time() > deadline:
                raise RestoreOutcomeUnknown('未找到上次转存的副本，请检查 Pack From Shared')
            if self.wait_gap(POLL_INTERVAL):
                raise PikPakError('已中断，已保存转存进度')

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

    def forget(self, ids, size=0):
        """Remove copies we created. Anything not ours is left alone, always."""
        mine = [item for item in ids if item and item in self.created]
        if not mine or self.args.no_delete:
            return False
        before = self.space()['usage'] if not self.stop() else None
        eligible = [item for item in mine if self._pack_file(item)]
        if not eligible:
            self.log('无法确认副本仍在 Pack From Shared，跳过删除', 'warn')
            return False
        mine = eligible
        self.log('清理云端：正在删除已下载的副本', 'debug')
        self.client.cleanup(mine)
        self.created.difference_update(mine)
        if not self.stop():
            self.wait_space_freed(size, before)
        return True

    def reclaim_workspace(self, needed):
        """Ask before deleting anything, and touch only Pack From Shared."""
        if not self.workspace_id:
            return False
        items = self.client.list_folder(self.workspace_id)
        # Startup cleanup (including -y) must not remove an unclaimed result.
        for record in self.state.data['files'].values():
            pending = self._pending_restore(record)
            if pending:
                known = set(pending['before'])
                items = [item for item in items if item['id'] in known]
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
        current = {item['id'] for item in self.client.list_folder(self.workspace_id)}
        ids = [item for item in ids if item in current]
        if not ids:
            return self.space()['free'] >= needed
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

    def _check_cloud_capacity(self, node, record, link, position):
        if self.quota_limit and node['size'] > self.quota_limit - SPACE_HEADROOM:
            # restoring this would fail half-way and leave the drive full
            record.update({'state': 'too_big',
                           'error': f'单文件 {human(node["size"])} 超过云盘配额'})
            self.state.save()
            self.log(f'  [{position}] 跳过：{human(node["size"])} 超过云盘配额 '
                     f'{node["name"][:40]}', 'warn')
            return 'skip'
        space = self.space()
        needed = node['size'] + SPACE_HEADROOM
        resumed = self._pending_restore(record) or self._reusable_copy(record, node)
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
                self.log(f'  [{position}] 失败：云盘空间不足，无法转存 '
                         f'{node["name"][:40]}', 'error')
                return 'skip'
        return 'ready'
