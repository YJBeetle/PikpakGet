"""Tests for the pure logic. Synthetic data only — no live account, no real links."""
import base64
import collections
import hashlib
import json
import os
import tempfile
import time
import unittest

import argparse

from pikpakget.api import captcha_sign, parse_share_url, share_root_id
from pikpakget.catalogue import load_folder_map, parse_skip_ext, read_links, safe_name
from pikpakget.output import human
from pikpakget.pipeline import AUTH_STOP
from pikpakget import local
from pikpakget.state import State
from pikpakget.stream import plan_segments

# The login, the device id and config.json are anchored in the account directory,
# so a test that builds a Client has to redirect that home: left alone it would
# write a device id into whoever runs the suite.
os.environ['PIKPAKGET_HOME'] = tempfile.mkdtemp(prefix='pikpakget-home-')


class TestShareUrl(unittest.TestCase):
    def test_plain_link(self):
        self.assertEqual(parse_share_url('https://mypikpak.com/s/EXAMPLEID1234567890ab'),
                         ('EXAMPLEID1234567890ab', ''))

    def test_link_with_password(self):
        share, code = parse_share_url('https://mypikpak.com/s/EXAMPLEID1234567890ab?password=42')
        self.assertEqual((share, code), ('EXAMPLEID1234567890ab', '42'))

    def test_surrounding_text_is_fine(self):
        share, _ = parse_share_url('打开 https://mypikpak.com/s/EXAMPLEID1234567890ab 保存')
        self.assertEqual(share, 'EXAMPLEID1234567890ab')

    def test_rejects_other_hosts(self):
        with self.assertRaises(ValueError):
            parse_share_url('https://example.com/s/EXAMPLEID1234567890ab')

    def test_root_id_is_the_last_folder_of_the_path(self):
        self.assertEqual(share_root_id('https://mypikpak.com/s/EXAMPLEID1234567890ab'), '')
        self.assertEqual(share_root_id('nonsense'), '')
        self.assertEqual(
            share_root_id('https://mypikpak.com/s/EXAMPLEID1234567890ab/F1/F2?password=42'),
            'F2')

    def test_url_folder_ids_are_xor_decoded(self):
        self.assertEqual(
            share_root_id('https://mypikpak.com/s/VOI_jbW1wK4JM2fj1iha0UElo1/'
                          'AAAzHZ_B1IcHk4P6jYbQU5mjo1_VOI/AAh3OLzHS16i3-n6evHr95r9o2_VOp'),
            'VOpItQlyi_Cr7I4ZrNmxJtvYo2')

    def test_decode_round_trips_the_web_encode(self):
        from pikpakget.api import decode_share_file_id

        def b64e(data):
            return base64.urlsafe_b64encode(data).decode().rstrip('=')

        def b64d(text):
            return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))

        sid = 'VOI_jbW1wK4JM2fj1iha0UElo1'
        fid = 'VOpItQlyi_Cr7I4ZrNmxJtvYo2'
        mixed = bytes(a ^ b for a, b in zip(b64d(fid[:-2]), b64d(sid[:-2])))
        encoded = b64e(mixed) + fid[-2:] + '_' + fid[:3]
        self.assertEqual(decode_share_file_id(encoded, sid), fid)
        self.assertEqual(decode_share_file_id(fid, sid), fid)


class TestSafeName(unittest.TestCase):
    def test_path_separators_cannot_escape(self):
        base = os.path.abspath('/library/FXX')
        for name in ('../../etc/passwd', 'a/../b', '.'):
            cleaned = safe_name(name)
            self.assertNotIn('/', cleaned)
            # what actually matters: the component always lands inside its directory
            self.assertTrue(os.path.normpath(os.path.join(base, cleaned))
                            .startswith(base + os.sep), cleaned)

    def test_windows_separators_and_control_chars(self):
        self.assertNotIn('\x00', safe_name('a\x00b/c'))

    def test_long_multibyte_names_are_clamped(self):
        name = safe_name('标' * 400)
        self.assertLessEqual(len(name.encode('utf-8')), 240)

    def test_extension_survives_truncation(self):
        name = safe_name('前缀' * 200 + '.mp4')
        self.assertTrue(name.endswith('.mp4'))

    def test_blank_names_fall_back(self):
        self.assertEqual(safe_name('   '), 'untitled')
        self.assertEqual(safe_name(''), 'untitled')


class TestLinksFile(unittest.TestCase):
    def write(self, text, suffix='.txt'):
        handle = tempfile.NamedTemporaryFile('w', suffix=suffix, delete=False, encoding='utf-8')
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_order_is_preserved_and_comments_ignored(self):
        path = self.write('# header\n\nhttps://mypikpak.com/s/AAA1111111111111111\n'
                          'https://mypikpak.com/s/BBB2222222222222222\n')
        jobs, problems = read_links(path)
        self.assertEqual(problems, [])
        self.assertEqual([job['share_id'] for job in jobs],
                         ['AAA1111111111111111', 'BBB2222222222222222'])
        self.assertEqual([job['order'] for job in jobs], [1, 2])

    def test_tab_column_overrides_folder(self):
        path = self.write('https://mypikpak.com/s/AAA1111111111111111\tExampleSeries\n')
        jobs, _ = read_links(path)
        self.assertEqual(jobs[0]['folder'], 'ExampleSeries')

    def test_folder_path_in_link_becomes_root_id(self):
        path = self.write('https://mypikpak.com/s/AAA1111111111111111/BBB222/CCC333\n')
        jobs, problems = read_links(path)
        self.assertEqual(problems, [])
        self.assertEqual(jobs[0]['root_id'], 'CCC333')
        self.assertEqual(jobs[0]['url'],
                         'https://mypikpak.com/s/AAA1111111111111111/BBB222/CCC333')

    def test_folder_map_applies_without_a_column(self):
        links = self.write('https://mypikpak.com/s/AAA1111111111111111\n')
        mapping = self.write('https://mypikpak.com/s/AAA1111111111111111,MappedName\n', '.csv')
        jobs, _ = read_links(links, load_folder_map(mapping))
        self.assertEqual(jobs[0]['folder'], 'MappedName')

    def test_folder_map_skips_blank_lines_before_tsv_header(self):
        mapping = self.write('\nurl\tfolder\nhttps://mypikpak.com/s/AAA1111111111111111\tSeries\n', '.tsv')
        self.assertEqual(load_folder_map(mapping)['AAA1111111111111111'], 'Series')

    def test_empty_or_missing_folder_map_has_a_clear_error(self):
        from pikpakget.api import PikPakError
        empty = self.write('url,folder\n', '.csv')
        with self.assertRaisesRegex(PikPakError, '没有可用'):
            load_folder_map(empty)
        with self.assertRaisesRegex(PikPakError, '读不了'):
            load_folder_map(empty + '.missing')

    def test_bad_lines_are_reported_not_crashing(self):
        path = self.write('https://mypikpak.com/s/AAA1111111111111111\nnonsense line\n')
        jobs, problems = read_links(path)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(problems), 1)
        self.assertIn(':2', problems[0])

    def test_default_folder_when_nothing_maps(self):
        path = self.write('https://mypikpak.com/s/AAA1111111111111111\n')
        jobs, _ = read_links(path)
        self.assertEqual(jobs[0]['folder'], os.path.splitext(os.path.basename(path))[0])

    def test_filename_fallback_is_per_input_and_preserves_inner_dots(self):
        with tempfile.TemporaryDirectory() as root:
            for name, expected in [('拘束屋.txt', '拘束屋'), ('另一个.合集.txt', '另一个.合集')]:
                path = os.path.join(root, name)
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('https://mypikpak.com/s/AAA1111111111111111\t\n')
                jobs, _ = read_links(path)
                self.assertEqual(jobs[0]['folder'], expected)

    def test_folder_selection_priority(self):
        path = self.write('https://mypikpak.com/s/AAA1111111111111111\t行内目录\n'
                          'https://mypikpak.com/s/BBB2222222222222222\n'
                          'https://mypikpak.com/s/CCC3333333333333333\n')
        jobs, _ = read_links(path, {'AAA1111111111111111': '不会使用',
                                    'BBB2222222222222222': '映射目录'}, '指定默认')
        self.assertEqual([job['folder'] for job in jobs], ['行内目录', '映射目录', '指定默认'])


class TestSegments(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def plan(self, total, connections, prefill=None):
        for name, size in (prefill or {}).items():
            with open(os.path.join(self.dir, name), 'wb') as handle:
                handle.truncate(size)
        return plan_segments(total, connections, self.dir)

    def test_ranges_cover_the_file_exactly(self):
        plan = self.plan(1000, 4)
        self.assertEqual(plan[0]['start'], 0)
        self.assertEqual(plan[-1]['end'], 999)
        self.assertEqual(sum(item['want'] for item in plan), 1000)
        for previous, following in zip(plan, plan[1:]):
            self.assertEqual(following['start'], previous['end'] + 1)

    def test_resume_starts_from_what_is_on_disk(self):
        plan = self.plan(1000, 4, {'001': 60})
        resumed = next(item for item in plan if item['index'] == 1)
        self.assertEqual(resumed['have'], 60)
        self.assertEqual(resumed['want'], 250)

    def test_oversized_stale_segment_is_discarded(self):
        plan = self.plan(1000, 4, {'002': 999})
        stale = next(item for item in plan if item['index'] == 2)
        self.assertEqual(stale['have'], 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir, '002')))

    def test_single_connection_covers_everything(self):
        plan = self.plan(4096, 1)
        self.assertEqual(len(plan), 1)
        self.assertEqual((plan[0]['start'], plan[0]['end']), (0, 4095))

    def test_more_connections_than_bytes(self):
        plan = self.plan(2, 8)
        self.assertEqual(sum(item['want'] for item in plan), 2)

    def test_a_dropped_download_stream_is_marked_network(self):
        import urllib.error
        import urllib.request
        from pikpakget.api import PikPakError
        import pikpakget.stream as stream
        original = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(
            urllib.error.URLError('SSL EOF'))
        self.addCleanup(setattr, urllib.request, 'urlopen', original)
        with self.assertRaises(PikPakError) as caught:
            stream.download_stream('http://host/file', os.path.join(self.dir, 'x.part'))
        self.assertTrue(caught.exception.network)


class RunLinkHarness(unittest.TestCase):
    """Drives the real run_link loop with the network and the cloud-side cleanup
    replaced. The main chain had no coverage, which is exactly where four of the
    reported bugs lived."""

    def setUp(self):
        import argparse
        import pikpakget.pipeline as pipeline_module
        from pikpakget.pipeline import Log, Pipeline
        self.module = pipeline_module
        self.dir = tempfile.mkdtemp()
        self.lib = os.path.join(self.dir, 'lib')
        os.makedirs(self.lib)
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'), dest=self.lib,
                                  max_files=0, connections=1, gap=0, repeat=0,
                                  dry_run=False, inventory_only=False, limit=0,
                                  no_delete=True)
        self.pipeline = Pipeline(args, Log(quiet=True))
        self.pipeline.quota_limit = 6442450944
        self.pipeline.space = lambda: {'limit': 6442450944, 'usage': 0, 'in_trash': 0,
                                       'free': 6442450944}
        self.pipeline.forget = lambda *a, **k: None
        self.pipeline.wait_ready = lambda *a, **k: {}
        self.pipeline.reuse_or_restore = lambda job, node, record, token: 'RESTORED'
        # the library volume's free space is the environment, not the behaviour under
        # test: a CI runner with <20 GB free would otherwise return 'blocked'
        import types
        real_shutil = self.module.shutil
        self.addCleanup(setattr, self.module, 'shutil', real_shutil)
        plenty = types.SimpleNamespace(free=100 << 40)
        self.module.shutil = types.SimpleNamespace(disk_usage=lambda path: plenty,
                                                  which=real_shutil.which,
                                                  rmtree=real_shutil.rmtree)
        self.pipeline.client.download_url = lambda fid: ('http://host/file', {})
        self.addCleanup(setattr, pipeline_module, 'download_stream', pipeline_module.download_stream)
        self.downloads = []

    def partial(self, source='SHAREFILE1', link='https://mypikpak.com/s/EXAMPLEID1111111111'):
        from pikpakget.fragments import partial_path
        path = partial_path(self.pipeline.args.state_dir, {'link_key': link, 'source_id': source})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def fake_stream(self, url, target, expected=0, resume=0, *rest, **kwargs):
        self.downloads.append((target, expected))
        with open(target, 'wb') as handle:
            handle.truncate(expected)
        return expected

    def run_one(self, name='a.mp4', size=100, path=None, digest=None):
        self.module.download_stream = self.fake_stream
        node = {'id': 'SHAREFILE1', 'name': name, 'size': size,
                'path': path or name, 'hash': digest, 'is_folder': False}
        self.pipeline.inventory = lambda job: {
            'title': 'Series', 'token': 'TOKEN', 'files': [node],
            'total': size, 'folders': 0, 'truncated': False}
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
               'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'Series', 'order': 1}
        return self.pipeline.run_link(job), node


class TestWalkRoot(unittest.TestCase):
    def client_with(self, pages):
        from pikpakget.api import Client
        client = Client.__new__(Client)
        client.share_info = lambda share_id, pass_code='': {
            'pass_code_token': 'T', 'title': 'share', 'file_num': 1}
        asked = []

        def children(share_id, token, parent_id):
            asked.append(parent_id)
            return iter(pages.get(parent_id, []))

        client.share_children = children
        return client, asked

    def test_root_id_starts_inside_the_linked_folder(self):
        client, asked = self.client_with({
            'D2': [{'id': 'F1', 'name': 'a', 'kind': 'drive#file', 'size': '1'},
                   {'id': 'D3', 'name': 'sub', 'kind': 'drive#folder'}],
            'D3': [{'id': 'F2', 'name': 'b', 'kind': 'drive#file', 'size': '2'}],
        })
        walked = client.walk_share('S', root_id='D2')
        self.assertEqual(asked, ['D2', 'D3'])
        self.assertEqual([node['path'] for node in walked['nodes']],
                         ['a', 'sub', 'sub/b'])

    def test_empty_linked_folder_is_an_error(self):
        from pikpakget.api import PikPakError
        client, _ = self.client_with({})
        with self.assertRaisesRegex(PikPakError, '链接指定的文件夹'):
            client.walk_share('S', root_id='D2')


class TestSubfolderInventory(RunLinkHarness):
    def test_inventory_passes_the_root_id_to_the_walk(self):
        seen = []

        def walk(share_id, pass_code, root_id=''):
            seen.append(root_id)
            return {'nodes': [{'id': 'F1', 'name': 'a.mp4', 'size': 10,
                               'path': 'a.mp4', 'is_folder': False}],
                    'title': 't', 'pass_code_token': 'T', 'truncated': False}

        self.pipeline.client.walk_share = walk
        report = self.pipeline.inventory({'share_id': 'S', 'pass_code': '',
                                          'root_id': 'D2'})
        self.assertEqual(seen, ['D2'])
        self.assertEqual(len(report['files']), 1)


class TestInterruptibleClient(RunLinkHarness):
    def client(self):
        from pikpakget.api import Client
        return Client(session_path=None)

    def test_call_stops_before_any_request(self):
        from pikpakget.api import PikPakError
        client = self.client()
        client.stop = lambda: True
        client._raw = lambda *a, **k: self.fail('must not send')
        with self.assertRaisesRegex(PikPakError, '已中断'):
            client.call('GET', '/v1/files')

    def test_backoff_wait_is_interruptible(self):
        import types
        import pikpakget.api as api
        client = self.client()
        states = iter([False, True])
        client.stop = lambda: next(states)
        real_time = api.time
        api.time = types.SimpleNamespace(monotonic=real_time.monotonic,
                                         time=real_time.time, sleep=lambda s: None)
        self.addCleanup(setattr, api, 'time', real_time)
        with self.assertRaisesRegex(api.PikPakError, '已中断'):
            client._wait(240)

    def drip_client(self, stopped):
        import types
        import urllib.request
        import pikpakget.api as api
        client = self.client()
        client.stop = lambda: stopped[0]
        clock = [0.0]

        class Drip:
            status = 200

            def read(self, size):
                clock[0] += 30
                return b'x'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        real_time = api.time
        api.time = types.SimpleNamespace(monotonic=lambda: clock[0],
                                         time=real_time.time, sleep=real_time.sleep)
        self.addCleanup(setattr, api, 'time', real_time)
        original = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: Drip()
        self.addCleanup(setattr, urllib.request, 'urlopen', original)
        return client

    def test_a_drip_feeding_read_hits_the_total_deadline(self):
        client = self.drip_client([False])
        status, body = client._raw('GET', 'https://host/x')
        self.assertIsNone(status)
        self.assertIn('总时限', body['error_description'])

    def test_stop_during_read_raises_immediately(self):
        from pikpakget.api import PikPakError
        stopped = [False]
        client = self.drip_client(stopped)

        def flip():
            stopped[0] = True
            return True

        client.stop = flip
        with self.assertRaisesRegex(PikPakError, '已中断'):
            client._raw('GET', 'https://host/x')

    def test_restore_polling_stops(self):
        from pikpakget.api import PikPakError
        self.pipeline.stop = lambda: True
        self.pipeline.workspace_id = 'W'
        self.pipeline.client.list_folder = lambda parent: []
        self.pipeline.client.restore = lambda *a, **k: {}
        with self.assertRaisesRegex(PikPakError, '已中断'):
            self.pipeline.restore_one({'share_id': 'S'}, {'id': 'F', 'size': 1}, {}, 'T')


class TestVerifyCache(RunLinkHarness):
    def prepare(self):
        self.pipeline.args.verify = True
        path = os.path.join(self.lib, 'Series', 'a.mp4')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.truncate(100)
        node = {'id': 'F', 'name': 'a.mp4', 'size': 100, 'path': 'a.mp4', 'hash': 'ABC'}
        return path, node

    def test_an_unchanged_file_skips_the_rehash(self):
        path, node = self.prepare()
        record = {'verified_hash': 'ABC', 'verified_mtime': os.stat(path).st_mtime_ns,
                  'hash_piece': 1 << 20}
        original = local.verify_content
        local.verify_content = lambda *a, **k: self.fail('must reuse the cache')
        self.addCleanup(setattr, local, 'verify_content', original)
        self.assertTrue(self.pipeline.existing_matches(path, node, record))

    def test_a_changed_mtime_rehashes_and_updates_the_cache(self):
        path, node = self.prepare()
        record = {'verified_hash': 'ABC', 'verified_mtime': 1, 'hash_piece': 1 << 20}
        calls = []

        def fake(path, expected, pieces):
            calls.append(expected)
            return 1 << 20

        original = local.verify_content
        local.verify_content = fake
        self.addCleanup(setattr, local, 'verify_content', original)
        self.assertTrue(self.pipeline.existing_matches(path, node, record))
        self.assertEqual(calls, ['ABC'])
        self.assertEqual(record['verified_mtime'], os.stat(path).st_mtime_ns)

    def test_a_fresh_download_records_the_verified_mtime(self):
        digest = fold(b'\0' * 100, 1 << 20)
        status, _ = self.run_one(size=100, digest=digest)
        self.assertEqual(status, 'ok')
        record = self.pipeline.state.file('SHAREFILE1')
        final = os.path.join(self.lib, 'Series', 'a.mp4')
        self.assertEqual(record['verified_hash'], digest)
        self.assertEqual(record['verified_mtime'], os.stat(final).st_mtime_ns)


class TestNetworkBudget(RunLinkHarness):
    def test_no_delete_never_reports_cloud_cleanup(self):
        messages = []
        self.pipeline.log = lambda message, *args: messages.append(message)
        self.pipeline.args.no_delete = True
        self.assertEqual(self.run_one()[0], 'ok')
        self.assertTrue(any('云端副本已保留' in m for m in messages))
        self.assertFalse(any('云端已清理' in m for m in messages))

    def test_short_download_retains_partial_and_attempt_budget(self):
        def short_stream(url, target, expected=0, resume=0, **kwargs):
            with open(target, 'wb') as handle:
                handle.write(b'x' * (expected - 1))
            return expected - 1

        self.fake_stream = short_stream
        status, _ = self.run_one(size=100)
        self.assertEqual(status, 'retry')
        record = self.pipeline.state.file('SHAREFILE1')
        self.assertEqual(record['attempts'], 0)
        self.assertEqual(os.path.getsize(self.partial()), 99)

    def test_network_failure_does_not_consume_file_attempts(self):
        from pikpakget.api import PikPakError
        self.pipeline.reuse_or_restore = lambda *a, **k: (_ for _ in ()).throw(
            PikPakError('网络请求结果未知', network=True))
        status, _ = self.run_one(size=100)
        self.assertEqual(status, 'retry')
        record = self.pipeline.state.file('SHAREFILE1')
        self.assertEqual(record['attempts'], 0, 'a long outage must not fail the file')
        self.assertEqual(record['state'], 'retry')

    def test_logic_failure_still_consumes_attempts(self):
        from pikpakget.api import PikPakError
        self.pipeline.reuse_or_restore = lambda *a, **k: (_ for _ in ()).throw(
            PikPakError('转存被拒: FAILED'))
        status, _ = self.run_one(size=100)
        self.assertEqual(status, 'retry')
        self.assertEqual(self.pipeline.state.file('SHAREFILE1')['attempts'], 1)


class TestCondensedOutput(RunLinkHarness):
    def run_logged(self, **kwargs):
        import contextlib
        import io
        from pikpakget.pipeline import Log
        self.pipeline.log = Log()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status, node = self.run_one(**kwargs)
        return status, buffer.getvalue()

    def test_success_logs_one_completion_line_without_stages(self):
        status, out = self.run_logged(size=100, digest=fold(b'\0' * 100, 1 << 20))
        self.assertEqual(status, 'ok')
        self.assertIn('完成（', out)
        self.assertIn('1024 KiB 分片核对', out)
        self.assertNotIn('转存中', out)
        self.assertNotIn('校验中', out)
        self.assertNotIn('清理云端', out)

    def test_verbose_restores_stage_lines(self):
        import contextlib
        import io
        from pikpakget.pipeline import Log
        self.pipeline.log = Log(verbose=True)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status, _ = self.run_one(size=100, digest=fold(b'\0' * 100, 1 << 20))
        self.assertEqual(status, 'ok')
        self.assertIn('转存中', buffer.getvalue())
        self.assertIn('内容 hash 已核对', buffer.getvalue())

    def test_adopted_files_are_counted_not_listed(self):
        os.makedirs(os.path.join(self.lib, 'Series'), exist_ok=True)
        with open(os.path.join(self.lib, 'Series', 'a.mp4'), 'wb') as handle:
            handle.truncate(100)
        status, out = self.run_logged(size=100)
        self.assertEqual(status, 'ok')
        self.assertIn('已识别 1 个本地文件，跳过下载', out)
        self.assertNotIn('已识别本地文件，跳过下载：', out)


class TestSkipExt(RunLinkHarness):
    def walk(self, nodes):
        self.pipeline.client.walk_share = lambda share_id, pass_code, **kwargs: {
            'nodes': nodes, 'title': 'Series', 'pass_code_token': 'TOKEN',
            'truncated': False}

    def test_parse_normalizes_dots_case_and_blanks(self):
        self.assertEqual(parse_skip_ext(' TXT , .nfo ,, '), frozenset({'txt', 'nfo'}))
        self.assertEqual(parse_skip_ext(''), frozenset())
        self.assertEqual(parse_skip_ext(None), frozenset())

    def test_inventory_filters_and_counts_skipped(self):
        self.pipeline.skip_ext = parse_skip_ext('txt')
        self.walk([
            {'id': 'F1', 'name': '广告.TXT', 'size': 226, 'path': '广告.TXT',
             'is_folder': False},
            {'id': 'F2', 'name': 'movie.mp4', 'size': 100, 'path': 'movie.mp4',
             'is_folder': False},
            {'id': 'D1', 'name': 'folder', 'size': 0, 'path': 'folder',
             'is_folder': True},
        ])
        report = self.pipeline.inventory({'share_id': 'S', 'pass_code': ''})
        self.assertEqual([node['id'] for node in report['files']], ['F2'])
        self.assertEqual(report['skipped'], 1)
        self.assertEqual(report['total'], 100)

    def test_skipped_files_are_not_downloaded_and_link_completes(self):
        self.pipeline.skip_ext = parse_skip_ext('txt')
        self.walk([
            {'id': 'F1', 'name': 'ad.txt', 'size': 226, 'path': 'ad.txt',
             'is_folder': False},
            {'id': 'F2', 'name': 'movie.mp4', 'size': 100, 'path': 'movie.mp4',
             'is_folder': False},
        ])
        self.module.download_stream = self.fake_stream
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
               'folder': 'Series', 'order': 1,
               'key': 'https://mypikpak.com/s/EXAMPLEID1111111111'}
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual([target for target, _ in self.downloads], [self.partial('F2')])
        self.assertFalse(os.path.exists(os.path.join(self.lib, 'Series', 'ad.txt')))
        self.assertEqual(self.pipeline.state.link(job['key'])['status'], 'done')


def fold(content, piece):
    """PikPak's hash rule, written out here so a passing implementation cannot be
    the same mistake twice over: sha1 over the concatenated sha1 of each block."""
    outer = hashlib.sha1()
    for offset in range(0, len(content), piece):
        outer.update(hashlib.sha1(content[offset:offset + piece]).digest())
    return outer.hexdigest().upper()


class TestContentHash(unittest.TestCase):
    """Reverse engineered from real files: the block size is whatever the uploader's
    client used — 1 MiB on most, 512 KiB on one."""

    def setUp(self):
        import pikpakget.stream as stream
        self.stream = stream
        self.dir = tempfile.mkdtemp()

    def write(self, name, content):
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as handle:
            handle.write(content)
        return path

    def test_a_file_shorter_than_one_block(self):
        content = b'hello pikpak' * 7
        self.assertEqual(self.stream.content_hash(self.write('small.bin', content), 1 << 20),
                         fold(content, 1 << 20))

    def test_whole_blocks_plus_a_partial_tail(self):
        content = bytes(range(256)) * 20000            # 5 MB + 192 KB tail
        path = self.write('mid.bin', content)
        for piece in (1 << 20, 512 << 10, 4 << 20):
            self.assertEqual(self.stream.content_hash(path, piece), fold(content, piece))

    def test_verify_reports_the_block_size_that_reproduces_the_server(self):
        content = os.urandom(1 << 20) + b'x' * 1000
        path = self.write('fold.bin', content)
        self.assertEqual(self.stream.verify_content(path, fold(content, 512 << 10)), 512 << 10)
        self.assertEqual(self.stream.verify_content(path, fold(content, 1 << 20)), 1 << 20)

    def test_a_shifted_middle_with_the_right_length_does_not_verify(self):
        content = b'a' * (1 << 20) + b'b' * 8192
        good = fold(content, 1 << 20)
        damaged = content[:4096] + content[4096 + 1024:] + content[-1024:]
        self.assertEqual(len(damaged), len(content), 'the byte count check stays green')
        self.assertIsNone(self.stream.verify_content(self.write('bad.bin', damaged), good))

    def test_nothing_to_check_is_not_a_failure(self):
        path = self.write('any.bin', b'bytes')
        self.assertIsNone(self.stream.verify_content(path, None))
        self.assertIsNone(self.stream.verify_content(path, ''))


class TestContentVerificationOnPromote(RunLinkHarness):
    """The last line of defense: a file can be exactly the right length and wrong
    inside, and only the server's hash can tell."""

    def test_a_file_that_reproduces_the_server_hash_is_kept(self):
        status, node = self.run_one(size=100, digest=fold(b'\0' * 100, 1 << 20))
        self.assertEqual(status, 'ok')
        self.assertTrue(os.path.exists(os.path.join(self.lib, 'Series', 'a.mp4')))

    def test_a_downloaded_file_remembers_the_block_size_it_verified_at(self):
        status, node = self.run_one(size=100, digest=fold(b'\0' * 100, 1 << 20))
        self.assertEqual(status, 'ok')
        self.assertEqual(self.pipeline.state.file('SHAREFILE1')['hash_piece'], 1 << 20)

    def test_a_wrong_file_is_dropped_and_never_marked_done(self):
        status, node = self.run_one(size=100, digest='0' * 40)
        self.assertEqual(status, 'retry')
        final = os.path.join(self.lib, 'Series', 'a.mp4')
        self.assertFalse(os.path.exists(final))
        self.assertFalse(os.path.exists(self.partial()), 'a retry must not resume bad bytes')
        record = self.pipeline.state.file('SHAREFILE1')
        self.assertEqual(record['state'], 'retry')
        self.assertIn('内容 hash', record['error'])

    def test_a_refetch_replaces_the_quarantine_and_clears_the_reference(self):
        doomed = os.path.join(self.lib, 'Series', 'a.mp4.unverified')
        os.makedirs(os.path.dirname(doomed), exist_ok=True)
        with open(doomed, 'wb') as handle:
            handle.write(b'junk' * 25)
        home = os.path.join(self.lib, 'Series', 'a.mp4')
        self.pipeline.state.file('SHAREFILE1',
                                 'https://mypikpak.com/s/EXAMPLEID1111111111').update(
            {'state': 'pending', 'local': home, 'home': home, 'quarantined': doomed})
        self.assertEqual(self.run_one(size=100, digest=fold(b'\0' * 100, 1 << 20))[0], 'ok')
        self.assertTrue(os.path.exists(home))
        self.assertFalse(os.path.exists(doomed), 'the copy nobody could vouch for is gone')
        self.assertIsNone(self.pipeline.state.file('SHAREFILE1')['quarantined'])

    def test_a_file_without_a_server_hash_still_lands(self):
        status, node = self.run_one(size=100)
        self.assertEqual(status, 'ok')
        self.assertTrue(os.path.exists(os.path.join(self.lib, 'Series', 'a.mp4')))


class TestExistingFileRecognition(RunLinkHarness):
    """Existing files are adopted before cloud restore; strict scans stay read-only."""

    def existing(self, content, digest):
        folder = os.path.join(self.lib, 'Series')
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, 'movie.mp4')
        with open(path, 'wb') as handle:
            handle.write(content)
        node = {'id': 'SHAREFILE1', 'name': 'movie.mp4', 'size': len(content),
                'path': 'movie.mp4', 'hash': digest, 'is_folder': False}
        self.pipeline.inventory = lambda ignored: {
            'title': 'Series', 'token': 'TOKEN', 'files': [node],
            'total': len(content), 'folders': 0, 'truncated': False}
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
               'folder': 'Series', 'order': 1}
        return job, path

    def test_default_adopts_same_path_and_size_without_hashing(self):
        job, path = self.existing(b'a' * 1024, fold(b'b' * 1024, 1 << 20))
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.pipeline.state.file('SHAREFILE1')['state'], 'done')
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), b'a' * 1024)

    def test_changed_source_requires_hash_even_after_interrupted_check(self):
        job, path = self.existing(b'a' * 100, fold(bytes(100), 1 << 20))
        record = self.pipeline.state.file('SHAREFILE1', job['url'])
        record.update(state='done', local=path, size=100, source_hash=fold(b'a' * 100, 1 << 20))
        node = self.pipeline.inventory(job)['files'][0]
        self.pipeline._prepare_record(node, record, path, True)
        self.pipeline.state.save()
        self.module.download_stream = self.fake_stream
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(len(self.downloads), 1)
        self.assertNotIn('verify_changed_source', record)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), bytes(100))
        self.assertTrue(any('.conflict-' in name for name in os.listdir(os.path.dirname(path))))

    def test_conflict_is_hashed_once_unless_local_file_changes(self):
        from unittest.mock import patch
        job, path = self.existing(b'a' * 100, fold(bytes(100), 1 << 20))
        self.pipeline.args.verify = True
        node = self.pipeline.inventory(job)['files'][0]
        with patch.object(local, 'verify_content', wraps=local.verify_content) as verify:
            self.assertFalse(self.pipeline.existing_matches(path, node))
            self.assertFalse(self.pipeline.existing_matches(path, node))
            self.assertEqual(verify.call_count, 1)
            replacement = path + '.replacement'
            with open(replacement, 'wb') as handle:
                handle.write(bytes(100))
            os.replace(replacement, path)
            self.assertTrue(self.pipeline.existing_matches(path, node))
            self.assertEqual(verify.call_count, 2)

    def test_changed_hash_matches_existing_content_without_transfer(self):
        job, path = self.existing(b'a' * 100, fold(b'a' * 100, 1 << 20))
        record = self.pipeline.state.file('SHAREFILE1', job['url'])
        record.update(state='done', local=path, size=100, source_hash='OLD')
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(record['verified_hash'], record['source_hash'])
        self.assertNotIn('verify_changed_source', record)
        self.assertFalse(self.downloads)

    def test_verify_redownloads_same_size_wrong_content_and_preserves_old_bytes(self):
        job, path = self.existing(b'a' * 1024, fold(bytes(1024), 1 << 20))
        self.pipeline.args.verify = True
        self.module.download_stream = self.fake_stream
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(len(self.downloads), 1)
        self.assertTrue(any(name.startswith('movie.mp4.conflict-')
                            for name in os.listdir(os.path.dirname(path))))
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), bytes(1024))

    def test_verify_rechecks_a_file_already_marked_done(self):
        job, path = self.existing(b'a' * 1024, fold(bytes(1024), 1 << 20))
        self.pipeline.state.file('SHAREFILE1', self.module.job_key(job)).update(
            {'state': 'done', 'local': path, 'home': path, 'size': 1024})
        self.pipeline.args.verify = True
        self.module.download_stream = self.fake_stream
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(len(self.downloads), 1)

    def test_verify_without_remote_hash_falls_back_to_size(self):
        job, _ = self.existing(b'a' * 1024, None)
        self.pipeline.args.verify = True
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertEqual(self.downloads, [])

    def test_verify_dry_run_reports_mismatch_without_changing_file_or_state(self):
        job, path = self.existing(b'a' * 1024, fold(b'b' * 1024, 1 << 20))
        self.pipeline.args.verify = True
        self.pipeline.args.dry_run = True
        self.assertEqual(self.pipeline.run([job]), 1)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), b'a' * 1024)
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.pipeline.state.data['files'], {})


class TestPartWithoutProgress(RunLinkHarness):
    def test_completed_part_and_segment_lookalikes_survive(self):
        self.run_one(name='a.part', size=10)
        folder = os.path.join(self.lib, 'Series')
        other = os.path.join(folder, 'a.part.segs4')
        os.mkdir(other)
        self.pipeline.inventory = lambda job: {
            'title': 'Series', 'token': 'T', 'files': [
                dict(id='second', name='a', path='a', size=20, hash=None, is_folder=False)],
            'total': 20, 'folders': 0, 'truncated': False}
        self.assertEqual(self.pipeline.run_link(dict(
            url='https://mypikpak.com/s/EXAMPLEID1111111111', share_id='S',
            folder='Series', order=1)), 'ok')
        self.assertEqual(os.path.getsize(os.path.join(folder, 'a.part')), 10)
        self.assertTrue(os.path.isdir(other))
        self.assertEqual(os.path.getsize(os.path.join(folder, 'a')), 20)

    def test_partial_key_includes_link(self):
        self.assertNotEqual(self.partial('x', 'a'), self.partial('x', 'b'))

    def test_existing_complete_file_still_clears_untracked_partial(self):
        folder = os.path.join(self.lib, 'Series')
        os.makedirs(folder)
        final = os.path.join(folder, 'movie.mp4')
        with open(final, 'wb') as handle:
            handle.write(bytes(10))
        with open(self.partial(), 'wb') as handle:
            handle.write(b'old')
        result, _ = self.run_one(name='movie.mp4', size=10)
        self.assertEqual(result, 'ok')
        self.assertFalse(os.path.exists(self.partial()))
        self.assertEqual(self.downloads, [])

    def test_missing_file_record_discards_only_current_file_fragments(self):
        folder = os.path.join(self.lib, 'Series')
        os.makedirs(folder)
        partial = self.partial()
        other = os.path.join(folder, 'other.mp4.part')
        with open(partial, 'wb') as handle:
            handle.write(b'old')
        with open(other, 'wb') as handle:
            handle.write(b'leave')
        segments = partial + '.segs4'
        os.makedirs(segments)
        with open(os.path.join(segments, '000'), 'wb') as handle:
            handle.write(b'old')
        resumes = []

        def stream(url, target, expected=0, resume=0, *args, **kwargs):
            resumes.append(resume)
            with open(target, 'wb') as handle:
                handle.write(bytes(expected))
            return expected

        self.fake_stream = stream
        result, _ = self.run_one(name='movie.mp4', size=10)
        self.assertEqual(result, 'ok')
        self.assertEqual(resumes, [0])
        self.assertFalse(os.path.exists(segments))
        self.assertTrue(os.path.exists(other))

    def test_file_record_keeps_partial_for_resume(self):
        from pikpakget.pipeline import job_key
        folder = os.path.join(self.lib, 'Series')
        os.makedirs(folder)
        final = os.path.join(folder, 'movie.mp4')
        with open(self.partial(), 'wb') as handle:
            handle.write(b'12345')
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'folder': 'Series'}
        self.pipeline.state.file('SHAREFILE1', job_key(job)).update(
            {'state': 'pending', 'local': final, 'home': final})
        resumes = []

        def stream(url, target, expected=0, resume=0, *args, **kwargs):
            resumes.append(resume)
            with open(target, 'ab') as handle:
                handle.write(bytes(expected - resume))
            return expected

        self.fake_stream = stream
        result, _ = self.run_one(name='movie.mp4', size=10)
        self.assertEqual(result, 'ok')
        self.assertEqual(resumes, [5])


class TestTruncationIsVisible(RunLinkHarness):
    """A capped listing must never be able to mark a link complete in silence."""

    def test_a_capped_walk_is_flagged_on_the_link(self):
        def truncated_walked(job):
            return {'title': 'Series', 'token': 'T', 'files': [], 'total': 0,
                    'folders': 0, 'truncated': True}
        self.pipeline.inventory = truncated_walked
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
               'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'Series', 'order': 1}
        job['key'] = job['url']
        self.pipeline.run_link(job)
        self.assertTrue(self.pipeline.state.link(job['key'])['truncated'])


class TestPerRunRetryBudget(unittest.TestCase):
    """A transient failure last week must not condemn a file forever."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = State(os.path.join(self.dir, 'state.json'))

    def test_abandoned_files_get_a_fresh_budget(self):
        self.state.file('A').update({'state': 'failed', 'attempts': 3})
        self.state.file('B').update({'state': 'retry', 'attempts': 2})
        self.state.file('C').update({'state': 'done', 'attempts': 3})
        self.state.file('D').update({'state': 'too_big', 'attempts': 1})
        self.state.link('u')['status'] = 'error'
        self.state.reset_transient_failures()
        self.assertEqual(self.state.file('A')['state'], 'pending')
        self.assertEqual(self.state.file('A')['attempts'], 0)
        self.assertEqual(self.state.file('B')['state'], 'pending')
        self.assertEqual(self.state.file('C')['state'], 'done', 'completed work is untouched')
        self.assertEqual(self.state.file('D')['state'], 'too_big', 'over quota stays skipped')
        self.assertEqual(self.state.link('u')['status'], 'pending')


class TestDotFileNames(unittest.TestCase):
    """A name that is *only* dots is the directory itself; a name with a pair of dots
    inside it is just a filename. The rewrite used to treat both as traversal."""

    def test_dotfiles_keep_their_leading_dot(self):
        self.assertEqual(safe_name('.bashrc'), '.bashrc')
        self.assertEqual(safe_name('.gitignore'), '.gitignore')

    def test_inner_double_dots_are_left_alone(self):
        self.assertEqual(safe_name('movie..2 集.mp4'), 'movie..2 集.mp4')

    def test_a_name_that_is_only_dots_cannot_stand_for_a_directory(self):
        for name in ('.', '..', '  ..  '):
            self.assertNotIn(safe_name(name), ('', '.', '..'))


class TestPipelineStartup(unittest.TestCase):
    """Building the pipeline over a state that already has finished files is the very
    first thing every resumed run does — and it once died on an attribute that was
    initialised after the loop reading it, which no fixture had ever covered."""

    def make_state(self, dirpath, local):
        state_dir = os.path.join(dirpath, '.state')
        os.makedirs(state_dir)
        state = State(os.path.join(state_dir, 'state.json'))
        with open(local, 'wb') as handle:
            handle.write(b'x' * 10)
        state.file('F1', 'https://mypikpak.com/s/EXAMPLEID1').update(
            {'state': 'done', 'local': local, 'size': 10, 'path': 'done.mp4'})
        state.save()
        return state_dir

    def test_a_state_with_finished_files_builds_a_pipeline(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        dirpath = tempfile.mkdtemp()
        library = os.path.join(dirpath, 'lib', 'Series')
        os.makedirs(library)
        local = os.path.join(library, 'done.mp4')
        state_dir = self.make_state(dirpath, local)
        args = argparse.Namespace(state_dir=state_dir, dest=os.path.join(dirpath, 'lib'),
                                  max_files=0, connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=True)
        pipeline = Pipeline(args, Log(quiet=True))
        self.assertIsInstance(pipeline._case_folded, bool)
        # the map holds the *source path inside the share*, which is what a later
        # same-name file is compared against to decide whether to rename
        key = (library, 'done.mp4'.casefold() if pipeline._case_folded else 'done.mp4')
        self.assertEqual(pipeline.used_names[key], 'F1')

    def test_first_download_line_names_selected_account(self):
        from pikpakget.pipeline import Pipeline
        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.state'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0,
                                  dry_run=False, inventory_only=False, limit=0)
        messages = []
        client = type('Client', (), {'space': lambda self: {
            'limit': 6_000_000_000, 'usage': 0, 'in_trash': 0}})()
        pipeline = Pipeline(args, messages.append, client=client,
                            account_id='account-1', account_label='first@example.com')
        self.assertEqual(pipeline.run([]), 0)
        self.assertTrue(messages[0].startswith('账号 first@example.com | 0 个链接 ->'))

    def test_download_start_prompts_for_pack_leftovers(self):
        from pikpakget.pipeline import Pipeline

        class Cloud:
            def __init__(self):
                self.items = [{'id': 'old', 'name': 'old.mp4', 'size': 100}]
                self.deleted = []
                self.listed = []

            def space(self):
                return {'limit': 1000, 'usage': 100 if self.items else 0,
                        'in_trash': 0, 'free': 900 if self.items else 1000}

            def list_folder(self, parent_id):
                self.listed.append(parent_id)
                return list(self.items)

            def cleanup(self, ids):
                self.deleted.extend(ids)
                self.items = []

        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.state'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0,
                                  dry_run=False, inventory_only=False, limit=0)
        cloud = Cloud()
        prompted = []
        pipeline = Pipeline(args, lambda message, level='info': None, client=cloud,
                            workspace_id='pack', account_id='account',
                            confirm_cleanup=lambda items, owned: prompted.append(items) or True)
        self.assertEqual(pipeline.run([]), 0)
        self.assertEqual([item['id'] for item in prompted[0]], ['old'])
        self.assertEqual(cloud.deleted, ['old'])
        # List for confirmation, recheck before deletion, verify after deletion.
        self.assertEqual(cloud.listed, ['pack', 'pack', 'pack'])


class TestStatusWithoutProgress(unittest.TestCase):
    """`--status` on a machine with no records printed a bare table header, which is
    the single most confusing thing an empty report can do."""

    def setUp(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'),
                                  dest=os.path.join(self.dir, 'lib'), max_files=0,
                                  connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=True)
        os.makedirs(args.dest)
        self.pipeline = Pipeline(args, Log(quiet=True))

    def test_nothing_is_said_as_nothing_not_as_an_empty_table(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.pipeline.status()
        text = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertNotIn('folder                    status', text)
        self.assertIn('没有任何进度记录', text)

    def test_a_missing_dest_is_measured_on_its_volume_not_crashed_on(self):
        """`--status` on a machine that never downloaded anything died in statvfs.

        The report is read-only, so it has no business creating `--dest` to answer a
        question about free space."""
        import contextlib
        import io
        import shutil
        shutil.rmtree(self.pipeline.args.dest)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.pipeline.status()
        self.assertEqual(code, 0, 'a missing downloads folder is not an error')
        self.assertIn('本地剩余', buffer.getvalue())
        self.assertFalse(os.path.exists(self.pipeline.args.dest),
                         'measuring the volume must not create the directory')

    def test_status_does_not_contact_the_cloud(self):
        import contextlib
        import io
        self.pipeline.space = lambda: self.fail('status must not query the account')
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(self.pipeline.status(), 0)
        self.assertIn('本地剩余', buffer.getvalue())

    def test_status_uses_last_inventory_totals_and_finds_nested_partial(self):
        import contextlib
        import io
        key = 'https://mypikpak.com/s/EXAMPLEID1111111111'
        self.pipeline.state.link(key).update({
            'order': 1, 'folder': 'Series', 'status': 'active',
            'file_count': 1199, 'total_bytes': 2000})
        from pikpakget.fragments import partial_path
        partial = partial_path(self.pipeline.args.state_dir, self.pipeline.state.file('F1', key))
        os.makedirs(os.path.dirname(partial))
        with open(partial, 'wb') as handle:
            handle.write(b'x' * 20)
        self.pipeline.state.file('F1', key).update({
            'state': 'done', 'local': os.path.join(self.pipeline.args.dest, 'Root', 'Child', 'one.mp4'), 'size': 100})
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.pipeline.status()
        output = buffer.getvalue()
        self.assertIn('1199', output)
        self.assertIn('5.0%', output)
        self.assertIn('下载中: one.mp4.part', output)


class TestLoginNeedsNoArgument(unittest.TestCase):
    """`--login` with no value is the first thing anyone types; argparse answered it
    with an English usage dump, which is not a reply to a question about the account."""

    def fake_login(self, account, password, logger=None):
        LoginCalls.append((account, password))
        return {'id': 'fake-id', 'label': account}

    def setUp(self):
        import unittest.mock
        global LoginCalls
        LoginCalls = []
        import pikpakget.cli as cli
        self.cli = cli
        self.patch = unittest.mock.patch.object(cli.Accounts, 'login', self.fake_login)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.getpass = unittest.mock.patch.object(cli.getpass, 'getpass', lambda prompt: 'pw')
        self.getpass.start()
        self.addCleanup(self.getpass.stop)

    def fake_stdin(self, tty):
        import types
        return types.SimpleNamespace(isatty=lambda: tty, read=lambda: 'pw\n')

    def test_a_tty_gets_asked_for_the_account(self):
        import sys
        import unittest.mock
        with unittest.mock.patch.object(sys, 'stdin', self.fake_stdin(True)), \
                unittest.mock.patch('builtins.input', lambda prompt: 'typed@example.com'):
            self.assertEqual(self.cli.main(['--login', '--dest', tempfile.mkdtemp()]), 0)
        self.assertEqual(LoginCalls, [('typed@example.com', 'pw')])

    def test_a_scripted_call_without_a_terminal_says_so(self):
        import contextlib
        import io
        import sys
        import unittest.mock
        buffer = io.StringIO()
        with unittest.mock.patch.object(sys, 'stdin', self.fake_stdin(False)), \
                contextlib.redirect_stderr(buffer):
            code = self.cli.main(['--login', '--dest', tempfile.mkdtemp()])
        self.assertEqual(code, 2)
        text = buffer.getvalue()
        self.assertIn('需要账号', text)
        self.assertNotIn('usage:', text, 'no argparse dump')

    def test_an_account_on_the_command_line_still_works(self):
        self.assertEqual(self.cli.main(['--login', 'given@example.com',
                                        '--dest', tempfile.mkdtemp()]), 0)
        self.assertEqual(LoginCalls, [('given@example.com', 'pw')])


class TestLogCloses(unittest.TestCase):
    """main() opens the log and now closes it on every path; a library caller keeps
    writing to the one it made, so closing must be safe twice and writing after close
    must not be silent."""

    def test_close_is_idempotent_and_writing_after_it_is_still_printed(self):
        import contextlib
        import io
        from pikpakget.pipeline import Log
        path = os.path.join(tempfile.mkdtemp(), 'sub', 'grab.log')
        log = Log(path)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            log('一条')
        log.close()
        log.close()
        with contextlib.redirect_stdout(buffer):
            log('两条')
        self.assertIn('两条', buffer.getvalue())
        with open(path, encoding='utf-8') as handle:
            self.assertIn('一条', handle.read())

    def test_log_is_private_even_when_it_already_exists(self):
        from pikpakget.pipeline import Log
        path = os.path.join(tempfile.mkdtemp(), 'grab.log')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('old\n')
        os.chmod(path, 0o644)
        log = Log(path)
        log.close()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class TestErrorsAreReadable(unittest.TestCase):
    """`--whoami` without a session was a wall of traceback. A refused command is
    information for the user; only a bug in here is information for me."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_a_missing_session_is_one_line_not_a_traceback(self):
        import contextlib
        import io
        import unittest.mock
        import pikpakget.cli as cli
        buffer = io.StringIO()
        empty_home = os.path.join(self.dir, 'nostate')
        with unittest.mock.patch.dict(os.environ, {'PIKPAKGET_HOME': empty_home}), \
                contextlib.redirect_stderr(buffer):
            code = cli.main(['--whoami', '--dest', self.dir])
        text = buffer.getvalue()
        self.assertEqual(code, 2)
        self.assertNotIn('Traceback', text)
        self.assertEqual(text.count('错误：'), 1, text)
        self.assertIn('先运行 --login', text)

    def test_a_local_failure_does_not_report_an_http_status(self):
        from pikpakget.api import PikPakError
        plain = PikPakError('还没有登录', action='session')
        self.assertNotIn('HTTP', str(plain))
        self.assertIn('action=session', str(plain))
        server = PikPakError('被限流', status=429, code=4003, action='restore')
        self.assertIn('HTTP 429, code=4003, action=restore', str(server))

class TestReservedDirectoryName(unittest.TestCase):
    """A library keeps its journal in `<library>/.pikpakget`, so a share folder or a
    file that arrives named exactly that would be written into the journal."""

    def test_the_journal_directory_name_cannot_arrive_as_a_remote_name(self):
        self.assertEqual(safe_name('.pikpakget'), '_.pikpakget')
        self.assertEqual(safe_name('正常文件夹'), '正常文件夹')


class TestTheThreeAnchors(unittest.TestCase):
    """Where a run looks, and what it may write there.

    The account directory holds credentials; every library owns its own journal."""

    def setUp(self):
        import unittest.mock
        import pikpakget.cli as cli
        self.cli = cli
        self.dir = tempfile.mkdtemp()
        self.fake_home = os.path.join(self.dir, 'home')
        patch = unittest.mock.patch.dict(os.environ, {'PIKPAKGET_HOME': self.fake_home})
        patch.start()
        self.addCleanup(patch.stop)
        self.home = self.cli.account_dir()      # <fake home>/.pikpakget

    def resolve(self, *extra):
        args = self.cli.build_parser().parse_args(list(extra))
        self.cli.resolve_dirs(args)
        return args

    def test_nothing_follows_the_working_directory(self):
        original = os.getcwd()
        elsewhere = tempfile.mkdtemp()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, original)
        args = self.resolve()
        self.assertEqual(args.dest, os.path.expanduser(self.cli.DEFAULT_DEST))
        self.assertFalse(args.dest.startswith(elsewhere))

    def test_the_remembered_library_has_no_shared_journal(self):
        args = self.resolve()
        self.assertIsNone(args.state_dir)
        self.assertEqual(self.cli.series_args(args, 'Series').state_dir,
                         os.path.join(args.dest, 'Series', '.pikpakget'))
        self.assertEqual(args.account_dir, self.home)

    def test_another_library_carries_its_own_journal_but_not_its_login(self):
        volume = os.path.join(self.dir, 'nas', 'PikPak')
        args = self.resolve('--dest', volume)
        self.assertIsNone(args.state_dir)
        self.assertEqual(args.account_dir, self.home,
                         'a second library must not mean a second sign-in')

    def test_config_dest_is_the_default_and_the_command_line_still_wins(self):
        import contextlib
        import io
        volume = os.path.join(self.dir, 'nas', 'PikPak')
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(self.cli.write_config([f'dest={volume}']), 0)
        self.assertEqual(self.resolve().dest, volume)
        self.assertEqual(self.cli.series_args(self.resolve(), 'Series').state_dir,
                         os.path.join(volume, 'Series', '.pikpakget'))
        third = os.path.join(self.dir, 'third')
        self.assertEqual(self.cli.series_args(self.resolve('--dest', third), 'Series').state_dir,
                         os.path.join(third, 'Series', '.pikpakget'))

    def test_only_dest_is_storable(self):
        import contextlib
        import io
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = self.cli.main(['--set-config', 'connections=8'])
        self.assertEqual(code, 2)
        self.assertIn('只记 dest', err.getvalue())

    def test_an_unreadable_config_warns_once_and_falls_back(self):
        import contextlib
        import io
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, 'config.json'), 'w') as handle:
            handle.write('{not json')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            args = self.resolve()
        self.assertEqual(args.dest, os.path.expanduser(self.cli.DEFAULT_DEST))
        self.assertEqual(err.getvalue().count('读不了'), 1, err.getvalue())

class TestPreflightSurvivesItsOwnSubject(unittest.TestCase):
    """The first real invocation of `--doctor` on a fresh machine was `--dest
    /volume1/...` on a box with no such path, and the preflight died in a traceback
    instead of reporting the thing it exists to report."""

    def setUp(self):
        import pikpakget.cli as cli
        self.cli = cli
        self.dir = tempfile.mkdtemp()
        blocker = os.path.join(self.dir, 'afile')
        with open(blocker, 'wb'):
            pass
        self.unusable = os.path.join(blocker, 'sub')       # cannot exist: parent is a file

    def test_doctor_reports_an_unusable_directory_instead_of_crashing(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.cli.main(['--doctor', '--dest', self.unusable])
        self.assertEqual(code, 1)
        text = buffer.getvalue()
        self.assertIn('库目录', text)
        self.assertIn('建不出来', text, 'the preflight names the path it cannot build')

    def test_status_can_report_an_unusable_directory_without_login(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.cli.main(['--status', '--dest', self.unusable])
        self.assertEqual(code, 0)
        self.assertIn('没有任何进度记录', buffer.getvalue())
        self.assertFalse(os.path.exists(self.unusable))

    def test_doctor_creates_a_directory_a_run_would_have_created(self):
        import contextlib
        import io
        from pikpakget.pipeline import Log, Pipeline
        import argparse
        dest = os.path.join(self.dir, 'new', 'library')
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'), dest=dest,
                                  max_files=0, connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=True, doctor=False)
        pipeline = Pipeline(args, Log(quiet=True))
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            pipeline.doctor()
        self.assertTrue(os.path.isdir(dest), buffer.getvalue())
        self.assertIn('已创建', buffer.getvalue())

    def test_run_refuses_an_unbuildable_destination(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state2'),
                                  dest=self.unusable, max_files=0, connections=1, gap=0,
                                  repeat=0, dry_run=False, inventory_only=False, limit=0,
                                  no_delete=True)
        self.assertEqual(Pipeline(args, Log(quiet=True)).run([]), 2)


class TestDoctor(RunLinkHarness):
    """`--doctor` is what a user runs on a machine nobody has tested on, so its own
    verdicts have to be right: an absent curl with --connections 4 is a failure, a
    stranger's cloud copy is only a warning."""

    def setUp(self):
        from unittest.mock import patch
        super().setUp()
        probe = patch('pikpakget.reports._area_access', return_value=('ok', '地区检测通过'))
        probe.start()
        self.addCleanup(probe.stop)

    def stub_client(self, **overrides):
        import types
        from pikpakget import reports
        self.addCleanup(setattr, reports, 'shutil', reports.shutil)
        reports.shutil = self.module.shutil
        session = types.SimpleNamespace(access_token='a' * 40, user_id='USER',
                                        data={'refresh_token': 'r'},
                                        expires_in=lambda: 3600.0)
        client = types.SimpleNamespace(
            session=session, space=lambda: {'limit': 6442450944, 'usage': 0, 'in_trash': 0,
                                            'free': 6442450944},
            offline_task_slots=lambda: {'limit': 3, 'usage': 0},
            list_folder=lambda parent='*': [], log=lambda *a: None)
        for name, value in overrides.items():
            setattr(client, name, value)
        self.pipeline.client = client
        return client

    def run_doctor(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.pipeline.doctor()
        return code, buffer.getvalue()

    def test_a_healthy_machine_passes(self):
        self.stub_client()
        code, output = self.run_doctor()
        self.assertEqual(code, 0, output)
        self.assertNotIn('FAIL', output)

    def test_no_session_is_a_failure_not_a_note(self):
        import types
        self.stub_client()
        self.pipeline.client.session = types.SimpleNamespace(
            access_token=None, user_id=None, data={}, expires_in=lambda: 0,
            path='/tmp/nowhere/session.json')
        code, output = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('--login', output)
        self.assertIn('没有可用会话', output)

    def test_a_missing_curl_blocks_segmentation(self):
        self.stub_client()
        self.module.shutil.which = lambda name: None
        self.pipeline.args.connections = 4
        code, output = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('curl', output)

    def test_proxy_diagnostics_redact_credentials_and_honor_bypass(self):
        from unittest.mock import patch
        self.stub_client()
        with patch('urllib.request.getproxies', return_value={
                'https': 'http://secret:password@127.0.0.1:7890/query?token=private'}), \
                patch('urllib.request.proxy_bypass', side_effect=lambda host: host.startswith('access.')):
            _, output = self.run_doctor()
        self.assertIn('127.0.0.1:7890', output)
        self.assertIn('绕过代理', output)
        for private in ('secret', 'password', 'private'):
            self.assertNotIn(private, output)

    def test_staging_folder_leftovers_are_only_a_warning(self):
        self.stub_client(list_folder=lambda parent='*': (
            [{'kind': 'drive#folder', 'id': 'STAGING', 'name': 'Pack From Shared'}]
            if parent == '*' else
            [{'kind': 'drive#file', 'id': 'OLD_COPY', 'size': '1600000000'}]))
        code, output = self.run_doctor()
        self.assertEqual(code, 0, output)
        self.assertIn('Pack From Shared 内 1 项', output)
        self.assertIn('只有空间不足时才会询问', output)

    def test_a_dead_api_is_a_failure_with_its_reason(self):
        from pikpakget.api import PikPakError
        def refuse():
            raise PikPakError('会话续期被拒', status=401)
        self.stub_client(space=refuse)
        code, output = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('API 走不通', output)


class TestVolumeFolding(unittest.TestCase):
    """macOS's default APFS and most SMB/CIFS mounts (how a NAS share usually
    reaches a desktop) treat `Movie.mp4` and `movie.mp4` as the *same* path, so
    comparing names exactly hands both files one destination and the second
    download silently replaces the first."""

    def setUp(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'), dest=self.dir,
                                  max_files=0, connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=True)
        self.pipeline = Pipeline(args, Log(quiet=True))
        self.dest = os.path.join(self.dir, 'Series')
        os.makedirs(self.dest)

    def paths(self, folded, *names):
        self.pipeline._case_folded = folded
        self.pipeline.used_names = {}
        out = []
        for index, name in enumerate(names):
            node = {'id': f'F{index}', 'name': name, 'size': 10, 'path': name,
                    'hash': None, 'is_folder': False}
            out.append(os.path.basename(self.pipeline.dest_path(node, self.dest)))
        return out

    def test_a_folded_volume_gives_case_variants_distinct_names(self):
        chosen = self.paths(True, 'Movie.mp4', 'movie.mp4', 'MOVIE.MP4')
        self.assertEqual(len({name.casefold() for name in chosen}), 3, chosen)

    def test_a_strict_volume_needs_no_renaming(self):
        self.assertEqual(self.paths(False, 'Movie.mp4', 'movie.mp4'),
                         ['Movie.mp4', 'movie.mp4'])

    def test_the_probe_agrees_with_the_filesystem(self):
        with open(os.path.join(self.dir, 'CaseProbe.tmp'), 'wb'):
            pass
        real = os.path.exists(os.path.join(self.dir, 'caseprobe.tmp'))
        os.remove(os.path.join(self.dir, 'CaseProbe.tmp'))
        self.pipeline._case_folded = None
        self.assertEqual(self.pipeline.case_insensitive(), real)

    def test_the_probe_cleans_up_after_itself(self):
        self.pipeline.case_insensitive()
        self.assertFalse([name for name in os.listdir(self.dir) if 'case-probe' in name])


class TestShareTruncationFlag(unittest.TestCase):
    def test_inventory_exits_nonzero_when_share_is_prohibited(self):
        from pikpakget.api import PikPakError
        from pikpakget.pipeline import Log, Pipeline
        directory = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=directory, max_files=0,
                                  inventory_out=os.path.join(directory, 'inventory.csv'))
        pipeline = Pipeline(args, Log(quiet=True))
        pipeline.inventory = lambda job: (_ for _ in ()).throw(
            PikPakError('分享不可用（PROHIBITED）：current region'))
        job = {'share_id': 'EXAMPLEID1234567890ab', 'folder': 'Series'}
        self.assertEqual(pipeline.report([job]), 1)
        with open(args.inventory_out, encoding='utf-8-sig') as handle:
            self.assertIn('PROHIBITED', handle.read())

    def test_prohibited_share_is_an_error_not_an_empty_success(self):
        from pikpakget.api import Client, PikPakError
        client = Client.__new__(Client)
        client.share_info = lambda share_id, pass_code='': {
            'share_status': 'PROHIBITED',
            'share_status_text': 'Sorry, sharing is not available in the current region',
            'file_num': 0, 'files': []}
        client.share_children = lambda *args: self.fail('prohibited share must not be listed')
        with self.assertRaisesRegex(PikPakError, 'PROHIBITED.*current region'):
            client.walk_share('S')

    def test_region_rejection_on_later_page_cannot_finish_listing(self):
        from pikpakget.api import Client, PikPakError
        from unittest.mock import Mock
        client = Client(session_path=None)
        client.call = Mock(side_effect=[
            {'share_status': 'OK', 'files': [{'id': 'a'}], 'next_page_token': 'page2'},
            {'share_status': 'PROHIBITED', 'share_status_text': 'Share Unavailable in Your Region',
             'files': []}])
        with self.assertRaisesRegex(PikPakError, 'PROHIBITED.*--doctor') as raised:
            list(client.share_children('share', '', 'folder'))
        self.assertFalse(raised.exception.transient)

    def test_empty_root_is_not_marked_complete(self):
        from pikpakget.api import Client, PikPakError
        client = Client.__new__(Client)
        client.share_info = lambda share_id, pass_code='': {
            'pass_code_token': 'T', 'title': 'share', 'file_num': 12}
        client.share_children = lambda share_id, token, parent_id: iter(())
        with self.assertRaisesRegex(PikPakError, '空清单'):
            client.walk_share('S')

    def test_walk_reports_truncation_instead_of_losing_files_quietly(self):
        import pikpakget.api as api
        client = api.Client.__new__(api.Client)      # no session: only walk logic here
        pages = {
            '': [{'id': 'F1', 'name': 'a', 'kind': 'drive#file', 'size': '1'},
                  {'id': 'D1', 'name': 'dir', 'kind': 'drive#folder'}],
            'D1': [{'id': 'F2', 'name': 'b', 'kind': 'drive#file', 'size': '2'}],
        }
        client.share_info = lambda share_id, pass_code='': {
            'pass_code_token': 'T', 'title': 'x', 'file_num': 2,
            'files': pages['']}
        client.share_children = lambda share_id, token, parent_id: pages.get(parent_id, [])
        whole = client.walk_share('S')
        self.assertFalse(whole['truncated'])
        self.assertEqual(len(whole['nodes']), 3)
        self.assertEqual(whole['nodes'][-1]['parent_id'], 'D1')
        capped = client.walk_share('S', max_nodes=2)
        self.assertTrue(capped['truncated'], 'a capped walk must say so')

    def test_walk_paginates_share_root(self):
        import pikpakget.api as api
        client = api.Client.__new__(api.Client)
        client.share_info = lambda share_id, pass_code='': {
            'pass_code_token': 'T', 'title': 'x', 'file_num': 3,
            'files': [{'id': 'F1'}], 'next_page_token': 'second'}
        requests = []

        def call(method, path, *, params):
            requests.append(dict(params))
            if params.get('page_token'):
                return {'files': [{'id': 'F3', 'name': 'c', 'kind': 'drive#file',
                                   'size': '3'}], 'next_page_token': ''}
            return {'files': [{'id': 'F1', 'name': 'a', 'kind': 'drive#file',
                               'size': '1'},
                              {'id': 'F2', 'name': 'b', 'kind': 'drive#file',
                               'size': '2'}], 'next_page_token': 'second'}

        client.call = call
        result = client.walk_share('S')
        self.assertEqual([node['id'] for node in result['nodes']], ['F1', 'F2', 'F3'])
        self.assertFalse(result['truncated'])
        self.assertEqual(requests[1]['page_token'], 'second')
        self.assertTrue(all('parent_id' not in request for request in requests))


class TestRestorePlacement(unittest.TestCase):
    def test_copy_in_pack_from_shared_is_tracked_by_new_id(self):
        from pikpakget.pipeline import Log, Pipeline

        class Cloud:
            def __init__(self):
                self.folders = {
                    '*': [{'id': 'pack', 'name': 'Pack From Shared', 'kind': 'drive#folder'}],
                    'pack': [{'id': 'old', 'name': 'movie.mp4', 'size': '100',
                              'hash': 'ABCD', 'kind': 'drive#file'}]}

            def list_folder(self, parent_id):
                return list(self.folders[parent_id])

            def restore(self, share_id, token, ids, parent_id):
                self.folders['pack'].append({'id': 'new', 'name': 'movie(1).mp4',
                                             'size': '100', 'hash': 'ABCD',
                                             'kind': 'drive#file'})
                return {'restore_status': 'RESTORE_START'}

        cloud = Cloud()
        args = argparse.Namespace(state_dir=tempfile.mkdtemp(), max_files=0)
        pipeline = Pipeline(args, Log(quiet=True), client=cloud,
                            workspace_id='pack', account_id='account')
        node = {'id': 'source', 'name': 'movie.mp4', 'size': 100, 'hash': 'ABCD'}
        record = pipeline.state.file('source', 'share\tfolder')
        self.assertEqual(pipeline.restore_one({'share_id': 'share'}, node, record, 'token'), 'new')
        self.assertEqual([item['id'] for item in cloud.folders['pack']], ['old', 'new'])
        self.assertEqual(record['restored_id'], 'new')

    def test_empty_restore_folder_cannot_reclaim_space(self):
        from pikpakget.pipeline import Log, Pipeline

        class Cloud:
            def list_folder(self, parent_id):
                self.parent_id = parent_id
                return []

            def cleanup(self, ids):
                raise AssertionError('empty folder must not trigger deletion')

        cloud = Cloud()
        args = argparse.Namespace(state_dir=tempfile.mkdtemp(), max_files=0)
        pipeline = Pipeline(args, Log(quiet=True), client=cloud,
                            workspace_id='pack', account_id='account')
        self.assertFalse(pipeline.reclaim_workspace(100))
        self.assertEqual(cloud.parent_id, 'pack')

    def test_reclaim_requires_confirmation_and_deletes_only_pack_children(self):
        from pikpakget.pipeline import Log, Pipeline

        class Cloud:
            def __init__(self):
                self.items = [{'id': 'old', 'name': 'old.mp4', 'size': 100}]
                self.deleted = []

            def list_folder(self, parent_id):
                if parent_id != 'pack':
                    raise AssertionError('must never inspect another folder')
                return list(self.items)

            def cleanup(self, ids):
                self.deleted.extend(ids)
                self.items = []

        cloud = Cloud()
        args = argparse.Namespace(state_dir=tempfile.mkdtemp(), max_files=0)
        decisions = []
        pipeline = Pipeline(args, Log(quiet=True), client=cloud,
                            workspace_id='pack', account_id='account',
                            confirm_cleanup=lambda items, owned: decisions.append(items) or False)
        self.assertFalse(pipeline.reclaim_workspace(100))
        self.assertEqual(cloud.deleted, [])
        pipeline.confirm_cleanup = lambda items, owned: True
        pipeline.space = lambda: {'usage': 100, 'free': 1000}
        pipeline.wait_space_freed = lambda size, before: None
        self.assertTrue(pipeline.reclaim_workspace(100))
        self.assertEqual(cloud.deleted, ['old'])

    def test_yes_deletes_all_pack_leftovers_without_prompting(self):
        from pikpakget.pipeline import Log, Pipeline

        class Cloud:
            def __init__(self):
                self.items = [{'id': 'mine', 'name': 'mine.mp4', 'size': 100},
                              {'id': 'unknown', 'name': 'unknown.mp4', 'size': 50}]
                self.deleted = []

            def list_folder(self, parent_id):
                if parent_id != 'pack':
                    raise AssertionError('cleanup must only inspect Pack From Shared')
                return list(self.items)

            def cleanup(self, ids):
                self.deleted.extend(ids)
                self.items = [item for item in self.items if item['id'] not in ids]

        cloud = Cloud()
        args = argparse.Namespace(state_dir=tempfile.mkdtemp(), max_files=0, yes=True)
        pipeline = Pipeline(args, Log(quiet=True), client=cloud,
                            workspace_id='pack', account_id='account',
                            confirm_cleanup=lambda *a: self.fail('-y must not prompt'))
        record = pipeline.state.file('src', 'link')
        record.update({'restored_id': 'mine', 'account_id': 'account'})
        pipeline.space = lambda: {'usage': 150, 'free': 1000}
        pipeline.wait_space_freed = lambda size, before: None
        self.assertTrue(pipeline.reclaim_workspace(100))
        self.assertEqual(cloud.deleted, ['mine', 'unknown'])
        self.assertEqual(cloud.items, [])
        self.assertIsNone(record['restored_id'])

    def test_yes_cleans_unknown_items_even_without_progress_records(self):
        from pikpakget.pipeline import Log, Pipeline

        class Cloud:
            def __init__(self):
                self.items = [{'id': 'unknown', 'name': 'unknown.mp4', 'size': 50}]

            def list_folder(self, parent_id):
                return list(self.items)

            def cleanup(self, ids):
                self.items = [item for item in self.items if item['id'] not in ids]

        args = argparse.Namespace(state_dir=tempfile.mkdtemp(), max_files=0, yes=True)
        pipeline = Pipeline(args, Log(quiet=True), client=Cloud(),
                            workspace_id='pack', account_id='account')
        pipeline.space = lambda: {'usage': 50, 'free': 1000}
        pipeline.wait_space_freed = lambda *args: None
        self.assertTrue(pipeline.reclaim_workspace(100))
        self.assertEqual(pipeline.client.items, [])


class TestLinkIdentity(unittest.TestCase):
    """A link is identified by URL within a series, and leftovers from earlier lists
    must not make a clean run look unfinished."""

    def write(self, text):
        handle = tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8')
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_same_share_into_two_folders_yields_two_jobs(self):
        url = 'https://mypikpak.com/s/EXAMPLEID1111111111'
        jobs, problems = read_links(self.write(f'{url}\tSeriesA\n{url}\tSeriesB\n'))
        self.assertEqual(problems, [])
        self.assertEqual([job['folder'] for job in jobs], ['SeriesA', 'SeriesB'])
        self.assertEqual(jobs[0]['key'], url)
        self.assertEqual(jobs[1]['key'], url)


    def test_a_stale_link_from_an_earlier_list_does_not_extend_the_run(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.state'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=True)
        pipeline = Pipeline(args, Log(quiet=True))
        pipeline.space = lambda: {'limit': 6_000_000_000, 'usage': 0, 'in_trash': 0,
                                  'free': 6_000_000_000}
        pipeline.state.link('https://mypikpak.com/s/DROPPEDID1111111\tOldList')['status'] = 'error'
        passes = []

        def finish(job):
            passes.append(job['key'])
            pipeline.state.link(job['key'])['status'] = 'done'
            return 'ok'
        pipeline.run_link = finish
        jobs = [{'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
                 'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'Series', 'order': 1}]
        jobs[0]['key'] = jobs[0]['url']
        self.assertEqual(pipeline.run(jobs), 0)
        self.assertEqual(passes, [jobs[0]['key']],
                         'one pass is enough when this run finished its own list')


class TestSameShareTwoDownloads(RunLinkHarness):
    def test_the_same_share_file_is_downloaded_into_both_folders(self):
        self.module.download_stream = self.fake_stream
        node = {'id': 'SHAREFILE1', 'name': 'a.mp4', 'size': 100,
                'path': 'a.mp4', 'hash': None, 'is_folder': False}
        self.pipeline.inventory = lambda job: {
            'title': 'Series', 'token': 'TOKEN', 'files': [node],
            'total': 100, 'folders': 0, 'truncated': False}
        url = 'https://mypikpak.com/s/EXAMPLEID1111111111'
        states = []
        for folder in ('SeriesA', 'SeriesB'):
            self.pipeline.state = State(os.path.join(self.lib, folder, '.pikpakget', 'state.json'),
                                        root=os.path.join(self.lib, folder))
            job = {'url': url, 'share_id': 'EXAMPLEID1111111111',
                   'pass_code': '', 'folder': folder, 'order': 1}
            self.assertEqual(self.pipeline.run_link(job), 'ok')
            self.assertTrue(os.path.isfile(os.path.join(self.lib, folder, 'a.mp4')))
            states.append(self.pipeline.state)
        self.assertEqual(len(self.downloads), 2)
        for state in states:
            self.assertEqual(len(state.data['files']), 1)
            record = next(iter(state.data['files'].values()))
            self.assertEqual(record['link_key'], url)
            self.assertNotIn('url', record)


class TestShareLocalHierarchy(RunLinkHarness):
    def selectable_share(self, pattern):
        from pikpakget.cli import build_parser
        self.pipeline.file_pattern = build_parser().parse_args(['--file', pattern]).file_pattern
        nodes = [self.folder('A', 'D1'), self.folder('B', 'D2'),
                 self.folder('子', 'D3', 'D1', 'A/子'),
                 self.file('189.mp4', 'F1', 'D1', 'A/189.mp4'),
                 self.file('189.mp4', 'F2', 'D2', 'B/189.mp4'),
                 self.file('189.mp4', 'F3', 'D3', 'A/子/189.mp4'),
                 self.file('189[1].mp4', 'F4'), self.file('189.txt', 'F5')]
        self.pipeline.client.walk_share = lambda *a, **kw: {
            'nodes': nodes, 'pass_code_token': 'TOKEN', 'truncated': False}
        self.module.download_stream = self.fake_stream

    def test_selected_oversize_file_fails_even_if_other_matches_succeed(self):
        self.selectable_share('189*')
        job = self.job()
        self.pipeline.client.walk_share('S', '')['nodes'][-1]['size'] = 8 << 30
        self.pipeline.args.repeat = 1
        self.assertEqual(self.pipeline.run([job]), 1)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(self.pipeline.state.file('F5')['state'], 'too_big')
        self.assertEqual(self.pipeline.state.link(job['url'])['status'], 'incomplete')
        self.pipeline.file_pattern = '189.txt'
        self.assertEqual(self.pipeline.run([job]), 1)
        self.assertEqual(len(self.downloads), 1)
        self.pipeline.file_pattern = None
        self.assertEqual(self.pipeline.run([job]), 0)

    def test_file_selection_rejects_truncated_and_ambiguous_results(self):
        self.selectable_share('189*')
        report = self.pipeline.client.walk_share('S', '')
        self.pipeline.client.walk_share = lambda *a, **kw: report
        report['truncated'] = True
        with self.assertRaisesRegex(self.module.PikPakError, '截断'):
            self.pipeline.inventory(self.job())
        report['truncated'] = False
        report['nodes'].append(self.file('189.txt', 'duplicate'))
        with self.assertRaisesRegex(self.module.PikPakError, '重复'):
            self.pipeline.inventory(self.job())

    def test_selected_partial_requires_matching_hash_across_accounts(self):
        digest = fold(bytes(10), 1 << 20)
        self.pipeline.client.prepare_workspace = lambda: 'pack'
        self.pipeline.client.list_folder = lambda folder: []
        for old_hash, new_hash, expected_offset in (
                (digest, digest, 4), ('different', digest, 0),
                (None, digest, 0), (digest, None, 0)):
            with self.subTest(old=old_hash, new=new_hash):
                self.selectable_share('A/189.mp4')
                job = self.job()
                job['folder'] = f'Series{len(self.downloads)}'
                job['url'] += '/' + job['folder']
                nodes = self.pipeline.client.walk_share('S', '')['nodes']
                next(node for node in nodes if node['id'] == 'F1')['hash'] = new_hash
                self.pipeline.account_id = 'second'
                parent = os.path.join(self.lib, job['folder'], 'A')
                os.makedirs(parent)
                path = os.path.join(parent, '189.mp4')
                with open(self.partial('F1', job['url']), 'wb') as handle:
                    handle.write(bytes(4))
                self.pipeline.state.file('F1', job['url']).update(
                    local=path, home=path, source_hash=old_hash, account_id='first', state='retry')
                offsets = []

                def stream(url, target, expected, resume, **kwargs):
                    offsets.append(resume)
                    return self.fake_stream(url, target, expected, resume)

                self.module.download_stream = stream
                self.assertEqual(self.pipeline.run([job]), 0)
                self.assertEqual(offsets, [expected_offset])

    def test_file_exact_then_full_share_reuses_finished_file(self):
        self.selectable_share('A/子/189.mp4')
        job = self.job()
        self.assertEqual(self.pipeline.run([job]), 0)
        self.assertEqual(len(self.downloads), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.lib, 'Series', 'A', '子', '189.mp4')))
        self.assertFalse(os.path.exists(os.path.join(self.lib, 'Series', 'B')))
        self.assertEqual(self.pipeline.state.link(job['url'])['pending_files'], 4)
        self.pipeline.file_pattern = None
        self.assertEqual(self.pipeline.run([job]), 0)
        self.assertEqual(len(self.downloads), 5)

    def test_file_wildcards_match_only_one_level_and_preserve_brackets(self):
        self.selectable_share('?/189*')
        self.assertEqual(self.pipeline.run([self.job()]), 0)
        self.assertEqual(len(self.downloads), 2)
        self.assertFalse(os.path.exists(os.path.join(self.lib, 'Series', 'A', '子')))
        self.pipeline.file_pattern = '189[1].mp4'
        self.assertEqual(self.pipeline.inventory(self.job())['files'][0]['id'], 'F4')

    def test_file_preview_lists_matches_after_extension_filter(self):
        self.selectable_share('189*')
        self.pipeline.skip_ext = {'txt'}
        self.pipeline.args.dry_run = True
        messages = []
        self.pipeline.log = messages.append
        self.assertEqual(self.pipeline.run([self.job()]), 0)
        self.assertIn('189[1].mp4', ' '.join(messages))
        self.assertNotIn('189.txt', ' '.join(messages))
        self.assertFalse(self.downloads)

    def test_file_miss_never_prepares_or_cleans_workspace(self):
        self.selectable_share('a/189.mp4')
        self.pipeline.account_id = 'test'
        self.pipeline.client.prepare_workspace = lambda: self.fail('unexpected workspace setup')
        self.assertEqual(self.pipeline.run([self.job()]), 1)
        self.assertFalse(self.downloads)

    def job(self):
        return {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
                'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
                'folder': 'Series', 'order': 1}

    def file(self, name, file_id, parent_id='', path=None):
        return {'id': file_id, 'name': name, 'path': path or name,
                'parent_id': parent_id, 'size': 10, 'hash': None, 'is_folder': False}

    def folder(self, name, folder_id, parent_id='', path=None):
        return {'id': folder_id, 'name': name, 'path': path or name,
                'parent_id': parent_id, 'is_folder': True}

    def inventory_with(self, files, folders, title='Share title'):
        self.pipeline.inventory = lambda job: {
            'title': title, 'token': 'TOKEN', 'files': files,
            'folder_nodes': folders, 'total': sum(item['size'] for item in files),
            'folders': len(folders), 'truncated': False}
        self.module.download_stream = self.fake_stream

    def test_single_file_lands_directly_in_series(self):
        self.inventory_with([self.file('one.mp4', 'F1')], [], title='one.mp4')
        self.assertEqual(self.pipeline.run_link(self.job()), 'ok')
        self.assertTrue(os.path.isfile(os.path.join(self.lib, 'Series', 'one.mp4')))

    def test_root_folder_nested_file_and_empty_folder_keep_the_tree(self):
        folders = [self.folder('象人工作室', 'D1'),
                   self.folder('未编号', 'D2', 'D1', '象人工作室/未编号'),
                   self.folder('空目录', 'D3', 'D1', '象人工作室/空目录')]
        files = [self.file('root.mp4', 'F1', 'D1', '象人工作室/root.mp4'),
                 self.file('nested.mp4', 'F2', 'D2', '象人工作室/未编号/nested.mp4')]
        self.inventory_with(files, folders, title='象人工作室')
        self.assertEqual(self.pipeline.run_link(self.job()), 'ok')
        base = os.path.join(self.lib, 'Series', '象人工作室')
        self.assertTrue(os.path.isfile(os.path.join(base, 'root.mp4')))
        self.assertTrue(os.path.isfile(os.path.join(base, '未编号', 'nested.mp4')))
        self.assertTrue(os.path.isdir(os.path.join(base, '空目录')))

    def test_multiple_selected_files_do_not_get_a_title_folder(self):
        self.inventory_with([self.file('one.mp4', 'F1'), self.file('two.mp4', 'F2')], [],
                            title='one.mp4')
        self.assertEqual(self.pipeline.run_link(self.job()), 'ok')
        self.assertTrue(os.path.isfile(os.path.join(self.lib, 'Series', 'one.mp4')))
        self.assertTrue(os.path.isfile(os.path.join(self.lib, 'Series', 'two.mp4')))
        self.assertFalse(os.path.isdir(os.path.join(self.lib, 'Series', 'one.mp4')))

    def test_root_file_and_root_folder_keep_their_separate_positions(self):
        folders = [self.folder('Selected folder', 'D1')]
        files = [self.file('beside.mp4', 'F1'),
                 self.file('inside.mp4', 'F2', 'D1', 'Selected folder/inside.mp4')]
        self.inventory_with(files, folders, title='beside.mp4')
        self.assertEqual(self.pipeline.run_link(self.job()), 'ok')
        base = os.path.join(self.lib, 'Series')
        self.assertTrue(os.path.isfile(os.path.join(base, 'beside.mp4')))
        self.assertTrue(os.path.isfile(os.path.join(base, 'Selected folder', 'inside.mp4')))
        self.assertFalse(os.path.exists(os.path.join(base, 'Selected folder', 'beside.mp4')))

    def test_previous_flat_file_is_left_untouched(self):
        from pikpakget.pipeline import job_key
        job = self.job()
        old = os.path.join(self.lib, 'Series', 'done.mp4')
        os.makedirs(os.path.dirname(old))
        with open(old, 'wb') as handle:
            handle.write(b'x' * 10)
        record = self.pipeline.state.file('F1', job_key(job))
        record.update({'state': 'done', 'local': old, 'size': 10})
        folders = [self.folder('象人工作室', 'D1')]
        self.inventory_with([self.file('done.mp4', 'F1', 'D1', '象人工作室/done.mp4')], folders)
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        target = os.path.join(self.lib, 'Series', '象人工作室', 'done.mp4')
        self.assertEqual(record['local'], target)
        self.assertTrue(os.path.isfile(target))
        self.assertTrue(os.path.isfile(old))
        self.assertEqual(len(self.downloads), 1)

    def test_previous_flat_quarantine_is_left_untouched(self):
        from pikpakget.pipeline import job_key
        job = self.job()
        old = os.path.join(self.lib, 'Series', 'bad.mp4.unverified')
        os.makedirs(os.path.dirname(old))
        with open(old, 'wb') as handle:
            handle.write(b'x' * 10)
        record = self.pipeline.state.file('F1', job_key(job))
        record.update({'state': 'unverified', 'local': old,
                       'home': old.removesuffix('.unverified'),
                       'quarantined': old, 'size': 10})
        folders = [self.folder('象人工作室', 'D1')]
        self.inventory_with([self.file('bad.mp4', 'F1', 'D1', '象人工作室/bad.mp4')], folders)
        self.assertEqual(self.pipeline.run_link(job), 'ok')
        self.assertTrue(os.path.isfile(old))
        self.assertTrue(os.path.isfile(os.path.join(self.lib, 'Series',
                                                  '象人工作室', 'bad.mp4')))

    def test_existing_symlink_cannot_redirect_share_folder_outside_library(self):
        from pikpakget.api import PikPakError
        outside = tempfile.mkdtemp()
        os.symlink(outside, os.path.join(self.lib, 'Series'))
        with self.assertRaises(PikPakError):
            self.pipeline.ensure_local_dir(os.path.join(self.lib, 'Series', 'share'))


class TestStopBetweenFiles(RunLinkHarness):
    def setUp(self):
        super().setUp()
        self.halt = False
        self.pipeline.stop = lambda: self.halt

    def test_gap_wait_observes_interrupt_within_one_short_sleep(self):
        original = self.module.time.sleep
        def interrupt(seconds):
            self.assertLessEqual(seconds, 0.2)
            self.halt = True
        self.addCleanup(setattr, self.module.time, 'sleep', original)
        self.module.time.sleep = interrupt
        self.assertTrue(self.pipeline.wait_gap(20))

    def test_interrupt_during_gap_does_not_start_next_file(self):
        self.module.download_stream = self.fake_stream
        self.pipeline.args.gap = 20
        nodes = [{'id': f'F{index}', 'name': f'{index}.mp4', 'path': f'{index}.mp4',
                  'size': 10, 'hash': None, 'is_folder': False}
                 for index in (1, 2)]
        self.pipeline.inventory = lambda job: {
            'title': 'Series', 'token': 'TOKEN', 'files': nodes,
            'total': 20, 'folders': 0, 'truncated': False}
        self.pipeline.wait_gap = lambda seconds: setattr(self, 'halt', True) or True
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
               'folder': 'Series', 'order': 1}
        self.assertEqual(self.pipeline.run_link(job), 'stopped')
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(os.path.exists(self.partial('F2', job['url'])))

    def test_interrupt_during_transfer_keeps_cloud_copy_for_resume(self):
        from pikpakget.api import PikPakError
        self.pipeline.inventory = lambda job: {
            'title': 'Series', 'token': 'TOKEN',
            'files': [{'id': 'F1', 'name': 'one.mp4', 'path': 'one.mp4',
                       'size': 10, 'hash': None, 'is_folder': False}],
            'total': 10, 'folders': 0, 'truncated': False}
        def restore(job, node, record, token):
            record['restored_id'] = 'CLOUD'
            return 'CLOUD'
        def interrupt(*args):
            self.halt = True
            raise PikPakError('已中断（.part 已保留）')
        self.pipeline.reuse_or_restore = restore
        self.pipeline.fetch_to = interrupt
        cleaned = []
        self.pipeline.forget = lambda ids, size=0: cleaned.extend(ids)
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
               'folder': 'Series', 'order': 1}
        self.assertEqual(self.pipeline.run_link(job), 'stopped')
        record = self.pipeline.state.file('F1')
        self.assertEqual(record['restored_id'], 'CLOUD')
        self.assertEqual(record['state'], 'retry')
        self.assertEqual(cleaned, [])

    def test_run_does_not_query_cloud_again_after_interrupt(self):
        first_space = self.pipeline.space
        calls = []
        def space():
            calls.append(1)
            if len(calls) > 1:
                self.fail('interrupt must skip the end-of-round cloud query')
            return first_space()
        def stopped(job):
            self.halt = True
            return 'stopped'
        self.pipeline.space = space
        self.pipeline.run_link = stopped
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '',
               'folder': 'Series', 'order': 1}
        self.assertEqual(self.pipeline.run([job]), 1)
        self.assertEqual(len(calls), 1)

    def test_cleanup_after_interrupt_skips_quota_polling(self):
        from pikpakget.pipeline import Pipeline
        self.halt = True
        self.pipeline.args.no_delete = False
        self.pipeline.created.add('CLOUD')
        self.pipeline.workspace_id = 'pack'
        self.pipeline.client.file = lambda fid: {'parent_id': 'pack', 'kind': 'drive#file'}
        cleaned = []
        self.pipeline.client.cleanup = lambda ids: cleaned.extend(ids)
        self.pipeline.space = lambda: self.fail('stop must skip quota read')
        self.pipeline.wait_space_freed = lambda *args: self.fail('stop must skip quota wait')
        Pipeline.forget(self.pipeline, ['CLOUD'], 10)
        self.assertEqual(cleaned, ['CLOUD'])


class TestDryRunIsReadOnly(unittest.TestCase):
    def test_dry_run_does_not_create_a_library_journal_or_clean_cloud(self):
        from pikpakget.pipeline import Log, Pipeline
        root = tempfile.mkdtemp()
        dest = os.path.join(root, 'missing-library')
        args = argparse.Namespace(state_dir=os.path.join(dest, '.pikpakget'),
                                  dest=dest, max_files=0, connections=1, gap=0,
                                  repeat=0, dry_run=True, inventory_only=False,
                                  limit=0)
        pipeline = Pipeline(args, Log(quiet=True))
        pipeline.inventory = lambda job: {'files': [], 'total': 0}
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111',
               'share_id': 'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'S'}
        self.assertEqual(pipeline.run([job]), 0)
        self.assertFalse(os.path.exists(dest))


class TestFailureClassification(unittest.TestCase):
    """Three failures that look alike must not get one answer: a rate limit wants an
    hour, an expired session wants --login, a signed link that 404s wants neither."""

    def setUp(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.state'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0)
        self.pipeline = Pipeline(args, Log(quiet=True))

    def error(self, message, status=None, throttled=False):
        from pikpakget.api import PikPakError
        return PikPakError(message, status=status, throttled=throttled)

    def test_an_expired_signed_link_is_not_a_rate_limit(self):
        for _ in range(3):
            stopped = self.pipeline.note_throttle(self.error('下载被拒: HTTP 404', status=404))
            self.assertFalse(stopped, 'a 404 CDN link is not the CDN saying slow down')

    def test_a_refused_session_asks_to_relogin_not_to_wait(self):
        import contextlib
        import io
        buffer = io.StringIO()
        # the server said no to refreshing *this* session; a bare 403 on one link
        # does not, see TestSessionVersusOneBadLink
        self.pipeline.client.session_dead = True
        with contextlib.redirect_stdout(buffer):
            stopped = self.pipeline.note_throttle(self.error('会话续期失败: 403', status=403))
        self.assertTrue(stopped)
        self.assertIn('--login', buffer.getvalue())
        self.assertNotIn('1 小时', buffer.getvalue())

    def test_three_rate_limits_stop_the_run(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            results = [self.pipeline.note_throttle(self.error('限流', status=429))
                       for _ in range(3)]
        self.assertEqual(results[:2], [False, False])
        self.assertTrue(results[2])
        self.assertIn('风控', buffer.getvalue())

    def test_a_success_resets_the_consecutive_counter(self):
        self.pipeline.note_throttle(self.error('限流', status=503))
        self.pipeline.note_throttle(self.error('限流', status=503))
        self.pipeline.throttle_hits = 0                    # what a completed file does
        self.assertFalse(self.pipeline.note_throttle(self.error('限流', status=503)))
        self.assertEqual(self.pipeline.throttle_hits, 1)

    def test_a_refused_segment_lanes_down_without_stopping_the_run(self):
        from pikpakget.stream import SegmentRefused
        self.assertFalse(self.pipeline.note_throttle(SegmentRefused('分段被拒', status=403)))


class TestSingleStreamInterrupt(unittest.TestCase):
    """README recommends one connection, and refusals/starvation fall back to it, so
    the single stream has to answer to Ctrl-C like the segmented path does."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.src = os.path.join(self.dir, 'source.bin')
        with open(self.src, 'wb') as handle:
            handle.truncate(3 << 20)
        self.target = os.path.join(self.dir, 'out.part')

    def test_a_requested_stop_keeps_the_partial_file(self):
        from pikpakget.api import PikPakError
        from pikpakget.stream import download_stream
        with self.assertRaises(PikPakError) as caught:
            download_stream('file://' + self.src, self.target, 3 << 20, stop=lambda: True)
        self.assertIn('已中断', str(caught.exception))
        # an interrupted .part is a resume point, not garbage: a later call has to be
        # able to finish the file from wherever it stopped
        self.assertLessEqual(os.path.getsize(self.target) if os.path.exists(self.target) else 0,
                             3 << 20)
        from pikpakget.stream import download_stream
        self.assertEqual(download_stream('file://' + self.src, self.target, 3 << 20,
                                        resume_from=os.path.getsize(self.target)
                                        if os.path.exists(self.target) else 0), 3 << 20)

    def test_it_finishes_when_nobody_stops_it(self):
        from pikpakget.stream import download_stream
        self.assertEqual(download_stream('file://' + self.src, self.target, 3 << 20), 3 << 20)
        self.assertEqual(os.path.getsize(self.target), 3 << 20)


class TestMovedDownloadsDoNotBreakTheRun(RunLinkHarness):
    def test_a_moved_finished_file_is_redownloaded_instead_of_crashing(self):
        gone = os.path.join(self.lib, 'Series', 'a.mp4')
        record = self.pipeline.state.file('SHAREFILE1',
            'https://mypikpak.com/s/EXAMPLEID1111111111')
        record.update({'state': 'downloaded', 'local': gone, 'size': 100})
        outcome, node = self.run_one()                      # before the fix: FileNotFoundError
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(self.downloads[0][1], 100)
        self.assertEqual(self.pipeline.state.file('SHAREFILE1')['state'], 'done')
        self.assertEqual(os.path.getsize(gone), 100)

    def test_a_still_present_complete_file_is_skipped(self):
        keep = os.path.join(self.lib, 'Series', 'a.mp4')
        os.makedirs(os.path.dirname(keep))
        with open(keep, 'wb') as handle:
            handle.truncate(100)
        self.pipeline.state.file('SHAREFILE1',
            'https://mypikpak.com/s/EXAMPLEID1111111111').update(
            {'state': 'done', 'local': keep, 'size': 100,
             'link_key': 'https://mypikpak.com/s/EXAMPLEID1111111111'})
        outcome, node = self.run_one()
        self.assertEqual(self.downloads, [])            # complete file, no re-download
        self.assertEqual(outcome, 'ok')                 # nothing pending for this link


class TestForeignFileIsNeverDeleted(unittest.TestCase):
    """A share reusing a filename the user already has is not a licence to delete
    the user's copy. This was data loss with a single warn line in the log."""

    def setUp(self):
        import argparse
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        self.lib = os.path.join(self.dir, 'lib', 'Series')
        os.makedirs(self.lib)
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'), dest=self.lib,
                                  max_files=0, connections=1, gap=0, repeat=0)
        self.pipeline = Pipeline(args, Log(quiet=True))
        import pikpakget.pipeline as pipeline
        self.addCleanup(setattr, pipeline, 'download_stream', pipeline.download_stream)
        self.pipeline.client.download_url = lambda fid: ('http://host/url', {})

        def fake_stream(url, target, expected=0, resume=0, *rest, **kwargs):
            with open(target, 'wb') as handle:
                handle.truncate(expected)
            return expected
        pipeline.download_stream = fake_stream
        self.pipeline.client.file = lambda fid: {'phase': 'PHASE_TYPE_COMPLETE', 'size': 10}

    def grab(self, name='movie.mp4', size=10):
        node = {'name': name, 'size': size, 'path': name, 'local': None}
        return self.pipeline.fetch_to('FID', node, self.lib)

    def write_existing(self, name, content):
        path = os.path.join(self.lib, name)
        with open(path, 'wb') as handle:
            handle.write(content)
        return path

    def test_foreign_same_name_is_renamed_not_removed(self):
        before = self.write_existing('movie.mp4', b'precious family video')
        final, how = self.grab()
        self.assertEqual(final, before)                   # same path, now our content
        self.assertEqual(os.path.getsize(before), 10)
        clashes = [name for name in os.listdir(self.lib) if '.conflict-' in name]
        self.assertEqual(len(clashes), 1, '用户的文件应改名保留')
        with open(os.path.join(self.lib, clashes[0]), 'rb') as handle:
            self.assertEqual(handle.read(), b'precious family video')
        self.assertEqual(how, 'downloaded')
        self.assertTrue(os.path.isfile(final))

    def test_another_records_copy_is_preserved(self):
        path = os.path.join(self.lib, 'movie.mp4')
        self.write_existing('movie.mp4', b'half-written by us earlier')
        self.pipeline.state.file('OTHER')['local'] = path
        self.pipeline.state.file('OTHER')['state'] = 'done'
        self.pipeline.state.file('OTHER')['size'] = 3
        self.grab()
        self.assertEqual(len([name for name in os.listdir(self.lib)
                              if '.conflict-' in name]), 1)
        self.assertEqual(os.path.getsize(path), 10)


class TestNameCollisions(unittest.TestCase):
    """Remote names come from someone else's folders, so collisions are the norm
    and a silent overwrite would be data loss."""

    def setUp(self):
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        self.dest = os.path.join(self.dir, 'library', 'OneSeries')
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'),
                                  max_files=0, dest=self.dest, connections=1, gap=0)
        self.pipeline = Pipeline(args, Log(quiet=True))

    def alloc(self, path):
        return os.path.basename(self.pipeline.dest_path(
            {'name': path.rsplit('/', 1)[-1], 'path': path}, self.dest))

    def test_first_file_keeps_its_name(self):
        self.assertEqual(self.alloc('一/同样的名字.mp4'), '同样的名字.mp4')

    def test_second_file_with_same_name_gets_its_parent(self):
        self.alloc('一/同样的名字.mp4')
        self.assertEqual(self.alloc('二/同样的名字.mp4'), '二 - 同样的名字.mp4')

    def test_reallocation_is_stable(self):
        path = '一/同样的名字.mp4'
        self.assertEqual(self.alloc(path), self.alloc(path))

    def test_repeated_parent_still_diverges(self):
        self.alloc('一/片.mp4')
        self.alloc('二/片.mp4')
        self.assertEqual(self.alloc('二/片.mp4 (2)'), '片.mp4 (2)')

    def test_root_level_file_without_parent(self):
        self.alloc('重名.mp4')
        second = self.alloc('别的/重名.mp4')
        self.assertTrue(second.endswith('.mp4'))
        self.assertNotEqual(second, '重名.mp4')


class TestSegmentRequest(unittest.TestCase):
    """Regression cover for the bug where a retry re-read its resume offset from the
    original plan and appended a duplicate copy onto the segment."""

    def setUp(self):
        import pikpakget.stream as stream
        self.stream = stream
        self.dir = tempfile.mkdtemp()
        self.item = {'index': 0, 'path': os.path.join(self.dir, '000'),
                     'start': 0, 'end': 999, 'want': 1000, 'have': 0}

    def test_resume_offset_comes_from_the_file_not_the_plan(self):
        with open(self.item['path'], 'wb') as handle:
            handle.truncate(400)
        self.item['have'] = 9999                      # a stale plan value
        request = self.stream.segment_request(self.item)
        self.assertEqual(request['range'], '400-999')
        self.assertEqual(request['remaining'], 600)

    def test_a_size_limit_is_sent_so_range_cannot_be_ignored_silently(self):
        command = self.stream.build_command(self.item, 'http://invalid.invalid/url')
        self.assertIn('--max-filesize', command)
        self.assertEqual(command[command.index('--max-filesize') + 1], '1000')

    def test_complete_segment_is_not_fetched_again(self):
        with open(self.item['path'], 'wb') as handle:
            handle.truncate(1000)
        self.assertIsNone(self.stream._spawn(self.item, 'http://invalid.invalid/url'))

    def test_the_spawned_stream_is_drained_into_sized_writes(self):
        import io
        import types
        payload = b'x' * (3 * (1 << 20) + 10)
        process = types.SimpleNamespace(stdout=io.BytesIO(payload),
                                        terminate=lambda: self.fail('must not terminate'))
        path = os.path.join(tempfile.mkdtemp(), 'segment')
        self.stream._drain(process, path)
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), payload)

    def test_a_segment_longer_than_its_range_is_unusable(self):
        # two writers on one file leave a shifted middle: the head is right, and the
        # length can still come out right, so keeping the prefix yields a file that
        # is complete, the correct size and wrong inside
        with open(self.item['path'], 'wb') as handle:
            handle.truncate(1500)
        self.assertEqual(self.stream.wipe_overshot([self.item]), [0])
        self.assertFalse(os.path.exists(self.item['path']))
        self.assertEqual(self.stream._segment_have(self.item), 0)

    def test_exact_segment_is_kept(self):
        with open(self.item['path'], 'wb') as handle:
            handle.truncate(1000)
        self.assertEqual(self.stream.wipe_overshot([self.item]), [])
        self.assertTrue(os.path.exists(self.item['path']))
        self.assertEqual(self.stream._segment_have(self.item), 1000)

    def test_reap_waits_for_children_so_the_next_round_cannot_share_the_file(self):
        class Proc:
            def __init__(self):
                self.terminated = False
                self.waited = False

            def poll(self):
                return None if not self.terminated else 0

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                if not self.terminated:
                    raise AssertionError('reap must terminate before waiting')
                self.waited = True
                return 0

        proc = self.Proc = Proc()
        self.stream.reap([proc])
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.waited)


class TestStarvationFallback(unittest.TestCase):
    """Starved lanes are not a server error to retry against: the segments cost
    minutes of back-off for bytes a single connection would have delivered sooner."""

    def setUp(self):
        from pikpakget.api import PikPakError
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'),
                                  dest=os.path.join(self.dir, 'lib'), max_files=0,
                                  connections=4, gap=0, repeat=0)
        self.pipeline = Pipeline(args, Log(quiet=True))
        self.PikPakError = PikPakError
        self.stream_calls = []
        self.pipeline.client.download_url = lambda fid: ('http://host/url', {})
        import pikpakget.pipeline as pipeline
        self.addCleanup(setattr, pipeline, 'download_segments', pipeline.download_segments)
        self.addCleanup(setattr, pipeline, 'download_stream', pipeline.download_stream)

    def starve(self, url_of, target, total, connections, **kwargs):
        raise self.PikPakError('分段多次未完成，暂停本文件: 段 0,1,2,3')

    def fake_stream(self, url, target, expected=0, resume=0, *args, **kwargs):
        self.stream_calls.append((expected, resume))
        with open(target, 'wb') as handle:
            handle.truncate(expected)
        return expected

    def test_a_starved_file_falls_back_to_one_stream(self):
        import pikpakget.pipeline as pipeline
        pipeline.download_segments = self.starve
        pipeline.download_stream = self.fake_stream
        node = {'name': 'x.mp4', 'size': 5000, 'path': 'x.mp4', 'local': None}
        final, how = self.pipeline.fetch_to('FILEID', node, os.path.join(self.dir, 'lib'))
        self.assertEqual(self.stream_calls, [(5000, 0)])
        self.assertEqual(how, 'downloaded')
        self.assertEqual(self.pipeline.args.connections, 4)      # first time: keep trying

    def test_two_starved_files_end_segmentation_for_the_run(self):
        import pikpakget.pipeline as pipeline
        pipeline.download_segments = self.starve
        pipeline.download_stream = self.fake_stream
        for name in ('a.mp4', 'b.mp4'):
            node = {'name': name, 'size': 5000, 'path': name, 'local': None}
            self.pipeline.fetch_to('FILEID', node, os.path.join(self.dir, 'lib'))
        self.assertEqual(self.pipeline.args.connections, 1)
        self.assertEqual(self.pipeline.starved_files, 2)


class TestSegmentIdentity(unittest.TestCase):
    """Resuming a segment assumes those bytes are the prefix of the same content.
    A replaced upstream file breaks that assumption, so the stale prefix must go."""

    def setUp(self):
        import pikpakget.stream as stream
        self.stream = stream
        self.dir = tempfile.mkdtemp()

    def write_segment(self, name, size):
        with open(os.path.join(self.dir, name), 'wb') as handle:
            handle.truncate(size)

    def plan(self, total):
        return self.stream.plan_segments(total, 2, self.dir)

    def test_same_size_resume_keeps_partial_bytes(self):
        self.plan(1000)
        self.write_segment('000', 120)
        plan = self.plan(1000)
        self.assertEqual(self.stream._segment_have(plan[0]), 120)

    def test_replaced_file_discards_the_stale_prefix(self):
        self.plan(1000)
        self.write_segment('000', 120)
        self.plan(2000)                                   # same id, new size upstream
        plan = self.plan(2000)
        self.assertEqual(self.stream._segment_have(plan[0]), 0)

    def test_the_wipe_happens_once_not_every_round(self):
        self.plan(1000)
        self.write_segment('000', 120)
        self.plan(2000)
        self.plan(2000)
        self.plan(2000)
        plan = self.plan(2000)
        self.assertEqual(self.stream._segment_have(plan[0]), 0)
        self.write_segment('000', 500)                    # fresh partial progress
        self.assertEqual(self.stream._segment_have(self.plan(2000)[0]), 500)


class TestQuotaWait(unittest.TestCase):
    """After deleting a cloud copy the tool waits for the quota to fall. An
    unrelated parked copy must not turn that into a 150 s stall on every file."""

    def setUp(self):
        from pikpakget.pipeline import Log, Pipeline
        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.state'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0)
        self.pipeline = Pipeline(args, Log(quiet=True))
        self.readings = []

    def feed(self, usages):
        self.readings = list(usages)
        self.pipeline.space = lambda: {'limit': 6_442_450_944, 'usage': self.readings.pop(0),
                                       'in_trash': 0, 'free': 0}

    def test_near_miss_is_accepted_immediately(self):
        before, dropped = 2_127_000_000, 399_000_000
        self.feed([1_727_000_000])                      # floor is 1_728_000_000
        space = self.pipeline.wait_space_freed(dropped, before, timeout=1)
        self.assertEqual(space['usage'], 1_727_000_000)

    def test_copy_missing_from_baseline_does_not_wait_for_unrelated_files(self):
        self.feed([126_200_000])
        space = self.pipeline.wait_space_freed(126_900_000, 126_200_000, timeout=1)
        self.assertEqual(space['usage'], 126_200_000)

    def test_a_real_stall_still_times_out(self):
        self.feed([4_000_000_000, 4_000_000_000])
        space = self.pipeline.wait_space_freed(399_000_000, 4_400_000_000, timeout=1)
        self.assertEqual(space['usage'], 4_000_000_000)


class TestLogQuiet(unittest.TestCase):
    """--quiet must silence the chatter but never a warning, or a stalled run looks
    healthy from the terminal."""

    def test_info_suppressed_warning_kept(self):
        import contextlib
        import io
        from pikpakget.pipeline import Log
        quiet = Log(quiet=True)
        loud = Log(quiet=False)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            quiet('进度 50%', 'info')
            quiet('被限流', 'warn')
            loud('普通一行', 'info')
        printed = buffer.getvalue()
        self.assertNotIn('进度 50%', printed)
        self.assertIn('被限流', printed)
        self.assertIn('普通一行', printed)

    def test_debug_is_opt_in(self):
        import contextlib
        import io
        from pikpakget.pipeline import Log
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            Log(quiet=False)('内部细节', 'debug')
        self.assertEqual(buffer.getvalue(), '')


class TestSegmentResume(unittest.TestCase):
    """A retry must read its offset from the file as it stands now. Trusting the
    length recorded when the plan was built re-downloads overlapping bytes and
    appends them, which silently grows the file past its real size."""

    def setUp(self):
        import pikpakget.stream as stream
        self.stream = stream
        self.dir = tempfile.mkdtemp()

    def item(self, index, start, end, have=0):
        path = os.path.join(self.dir, f'{index:03d}')
        if have:
            with open(path, 'wb') as handle:
                handle.truncate(have)
        return {'index': index, 'path': path, 'start': start, 'end': end,
                'want': end - start + 1, 'have': 0}

    def test_offset_follows_the_file_not_the_plan(self):
        item = self.item(1, 1000, 1999, have=300)          # 300 bytes already down
        request = self.stream.segment_request(item)
        self.assertEqual(request['range'], '1300-1999')
        self.assertEqual(request['remaining'], 700)
        self.assertEqual(request['max_filesize'], 700)

    def test_complete_segment_needs_no_request(self):
        item = self.item(0, 0, 499, have=500)
        self.assertEqual(self.stream.segment_request(item)['remaining'], 0)

    def test_a_segment_written_past_its_range_is_refetched_whole(self):
        # the byte-count check cannot see this damage, and trusting the prefix is how
        # a 400 MB file ended up right in the head, shifted in the middle, and short
        # by exactly the overlap at the end
        good = self.item(0, 0, 499, have=500)
        bad = self.item(1, 500, 999, have=560)
        self.assertEqual(self.stream.wipe_overshot([good, bad]), [1])
        self.assertFalse(os.path.exists(bad['path']))
        self.assertTrue(os.path.exists(good['path']))
        self.assertEqual(self.stream._segment_have(good), 500)

    def test_range_is_capped_so_a_ignoring_cannot_double_the_file(self):
        command = self.stream.build_command(self.item(2, 200, 299), 'http://host/url')
        self.assertIn('--max-filesize', command)
        self.assertEqual(command[command.index('--max-filesize') + 1], '100')


class TestTransientNetworkRetry(unittest.TestCase):
    """A dropped TLS session is routine here. Treating it as "this link is broken"
    skipped a 404 GB link after one hiccup, which is the failure this covers."""

    def setUp(self):
        from pikpakget.api import Client
        dirpath = tempfile.mkdtemp()
        self.client = Client(session_path=os.path.join(dirpath, 'session.json'),
                             device_id_path=os.path.join(dirpath, 'device_id'))
        self.client.session.store({'access_token': 'a' * 40, 'refresh_token': 'r',
                                   'sub': 'u', 'expires_at': time.time() + 3600})
        self.client.captcha_token = lambda action: 'captcha-token'
        self.slept = []
        self.client._raw = self.fake_raw
        self.patches = []

    def fake_raw(self, *args, **kwargs):
        raise AssertionError('replaced per test')

    def feed(self, results):
        queue = collections.deque(results)

        def raw(method, url, **kwargs):
            return queue.popleft() if queue else (200, {})
        self.client._raw = raw

    def waits(self):
        import pikpakget.api as api
        clock = [0.0]
        original_sleep, original_monotonic = api.time.sleep, api.time.monotonic

        def fake_sleep(seconds):
            self.slept.append(seconds)
            clock[0] += seconds

        api.time.sleep = fake_sleep
        api.time.monotonic = lambda: clock[0]
        self.addCleanup(setattr, api.time, 'sleep', original_sleep)
        self.addCleanup(setattr, api.time, 'monotonic', original_monotonic)

    def test_a_dropped_connection_is_retried_and_then_succeeds(self):
        self.feed([(None, {'error_description': 'URLError: SSL EOF'}),
                   (None, {'error_description': 'URLError: SSL EOF'}),
                   (200, {'quota': {'limit': '10'}})])
        self.waits()
        self.assertEqual(self.client.about(), {'quota': {'limit': '10'}})
        self.assertEqual(sum(self.slept), 5 + 15)

    def test_giving_up_only_happens_after_the_whole_wait_ladder(self):
        import pikpakget.api as api
        self.feed([(None, {'error_description': 'URLError: SSL EOF'})] * 5)
        self.waits()
        with self.assertRaises(api.PikPakError) as caught:
            self.client.about()
        self.assertEqual(sum(self.slept), 5 + 15 + 45 + 120)
        self.assertTrue(caught.exception.network, 'transport failures are marked network')
        self.assertFalse(caught.exception.throttled, 'a dead link is not a rate limit')

    def test_a_permanent_error_is_not_retried(self):
        self.feed([(404, {'error_description': 'share not found'})])
        self.waits()
        with self.assertRaises(Exception):
            self.client.share_info('MISSINGSHAREID')
        self.assertEqual(self.slept, [], 'a 404 must not be retried')

    def test_rate_limit_backs_off_far_longer_than_a_blip(self):
        self.feed([(429, {'error_description': 'slow down'}), (200, {})],)
        self.waits()
        self.client.about()
        self.assertEqual(sum(self.slept), 30)


class TestStopOnZeroProgress(unittest.TestCase):
    """Repeat passes exist to pick up transient failures; looping while nothing
    lands is exactly the hammering that gets an account flagged."""

    def setUp(self):
        from pikpakget.pipeline import Log, Pipeline
        self.dir = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(self.dir, '.state'),
                                  dest=os.path.join(self.dir, 'lib'), max_files=0,
                                  connections=1, gap=0, repeat=0, dry_run=False,
                                  inventory_only=False, limit=0,
                                  no_delete=False, log='-', quiet=True)
        self.pipeline = Pipeline(args, Log(quiet=True))
        os.makedirs(args.dest, exist_ok=True)
        self.pipeline.space = lambda: {'limit': 6_000_000_000, 'usage': 0,
                                       'in_trash': 0, 'free': 6_000_000_000}
        self.calls = 0

        def failing_link(job):
            self.calls += 1
            self.pipeline.state.link(job['url'])['status'] = 'error'
            return 'error'
        self.pipeline.run_link = failing_link
        self.jobs = [{'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
                      'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'S', 'order': 1}]

    def test_a_zero_progress_pass_stops_instead_of_retrying_forever(self):
        self.assertEqual(self.pipeline.run(self.jobs), 1)
        self.assertEqual(self.calls, 1)

    def test_repeat_limit_is_respected_when_progress_happens(self):
        self.pipeline.args.repeat = 2
        state = {'n': 0}

        def occasionally_ok(job):
            state['n'] += 1
            if state['n'] % 2:
                self.pipeline.bytes_done += 10
                self.pipeline.files_done += 1
            self.pipeline.state.link(job['url'])['status'] = 'error'
            return 'error'
        self.pipeline.run_link = occasionally_ok
        self.pipeline.run(self.jobs)
        self.assertLessEqual(state['n'], 4)


class TestSegmentSafetyValve(unittest.TestCase):
    """The refusal-vs-starvation distinction is the risk-control safety valve: a
    refusal must drop to one connection, an unlucky lane must not."""

    class DeadProcess:
        def poll(self):
            return 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def setUp(self):
        import pikpakget.stream as stream
        self.stream = stream
        self.dir = tempfile.mkdtemp()
        self.target = os.path.join(self.dir, 'file.bin')
        self.probes = []

        def fake_spawn(item, url):
            handle = open(item['path'], 'ab')         # touch it, but deliver nothing
            handle.close()
            return self.DeadProcess()

        self.spawn = stream._spawn
        stream._spawn = fake_spawn
        self.addCleanup(setattr, stream, '_spawn', self.spawn)

    def probe(self, code):
        def fake(url, start=0, log=None, note=''):
            self.probes.append(code)
            return code
        self.original = self.stream.probe_status
        self.stream.probe_status = fake
        self.addCleanup(setattr, self.stream, 'probe_status', self.original)

    def run_download(self):
        return self.stream.download_segments(lambda: 'http://invalid.invalid', self.target,
                                             1000, 4, wait=lambda seconds: None,
                                             log=lambda message, level='info': None)

    def test_a_round_that_made_progress_is_not_penalised_with_a_wait(self):
        """Back-off is for dead rounds. Sleeping 60s after a round that moved bytes
        was throwing away about a third of the transfer time."""
        calls = []

        def spawn_lanes(item, url):
            calls.append(item['index'])
            # a third of each lane on the first pass, the rest on the next one
            with open(item['path'], 'ab') as handle:
                handle.truncate(item['want'] if len(calls) > 2 else item['want'] // 3)
            return self.DeadProcess()

        self.stream._spawn = spawn_lanes
        self.probe('206')
        waits = []
        result = self.stream.download_segments(lambda: 'http://invalid.invalid', self.target,
                                              1000, 2, wait=waits.append,
                                              log=lambda message, level='info': None)
        self.assertEqual(result, 1000)
        self.assertEqual([seconds for seconds in waits if seconds >= 60], [],
                         'productive rounds must not trigger back-off')


    def test_refusal_raises_segment_refused(self):
        from pikpakget.api import PikPakError
        from pikpakget.stream import SegmentRefused
        self.probe('403')
        with self.assertRaises(SegmentRefused) as caught:
            self.run_download()
        self.assertIn('403', str(caught.exception), 'the refusal code should be reported')
        self.assertTrue(self.probes, 'the CDN should be probed before giving up')
        self.assertTrue(issubclass(SegmentRefused, PikPakError))

    def test_starvation_keeps_trying_and_does_not_blame_the_server(self):
        from pikpakget.api import PikPakError
        from pikpakget.stream import SegmentRefused
        self.probe('206')
        with self.assertRaises(PikPakError) as caught:
            self.run_download()
        self.assertNotIsInstance(caught.exception, SegmentRefused)
        self.assertIn('未完成', str(caught.exception))

    def test_segment_directory_is_scoped_to_its_width(self):
        self.assertNotEqual(self.stream._segment_path('/tmp/a.part', 2),
                            self.stream._segment_path('/tmp/a.part', 4))


class TestCaptchaSign(unittest.TestCase):
    def test_shape_and_stability(self):
        sign, stamp = captcha_sign('CLIENTID', 'DEVICEID', timestamp='1700000000000')
        self.assertTrue(sign.startswith('1.'))
        self.assertEqual(len(sign), 2 + 32)
        again, _ = captcha_sign('CLIENTID', 'DEVICEID', timestamp='1700000000000')
        self.assertEqual(sign, again)

    def test_device_and_timestamp_change_the_sign(self):
        base, _ = captcha_sign('CLIENTID', 'DEVICEID', timestamp='1700000000000')
        other, _ = captcha_sign('CLIENTID', 'OTHERDEV', timestamp='1700000000000')
        self.assertNotEqual(base, other)

    def test_timestamp_defaults_to_now(self):
        _, stamp = captcha_sign('CLIENTID', 'DEVICEID')
        self.assertGreater(int(stamp), 1_600_000_000_000)


class TestState(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'state.json')

    def test_roundtrip_and_defaults(self):
        state = State(self.path)
        state.file('FILE1', 'url-a').update({'size': 10, 'state': 'done'})
        state.save()
        reloaded = State(self.path)
        self.assertEqual(reloaded.file('FILE1')['size'], 10)
        self.assertEqual(reloaded.file('FILE1')['link_key'], 'url-a')
        self.assertNotIn('url', reloaded.file('FILE1'))
        self.assertEqual(reloaded.data['links'], {})

    def test_series_paths_are_relative_and_survive_moving_the_whole_series(self):
        from pikpakget.state import STATE_VERSION
        original = os.path.join(self.dir, 'original')
        moved = os.path.join(self.dir, 'moved')
        os.makedirs(os.path.join(original, 'sub'))
        path = os.path.join(original, '.pikpakget', 'state.json')
        state = State(path, root=original)
        record = state.file('FILE1', 'url-a')
        record.update({'local': os.path.join(original, 'sub', 'one.mp4'),
                       'home': os.path.join(original, 'sub', 'one.mp4'),
                       'quarantined': None})
        state.save()
        with open(path, encoding='utf-8') as handle:
            saved = json.load(handle)
        self.assertEqual(saved['version'], STATE_VERSION)
        self.assertEqual(next(iter(saved['files'].values()))['local'], 'sub/one.mp4')
        self.assertNotIn(original, json.dumps(saved))
        os.rename(original, moved)
        reloaded = State(os.path.join(moved, '.pikpakget', 'state.json'), root=moved)
        self.assertEqual(reloaded.file('FILE1')['local'], os.path.join(moved, 'sub', 'one.mp4'))

    def test_series_state_rejects_absolute_and_escaping_paths(self):
        from pikpakget.api import PikPakError
        root = os.path.join(self.dir, 'Series')
        path = os.path.join(root, '.pikpakget', 'state.json')
        state = State(path, root=root)
        state.file('FILE1', 'url-a')['local'] = os.path.join(self.dir, 'outside.mp4')
        with self.assertRaisesRegex(PikPakError, '超出系列目录'):
            state.save()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump({'version': state.data['version'], 'links': {},
                       'files': {'file': {'local': '../outside.mp4'}}}, handle)
        with self.assertRaisesRegex(PikPakError, '超出系列目录'):
            State(path, root=root)

    def test_corrupt_state_is_preserved_not_ignored(self):
        with open(self.path, 'w') as handle:
            handle.write('{not json')
        State(self.path)
        backups = [name for name in os.listdir(self.dir) if 'corrupt' in name]
        self.assertEqual(len(backups), 1)

    def test_read_only_scan_does_not_back_up_corrupt_state(self):
        from pikpakget.api import PikPakError
        with open(self.path, 'w') as handle:
            handle.write('{not json')
        with self.assertRaisesRegex(PikPakError, '状态文件读不了'):
            State(self.path, read_only=True)
        self.assertEqual(os.listdir(self.dir), ['state.json'])

    def test_unsupported_state_is_refused_without_replanning(self):
        from pikpakget.api import PikPakError
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'version': 1, 'links': {}, 'files': {}}, handle)
        with self.assertRaises(PikPakError):
            State(self.path)
        self.assertEqual(os.listdir(self.dir), ['state.json'])

    def test_previous_series_format_is_rejected_without_migration(self):
        from pikpakget.api import PikPakError
        old = {'version': 4, 'links': {'share\tSeries': {}},
               'files': {'share\tSeries\tF1': {'url': 'share\tSeries'}}}
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump(old, handle)
        with self.assertRaisesRegex(PikPakError, '状态版本不受支持'):
            State(self.path)
        with open(self.path, encoding='utf-8') as handle:
            self.assertEqual(json.load(handle), old)

    def test_files_of_groups_by_link(self):
        state = State(self.path)
        state.file('A', 'url-a')
        state.file('B', 'url-b')
        self.assertEqual(len(state.files_of('url-a')), 1)

    def test_save_is_atomic(self):
        state = State(self.path)
        state.link('url-a')['status'] = 'active'
        state.save()
        with open(self.path) as handle:
            json.load(handle)
        self.assertFalse(os.path.exists(self.path + '.tmp'))

    def test_state_and_corrupt_backup_are_private(self):
        state = State(self.path)
        state.save()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{broken')
        os.chmod(self.path, 0o644)
        State(self.path)
        backup = next(name for name in os.listdir(self.dir) if '.corrupt-' in name)
        self.assertEqual(os.stat(os.path.join(self.dir, backup)).st_mode & 0o777, 0o600)

    def test_new_state_directory_is_private(self):
        directory = os.path.join(self.dir, '.pikpakget')
        State(os.path.join(directory, 'state.json')).save()
        self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)


class TestSignInDiagnostics(unittest.TestCase):
    """A refusal the user cannot read is a refusal they cannot report — and the body
    that explains it sits next to a live captcha token, which is precisely what would
    end up pasted into an issue."""

    def setUp(self):
        from pikpakget.api import Client
        dirpath = tempfile.mkdtemp()
        self.client = Client(session_path=os.path.join(dirpath, 'session.json'),
                             device_id_path=os.path.join(dirpath, 'device_id'))

    def answer(self, captcha, signin):
        def raw(method, url, **kwargs):
            return captcha if 'captcha' in url else signin
        self.client._raw = raw

    def test_the_refusal_quotes_the_server_but_not_the_token(self):
        from pikpakget.api import PikPakError
        self.answer((200, {'captcha_token': 'LIVE-TOKEN-VALUE'}),
                    (400, {'error_description': 'AccessProhibited', 'tip': 'x' * 400}))
        with self.assertRaises(PikPakError) as caught:
            self.client.sign_in('user@example.com', 'pw')
        text = str(caught.exception)
        self.assertIn('AccessProhibited', text, 'the reason has to survive')
        self.assertNotIn('LIVE-TOKEN-VALUE', text, 'the captcha token must not')
        self.assertLess(len(text), 900, 'long server fields must be clamped')
        self.assertIn('出口地址', text, 'the observed cause belongs in the advice')

    def test_a_captcha_that_never_arrives_is_named_as_such(self):
        from pikpakget.api import PikPakError
        self.answer((400, {'error_description': 'shield blocked'}), (200, {}))
        with self.assertRaises(PikPakError) as caught:
            self.client.sign_in('user@example.com', 'pw')
        self.assertIn('无法取得登录验证码', str(caught.exception))
        self.assertIn('shield blocked', str(caught.exception))


class TestSessionVersusOneBadLink(RunLinkHarness):
    """PikPak answers 403 for a dead session and for a share that has been revoked,
    and the two are indistinguishable at the call site. Guessing "dead session" on
    the first one stops a run that has days of scheduling left."""

    def error(self, status=403):
        from pikpakget.api import PikPakError
        return PikPakError('access denied', status=status)

    def link_that_is_refused(self):
        self.pipeline.inventory = lambda job: (_ for _ in ()).throw(self.error())
        return {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
                'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'Series', 'order': 1}

    def test_one_refusal_skips_the_link_instead_of_stopping_the_run(self):
        self.assertFalse(self.pipeline.note_throttle(self.error()))
        self.assertEqual(self.pipeline.auth_hits, 1)

    def test_run_link_reports_an_error_not_a_stop(self):
        self.assertEqual(self.pipeline.run_link(self.link_that_is_refused()), 'error')

    def test_a_listing_that_answers_clears_the_suspicion(self):
        self.pipeline.auth_hits = 2
        self.pipeline.inventory = lambda job: {'title': 'Series', 'token': 'T',
                                              'files': [], 'total': 0, 'folders': 0,
                                              'truncated': False}
        job = {'url': 'https://mypikpak.com/s/EXAMPLEID1111111111', 'share_id':
               'EXAMPLEID1111111111', 'pass_code': '', 'folder': 'Series', 'order': 1}
        self.pipeline.run_link(job)
        self.assertEqual(self.pipeline.auth_hits, 0)

    def test_refusals_in_a_row_do_blame_the_session(self):
        for _ in range(AUTH_STOP - 1):
            self.assertFalse(self.pipeline.note_throttle(self.error()))
        self.assertTrue(self.pipeline.note_throttle(self.error()))

    def test_a_session_the_server_refused_to_refresh_stops_at_once(self):
        self.pipeline.client.session_dead = True
        self.assertTrue(self.pipeline.note_throttle(self.error()))
        self.assertEqual(self.pipeline.auth_hits, 0)


    def test_the_last_attempt_keeps_the_bytes_and_marks_them_unverified(self):
        # an unseen block size is not proof of damage, and 400 MB is not free to
        # throw away on a guess: once the retries are spent the bytes stay
        self.assertEqual(self.run_one(size=100, digest='0' * 40)[0], 'retry')
        self.pipeline.state.file('SHAREFILE1')['attempts'] = self.module.MAX_ATTEMPTS
        self.assertEqual(self.run_one(size=100, digest='0' * 40)[0], 'incomplete')
        record = self.pipeline.state.file('SHAREFILE1')
        self.assertEqual(record['state'], 'unverified')
        self.assertTrue(os.path.exists(record['local']), 'the bytes were kept')
        # promote works on `<name>.mp4.part`; naming the quarantine after *that* path
        # left the library with a permanent `.part` that fetch_to read as progress
        self.assertEqual(os.path.basename(record['local']), 'a.mp4.unverified')
        self.assertEqual(os.path.basename(record['home']), 'a.mp4')
        self.assertEqual(record['quarantined'], record['local'])

    def test_a_quarantined_file_is_not_fetched_again_on_the_next_pass(self):
        self.run_one(size=100, digest='0' * 40)
        self.pipeline.state.file('SHAREFILE1')['attempts'] = self.module.MAX_ATTEMPTS
        self.run_one(size=100, digest='0' * 40)
        self.downloads.clear()
        self.assertEqual(self.run_one(size=100, digest='0' * 40)[0], 'incomplete')
        self.assertEqual(self.downloads, [], 'no re-litigating an unproven rule per pass')

    def test_deleting_the_quarantine_asks_for_another_download(self):
        self.run_one(size=100, digest='0' * 40)
        record = self.pipeline.state.file('SHAREFILE1')
        record['attempts'] = self.module.MAX_ATTEMPTS
        self.run_one(size=100, digest='0' * 40)
        os.remove(record['local'])
        self.downloads.clear()
        self.run_one(size=100, digest='0' * 40)
        self.assertEqual(len(self.downloads), 1)

    def test_a_remembered_block_size_is_tried_first(self):
        self.pipeline.hash_hint = None
        sizes = self.pipeline.hash_sizes({'hash_piece': 2 << 20})
        self.assertEqual(sizes[0], 2 << 20)
        self.assertEqual(len(sizes), len(local.PIECE_SIZES))
        self.assertEqual(self.pipeline.hash_sizes(None)[0], local.PIECE_SIZES[0])
        # the previous file's answer carries over to the next one in the same run
        self.pipeline.hash_hint = 4 << 20
        self.assertEqual(self.pipeline.hash_sizes(None)[0], 4 << 20)


class TestRefreshFailureIsNotAlwaysFatal(unittest.TestCase):
    """A socket that never reached the server says nothing about the session."""

    def setUp(self):
        from pikpakget.api import Client
        dirpath = tempfile.mkdtemp()
        self.client = Client(session_path=os.path.join(dirpath, 'session.json'),
                             device_id_path=os.path.join(dirpath, 'device_id'))
        self.client.session.store({'access_token': 'a' * 40, 'refresh_token': 'r',
                                   'sub': 'u', 'expires_at': time.time() + 3600})
        self.client._wait = lambda seconds: None

    def answer(self, result):
        self.client._raw = lambda *args, **kwargs: result

    def test_a_blip_leaves_the_session_marked_alive(self):
        from pikpakget.api import PikPakError
        self.answer((None, {'error_description': 'URLError: connection reset'}))
        with self.assertRaises(PikPakError):
            self.client.refresh()
        self.assertFalse(self.client.session_dead)

    def test_a_refused_refresh_marks_the_session_dead(self):
        from pikpakget.api import PikPakError
        self.answer((403, {'error_description': 'invalid refresh token'}))
        with self.assertRaises(PikPakError):
            self.client.refresh()
        self.assertTrue(self.client.session_dead)

    def test_the_auth_endpoint_being_down_is_not_a_dead_session(self):
        # 5xx is the server having a bad minute; treating it as a refusal would stop a
        # multi-day run and send the user to re-login for nothing
        from pikpakget.api import PikPakError
        self.answer((503, {'error_description': 'temporarily unavailable'}))
        with self.assertRaises(PikPakError):
            self.client.refresh()
        self.assertFalse(self.client.session_dead)


class TestUnsupportedPlatform(unittest.TestCase):
    """`import fcntl` at module scope made Windows fail with a traceback before it
    could even print an explanation."""

    def test_windows_refuses_with_advice_and_still_answers_version(self):
        import contextlib
        import io
        import pikpakget.cli as cli
        original = cli.fcntl
        cli.fcntl = None
        self.addCleanup(setattr, cli, 'fcntl', original)
        with contextlib.redirect_stderr(io.StringIO()) as refused:
            self.assertEqual(cli.main(['--whoami']), 2)
        self.assertIn('WSL', refused.getvalue())
        self.assertEqual(cli.main(['--version']), 0)


class TestDailyTrafficCap(unittest.TestCase):
    """A free account gets 20 GB of downstream traffic a day, and the wall it returns
    is a plain HTTP 400 with an upsell body. Nothing in the retry ladder reads that as
    a stop condition, so every remaining file in a 238-file listing would spend its
    attempts against the same limit before the run noticed."""

    CAP_BODY = {'error_description': '{"title":"Today\'s downstream traffic 20.1 G '
                                      'has exceeded the limit 20 G"}', 'error_code': 3}

    def setUp(self):
        from pikpakget.api import Client
        dirpath = tempfile.mkdtemp()
        self.client = Client(session_path=os.path.join(dirpath, 'session.json'),
                             device_id_path=os.path.join(dirpath, 'device_id'))
        self.client.session.store({'access_token': 'a' * 40, 'refresh_token': 'r',
                                   'sub': 'u', 'expires_at': time.time() + 3600})
        self.client.captcha_token = lambda action: 'captcha-token'
        self.slept = []
        import pikpakget.api as api
        clock = [0.0]
        original_sleep, original_monotonic = api.time.sleep, api.time.monotonic

        def fake_sleep(seconds):
            self.slept.append(seconds)
            clock[0] += seconds

        api.time.sleep = fake_sleep
        api.time.monotonic = lambda: clock[0]
        self.addCleanup(setattr, api.time, 'sleep', original_sleep)
        self.addCleanup(setattr, api.time, 'monotonic', original_monotonic)

    def feed(self, result):
        self.client._raw = lambda *args, **kwargs: result

    def test_the_cap_is_named_by_type_not_left_as_a_generic_400(self):
        from pikpakget.api import TrafficCapped
        self.feed((400, self.CAP_BODY))
        with self.assertRaises(TrafficCapped) as caught:
            self.client.download_url('FILEID')
        self.assertIn('20.1 G', str(caught.exception), 'the server\'s own figure should survive')
        self.assertEqual(self.slept, [], 'a daily limit must not enter the back-off ladder')

    def test_an_ordinary_400_is_still_just_a_failed_call(self):
        from pikpakget.api import PikPakError, TrafficCapped
        self.feed((400, {'error_description': 'share not found', 'error_code': 40001}))
        with self.assertRaises(PikPakError) as caught:
            self.client.download_url('FILEID')
        self.assertNotIsInstance(caught.exception, TrafficCapped)

    def test_the_first_cap_ends_the_run_without_counting_towards_throttle_rules(self):
        from pikpakget.api import TrafficCapped
        from pikpakget.pipeline import Log, Pipeline
        import argparse
        dirpath = tempfile.mkdtemp()
        args = argparse.Namespace(state_dir=os.path.join(dirpath, '.s'), dest=dirpath,
                                  max_files=0, connections=1, gap=0, repeat=0)
        pipeline = Pipeline(args, Log(quiet=True))
        error = TrafficCapped('今日下行流量已到上限', status=400, code=3)
        self.assertTrue(pipeline.note_throttle(error))
        self.assertEqual(pipeline.throttle_hits, 0, 'it is not a rate limit')
        self.assertEqual(pipeline.auth_hits, 0, 'and not a credential refusal')


class TestCapDoesNotCondemnTheFile(RunLinkHarness):
    """The attempt spent on a request that failed because of the account's daily
    traffic has to come back, or three cap hits mark the file failed for good."""

    def test_a_capped_request_hands_the_attempt_back(self):
        from pikpakget.api import TrafficCapped
        self.pipeline.client.download_url = lambda fid: (_ for _ in ()).throw(
            TrafficCapped('今日下行流量已到上限', status=400, code=3))
        outcome, _ = self.run_one(size=100)
        self.assertEqual(outcome, 'throttled')
        record = self.pipeline.state.file('SHAREFILE1')
        self.assertEqual((record['state'], record['attempts']), ('pending', 0))
        self.assertIn('流量', record['error'])


class TestHuman(unittest.TestCase):
    def test_binary_units_are_labelled_binary(self):
        self.assertEqual(human(0), '0.0B')
        self.assertEqual(human(1024), '1.0KiB')
        self.assertEqual(human(5 * 1024 ** 3), '5.0GiB')

    def test_terabytes(self):
        self.assertTrue(human(40 * 1024 ** 4).endswith('TiB'))

    def test_the_quota_reads_as_six_gib(self):
        # 6442450944 bytes is exactly 6 GiB; labelling it "6 GB" made two tools'
        # figures disagree by 7%
        self.assertEqual(human(6442450944), '6.0GiB')

    def test_no_decimal_labels_leak(self):
        for size in (1024, 1024 ** 2, 1024 ** 3, 1024 ** 4):
            self.assertFalse(human(size).endswith(('KB', 'MB', 'GB', 'TB')))


if __name__ == '__main__':
    unittest.main()
