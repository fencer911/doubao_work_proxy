import importlib.util
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('parallel_media', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def config(root, capacity=5):
    return SimpleNamespace(transport='http', bot_id='fixture', ms_token='', bdms_profile=None,
        generation_mode='protocol', tool_local_enabled=True, tool_device_id='device-fixture',
        tool_workspace_root=str(root), timeout=5, generation_concurrency=capacity,
        # finalize_video 在 480p 降档时才用；缺了会让收尾路径直接 AttributeError
        transcode_download_dir='')


def ask(conversation, sandbox='sandbox', tool_id='ask'):
    return {'event_type': 1, 'sandbox_id': sandbox, 'tool_call': {
        'id': tool_id, 'name': 'interaction.ask', 'option': {'conversation_id': conversation},
        'input': {'question': '选择风格', 'display_option': [conversation, 'other']}}}


def workspace(conversation, root):
    return {'event_type': 2, 'sandbox_id': 'sandbox-' + conversation, 'command': {
        'id': 'workspace', 'name': 'local.workspace.apply', 'need_ack': True,
        'input': json.dumps({'workspace': {'root': str(root), 'session_id': conversation},
            'operations': [{'type': 'write_file', 'path': '.sessions/' + conversation + '/prompt.txt', 'content': conversation}]})}}


class AccountConcurrency(unittest.TestCase):
    def test_five_generations_overlap_share_one_listener_and_reject_sixth(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory))
            owner._apply_media_preference = lambda kind, value, options, **kwargs: value
            lock = threading.Lock()
            ready, release, uploaded = threading.Event(), threading.Event(), threading.Event()
            jobs, uploads, starts, stops = [], [], [], []
            class LiveThread:
                # 设备流改由「拿到真实 sandbox 后」懒启动（见 runtime.resubscribe），
                # 这里让假 start 表现出“已建立常驻流”，后续 resubscribe 才会走幂等分支。
                def is_alive(self):
                    return True
                def join(self, timeout=None):
                    return None
            def start(dispatcher):
                starts.append(dispatcher)
                dispatcher._thread = LiveThread()
            def post(path, body):
                with lock:
                    uploads.append(body)
                    if len(uploads) == 5:
                        uploaded.set()
                return {'code': 0}
            owner._post_json = post
            def protocol(client, kind, prompt, options):
                client._bind_tool_conversation(prompt)
                runtime = client._active_tool_runtime
                runtime.dispatcher.resubscribe('sandbox-' + prompt)
                runtime.dispatcher._handle_tool_call(ask(prompt, 'sandbox-' + prompt))
                with lock:
                    jobs.append(client)
                    if len(jobs) == 5:
                        ready.set()
                if not release.wait(5):
                    raise AssertionError('generations failed to overlap')
                self.assertEqual(client._active_conversation_id, prompt)
                return {'conversation_id': prompt, 'kind': kind, 'urls': [], 'media_urls': [], 'media_ids': [], 'texts': [], 'errors': [], 'status': 'succeeded'}
            with patch.object(media.ToolLocalDispatcher, 'start', start), \
                 patch.object(media.ToolLocalDispatcher, 'stop', lambda dispatcher: stops.append(dispatcher)), \
                 patch.object(media.DoubaoClient, '_generate_via_protocol', protocol), ThreadPoolExecutor(max_workers=5) as pool:
                futures = [pool.submit(owner.generate, 'image' if i % 2 == 0 else 'video', 'conv-' + str(i), {}) for i in range(5)]
                try:
                    self.assertTrue(ready.wait(5))
                    self.assertTrue(uploaded.wait(5))
                    with self.assertRaises(media.DoubaoBusyError):
                        owner.generate('image', 'sixth', {})
                    self.assertEqual(len(starts), 1)
                    self.assertEqual(stops, [])
                    self.assertEqual(len({id(job._active_tool_runtime) for job in jobs}), 5)
                    self.assertTrue(all(job._signing_lock is owner._signing_lock for job in jobs))
                    self.assertEqual(owner._active_conversation_id, '')
                finally:
                    release.set()
                values = [future.result(timeout=5) for future in futures]
                self.assertEqual({value['conversation_id'] for value in values}, {'conv-' + str(i) for i in range(5)})
                self.assertEqual(len(stops), 1)
                for body in uploads:
                    self.assertEqual(body['tool_result']['content'][0]['text'], body['sandbox_id'].removeprefix('sandbox-'))

    def task(self, dispatcher, root, conversation):
        client = media.DoubaoClient(config(root))
        client._active_conversation_id = conversation
        runtime = media.ToolLocalTaskRuntime(client, dispatcher)
        dispatcher.attach(runtime)
        if conversation:
            dispatcher.bind(runtime, conversation)
        runtime.start()
        return runtime

    def test_prebind_commands_replay_once_in_order_with_per_task_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owner = media.DoubaoClient(config(root))
            dispatcher = media.ToolLocalDispatcher(owner)
            uploads, done = [], threading.Event()
            def post(path, body):
                uploads.append((path, body))
                if len(uploads) == 3:
                    done.set()
                return {'code': 0}
            owner._post_json = post
            dispatcher._handle_command(workspace('conv', root))
            dispatcher._handle_tool_call(ask('conv'))
            runtime = self.task(dispatcher, root, '')
            runtime.client._post_json = post
            runtime.client._active_conversation_id = 'conv'
            dispatcher.bind(runtime, 'conv')
            dispatcher._handle_command(workspace('conv', root))
            try:
                self.assertTrue(done.wait(5))
                self.assertEqual((root / '.sessions/conv/prompt.txt').read_text(), 'conv')
                self.assertTrue(uploads[0][0].endswith('/upload_command_result'))
                self.assertTrue(uploads[1][0].endswith('/upload_tool_call_result_v2'))
                self.assertEqual(uploads[0], uploads[2])
                self.assertEqual(len(runtime._command_results), 1)
            finally:
                dispatcher.detach(runtime)
                runtime.stop()

    def test_unknown_session_is_not_given_to_an_active_task(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory))
            dispatcher = media.ToolLocalDispatcher(owner)
            runtime = self.task(dispatcher, directory, 'known')
            try:
                dispatcher._handle_tool_call(ask('unknown'))
                self.assertEqual(runtime.tool_call_count, 0)
                self.assertEqual(runtime._events.qsize(), 0)
            finally:
                dispatcher.detach(runtime)
                runtime.stop()

    def test_routing_backlog_fails_explicitly_without_discarding_earlier_events(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory))
            dispatcher = media.ToolLocalDispatcher(owner)
            frames = [ask('unbound-' + str(i)) for i in range(1025)]
            raw = ''.join('data: ' + json.dumps(event) + '\n\n' for event in frames).encode()
            class Stream(io.BytesIO):
                headers = {'Content-Type': 'text/event-stream'}
            owner._open = lambda *args: Stream(raw)
            dispatcher._run()
            with self.assertRaisesRegex(media.DoubaoError, 'routing backlog exceeded'):
                dispatcher.raise_if_failed()
            self.assertEqual(len(dispatcher._pending), 1024)
            self.assertEqual(dispatcher._pending[0][1], frames[0])
            self.assertEqual(dispatcher._pending[-1][1], frames[1023])
            self.assertEqual(dispatcher.reconnect_count, 0)

    def test_one_failed_task_does_not_stop_other_task_or_shared_dispatcher(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory))
            dispatcher = media.ToolLocalDispatcher(owner)
            bad, good = self.task(dispatcher, directory, 'bad'), self.task(dispatcher, directory, 'good')
            done = threading.Event()
            bad.client._post_json = lambda *args: (_ for _ in ()).throw(RuntimeError('fixture upload failure'))
            good.client._post_json = lambda *args: done.set() or {'code': 0}
            dispatcher._handle_tool_call(ask('bad'))
            dispatcher._handle_tool_call(ask('good'))
            try:
                self.assertTrue(done.wait(5))
                bad._thread.join(5)
                with self.assertRaises(media.DoubaoError):
                    bad.raise_if_failed()
                good.raise_if_failed()
                dispatcher.raise_if_failed()
                dispatcher.detach(bad)
                bad.stop()
                self.assertFalse(good._stop.is_set())
            finally:
                dispatcher.detach(good)
                good.stop()

    def test_downloads_and_session_files_are_owned_by_the_correct_task(self):
        # Windows 上 Path.home() 读 USERPROFILE，只 patch HOME 不会生效，
        # 下载目录会落到真实用户目录，_checked_path 直接拒掉。
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'HOME': directory, 'USERPROFILE': directory}):
            root = Path(directory) / 'DoubaoWork/chats'
            owner = media.DoubaoClient(config(root))
            dispatcher = media.ToolLocalDispatcher(owner)
            first, second = self.task(dispatcher, root, 'first'), self.task(dispatcher, root, 'second')
            try:
                for runtime, conversation in ((first, 'first'), (second, 'second')):
                    path = root / '.sessions' / conversation / 'result.png'
                    call = {'id': 'download', 'name': 'Bash', 'option': {'conversation_id': conversation},
                        'input': json.dumps({'command': 'curl -L https://fixture.byteimg.com/result.png -o ' + str(path)})}
                    with patch.object(media, 'urlopen', return_value=io.BytesIO(conversation.encode())):
                        body = runtime._bash_result(call, 'sandbox')
                    self.assertFalse(body['tool_result']['isError'])
                    self.assertEqual(path.read_bytes(), conversation.encode())
                    self.assertEqual(runtime.downloads_for(conversation), [str(path.resolve())])
                    self.assertEqual(runtime.downloads_for('second' if conversation == 'first' else 'first'), [])
                with self.assertRaises(ValueError):
                    first._checked_path(root, str(root / '.sessions/second/result.png'))
                shared = root / 'shared.png'
                first._claim_download(shared)
                with self.assertRaises(ValueError):
                    second._claim_download(shared)
            finally:
                dispatcher.detach(first)
                dispatcher.detach(second)
                first.stop()
                second.stop()

    def test_capacity_validation_and_ui_still_uses_one_page(self):
        with tempfile.TemporaryDirectory() as directory:
            for capacity in (0, 51, -1):
                with self.assertRaises(media.DoubaoError):
                    media.DoubaoClient(config(directory, capacity))
            client = media.DoubaoClient(config(directory))
            client.config.generation_mode = 'client_ui'
            client._generation_lock.acquire()
            try:
                with self.assertRaises(media.DoubaoBusyError):
                    client.generate('image', 'fixture', {})
            finally:
                client._generation_lock.release()

    def test_startup_failure_releases_capacity_and_can_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory, 1))
            owner._apply_media_preference = lambda kind, value, options, **kwargs: value
            def bind_and_subscribe(client, kind, prompt, options):
                # 设备流在知道真实 sandbox 后才建立，启动失败要落在这条路径上。
                client._bind_tool_conversation('fixture')
                client._active_tool_runtime.dispatcher.resubscribe('sandbox-fixture')
                return {'urls': [], 'media_urls': [], 'errors': []}
            with patch.object(media.ToolLocalDispatcher, 'start', side_effect=media.DoubaoError('fixture startup failure')), \
                 patch.object(media.DoubaoClient, '_generate_via_protocol', bind_and_subscribe):
                with self.assertRaises(media.DoubaoError):
                    owner.generate('image', 'fixture', {})
            with patch.object(media.ToolLocalDispatcher, 'start'), patch.object(media.ToolLocalDispatcher, 'stop'), \
                 patch.object(media.DoubaoClient, '_generate_via_protocol', return_value={'urls': [], 'media_urls': [], 'errors': []}):
                owner.generate('image', 'fixture', {})

    def test_unscoped_prebind_workspace_command_keeps_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owner = media.DoubaoClient(config(root))
            dispatcher = media.ToolLocalDispatcher(owner)
            command = workspace('conv', root)
            parsed = json.loads(command['command']['input'])
            parsed['workspace'].pop('session_id')
            command['command']['input'] = json.dumps(parsed)
            event = ask('conv', 'sandbox-conv')
            dispatcher._handle_command(command)
            dispatcher._handle_tool_call(event)
            runtime = self.task(dispatcher, root, '')
            done, calls = threading.Event(), []
            def post(path, body):
                calls.append(path)
                if len(calls) == 2:
                    done.set()
                return {'code': 0}
            runtime.client._post_json = post
            runtime.client._active_conversation_id = 'conv'
            dispatcher.bind(runtime, 'conv')
            try:
                self.assertTrue(done.wait(5))
                self.assertTrue(calls[0].endswith('/upload_command_result'))
                self.assertTrue(calls[1].endswith('/upload_tool_call_result_v2'))
            finally:
                dispatcher.detach(runtime)
                runtime.stop()

    def test_real_device_sse_is_consumed_once_for_five_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owner = media.DoubaoClient(config(root))
            owner._apply_media_preference = lambda kind, value, options, **kwargs: value
            ready, release = threading.Event(), threading.Event()
            hold = threading.Event()
            lock, calls, jobs, uploads = threading.Lock(), [], [], []
            frames = []
            for i in range(5):
                conversation = 'conv-' + str(i)
                frames.extend([workspace(conversation, root), ask(conversation, 'sandbox-' + conversation)])
            raw = ''.join('id: ' + str(i) + '\ndata: ' + json.dumps(event) + '\n\n' for i, event in enumerate(frames)).encode()
            class Stream(io.BytesIO):
                headers = {'Content-Type': 'text/event-stream'}
                def __iter__(self):
                    # 注意不能 super().__iter__()：io.BytesIO 的 __iter__ 返回 self，
                    # 会直接递归爆栈（表现是流反复重连、一条事件都读不到）。
                    for line in self.getvalue().splitlines(keepends=True):
                        yield line
                    # 帧读完后挂住：真实流是长连接，不挂住 runtime 会立刻重连，
                    # _open 计数就变成 2+，本用例要断言的是“一条流”。
                    hold.wait(15)
            def open_stream(path, body, accept):
                calls.append((path, body))
                return Stream(raw)
            def post(path, body):
                with lock:
                    uploads.append(body)
                    if len(uploads) == 10:
                        ready.set()
                return {'code': 0}
            owner._open, owner._post_json = open_stream, post
            def protocol(client, kind, prompt, options):
                client._bind_tool_conversation(prompt)
                # 生产里设备流在链路揭示真实 sandbox 后才建立（resubscribe）；
                # 这里统一用同一个 sandbox，等价于五个会话共享一条设备流。
                client._active_tool_runtime.dispatcher.resubscribe('sandbox-shared')
                with lock:
                    jobs.append(client)
                if not release.wait(5):
                    raise AssertionError('SSE routing timed out')
                client._active_tool_runtime.raise_if_failed()
                return {'urls': [], 'media_urls': [], 'errors': []}
            with patch.object(media.DoubaoClient, '_generate_via_protocol', protocol), ThreadPoolExecutor(max_workers=5) as pool:
                futures = [pool.submit(owner.generate, 'image', 'conv-' + str(i), {}) for i in range(5)]
                try:
                    self.assertTrue(ready.wait(5))
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][1]['device_id'], 'device-fixture')
                finally:
                    release.set()
                    hold.set()
                for future in futures:
                    future.result(timeout=5)
            for i in range(5):
                self.assertEqual((root / '.sessions' / ('conv-' + str(i)) / 'prompt.txt').read_text(), 'conv-' + str(i))

    def test_http_capacity_five_successes_and_sixth_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = media.DoubaoClient(config(directory))
            owner.config.tool_local_enabled = False
            owner._apply_media_preference = lambda kind, value, options, **kwargs: value
            ready, release, lock = threading.Event(), threading.Event(), threading.Lock()
            running = []
            def protocol(client, kind, prompt, options):
                with lock:
                    running.append(prompt)
                    if len(running) == 5:
                        ready.set()
                if not release.wait(5):
                    raise AssertionError('HTTP overlap timed out')
                return {'status': 'succeeded', 'prompt': prompt, 'kind': kind}
            server = media.ThreadingHTTPServer(('127.0.0.1', 0), media.make_handler(owner, ''))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def request(index):
                kind = 'images' if index % 2 == 0 else 'videos'
                req = Request('http://127.0.0.1:' + str(server.server_port) + '/v1/' + kind + '/generations',
                    data=json.dumps({'prompt': 'http-' + str(index)}).encode(), headers={'Content-Type': 'application/json'})
                with urlopen(req, timeout=6) as response:
                    return json.load(response)
            try:
                with patch.object(media.DoubaoClient, '_generate_via_protocol', protocol), ThreadPoolExecutor(max_workers=5) as pool:
                    futures = [pool.submit(request, i) for i in range(5)]
                    try:
                        self.assertTrue(ready.wait(5))
                        with self.assertRaises(HTTPError) as failure:
                            request(6)
                        self.assertEqual(failure.exception.code, 409)
                        self.assertEqual(json.load(failure.exception)['type'], 'busy')
                    finally:
                        release.set()
                    self.assertEqual({future.result(timeout=5)['prompt'] for future in futures}, {'http-' + str(i) for i in range(5)})
                    self.assertEqual(request(7)['prompt'], 'http-7')
                    with urlopen('http://127.0.0.1:' + str(server.server_port) + '/health', timeout=5) as response:
                        self.assertEqual(json.load(response)['generation_concurrency'], 5)
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                thread.join(5)


    def test_concurrency_capacity_accepts_up_to_fifty(self):
        with tempfile.TemporaryDirectory() as directory:
            for capacity in (1, 5, 50):
                media.DoubaoClient(config(directory, capacity=capacity))
            for capacity in (-1, 0, 51):
                with self.assertRaisesRegex(media.DoubaoError, '1 to 50'):
                    media.DoubaoClient(config(directory, capacity=capacity))


if __name__ == '__main__':
    unittest.main()
