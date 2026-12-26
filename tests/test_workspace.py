import tempfile
import unittest
from argparse import Namespace
from unittest.mock import Mock

from pikpakget.errors import PikPakError, RestoreOutcomeUnknown
from pikpakget.pipeline import Pipeline


class TestWorkspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.args = Namespace(state_dir=tmp.name, max_files=0, no_delete=False)
        self.cloud = Mock()
        self.pipeline = Pipeline(self.args, Mock(), client=self.cloud,
                                 account_id='user', workspace_id='pack')
        self.pipeline.space = lambda: dict(usage=10, free=100)
        self.pipeline.wait_space_freed = Mock()
        self.pipeline.created.add('copy')
        self.record = self.pipeline.state.file('src', 'link')
        self.record.update(restored_id='copy', account_id='user')
        self.node = dict(id='src', size=10, hash='ABC')
        self.item = dict(id='copy', kind='drive#file', size=10, parent_id='pack', hash='ABC')

    def test_moved_copy_never_reused_or_deleted(self):
        self.cloud.file.return_value = dict(self.item, parent_id='personal')
        self.pipeline.forget(['copy'])
        self.pipeline.restore_one = Mock(return_value='fresh')
        self.assertEqual(self.pipeline.reuse_or_restore({}, self.node, self.record, ''), 'fresh')
        self.cloud.cleanup.assert_not_called()
        self.assertIsNone(self.record['restored_id'])

    def test_transient_probe_preserves_record(self):
        self.cloud.file.side_effect = PikPakError('EOF', network=True)
        with self.assertRaises(PikPakError):
            self.pipeline.reuse_or_restore({}, self.node, self.record, '')
        self.assertEqual(self.record['restored_id'], 'copy')
        self.cloud.restore.assert_not_called()
        self.cloud.cleanup.assert_not_called()

    def test_recheck_after_confirmation_excludes_moved_and_new_files(self):
        self.pipeline.confirm_cleanup = Mock(return_value=True)
        self.cloud.list_folder.side_effect = [[self.item], [dict(self.item, id='new')]]
        self.pipeline.reclaim_workspace(0)
        self.cloud.cleanup.assert_not_called()

    def test_accepted_restore_survives_poll_outage_and_restart(self):
        self.record['restored_id'] = None
        self.cloud.restore.return_value = {'restore_task_id': 'task'}
        self.cloud.list_folder.side_effect = [
            [], PikPakError('EOF', network=True), [self.item], [self.item]]
        job = dict(share_id='share')
        with self.assertRaises(PikPakError):
            self.pipeline.restore_one(job, self.node, self.record, 'token')
        self.args.yes = True
        restarted = Pipeline(self.args, Mock(), client=self.cloud,
                             account_id='user', workspace_id='pack')
        rec = restarted.state.file('src', 'link')
        self.assertEqual(rec['restore_task_id'], 'task')
        restarted.reclaim_workspace(0)
        self.cloud.cleanup.assert_not_called()
        self.assertEqual(restarted.reuse_or_restore(job, self.node, rec, 'token'), 'copy')
        self.assertNotIn('pending_restore', rec)
        self.cloud.restore.assert_called_once()

    def test_preflight_outage_allows_retry(self):
        self.cloud.list_folder.return_value = []
        self.cloud.restore.side_effect = PikPakError('captcha EOF', network=True)
        with self.assertRaises(PikPakError):
            self.pipeline.restore_one(dict(share_id='share'), self.node, self.record, '')
        self.assertNotIn('pending_restore', self.record)

    def test_unknown_reply_with_multiple_candidates_never_guesses_or_reposts(self):
        self.record['restored_id'] = None
        self.cloud.restore.side_effect = RestoreOutcomeUnknown('lost', network=True)
        self.cloud.list_folder.side_effect = [[], [self.item, dict(self.item, id='other')]]
        for _ in range(2):
            with self.assertRaises(RestoreOutcomeUnknown):
                self.pipeline.restore_one(dict(share_id='share'), self.node, self.record, '')
        self.assertIn('pending_restore', self.record)
        self.cloud.restore.assert_called_once()
        self.cloud.cleanup.assert_not_called()

    def test_moved_after_reuse_is_not_deleted(self):
        self.cloud.file.side_effect = [self.item, dict(self.item, parent_id='personal')]
        self.assertEqual(self.pipeline.reuse_or_restore({}, self.node, self.record, ''), 'copy')
        self.assertFalse(self.pipeline.forget(['copy']))
        self.cloud.cleanup.assert_not_called()
