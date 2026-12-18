import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
source=Path(os.environ.get('MEDIA_SOURCE',str(ROOT/'src/doubao_media_proxy.py')))
sys.path.insert(0,str(source.parent))
spec=importlib.util.spec_from_file_location('delivery_completion',source)
media=importlib.util.module_from_spec(spec);sys.modules[spec.name]=media;spec.loader.exec_module(media)

def blank():
    return dict(urls=[],media_urls=[],video_urls=[],media_ids=[],texts=[],errors=[])

class DeliveredMedia(unittest.TestCase):
    def client(self,chain,heartbeat=None):
        client=object.__new__(media.DoubaoClient)
        client.config=SimpleNamespace(timeout=2,tool_device_id='fixture')
        client._active_tool_runtime=None
        client._pull_chain=Mock(return_value=chain)
        client._post_json=Mock(return_value=heartbeat or {'tasks':[]})
        return client

    def run_agent(self,client,result,kind='video'):
        clock=iter([0,0.1,1,3])
        with patch.object(media.time,'sleep'),patch.object(media.time,'monotonic',side_effect=lambda:next(clock)):
            return client._run_general_agent('conversation',confirmation_conversation_id='conversation',confirmation_result=result,generation_kind=kind)

    def test_existing_video_does_not_wait_for_heartbeat_or_start_another_job(self):
        r=blank();r['video_urls']=['https://example.test/generated.mp4']
        c=self.client({})
        self.assertEqual(self.run_agent(c,r)['status'],'media_ready')
        c._post_json.assert_not_called()

    def test_delivered_video_completes_when_heartbeat_has_no_task(self):
        c=self.client({'messages':[{'user_type':2,'content_block':[{'creation':{'video':{'vid':'fixture-video','video_url':'https://example.test/result.mp4'}}}]}]})
        self.assertEqual(self.run_agent(c,blank())['status'],'media_ready')
        self.assertEqual(c._post_json.call_count,1)

    def test_delivered_image_completes_while_heartbeat_is_processing(self):
        c=self.client({'messages':[{'user_type':2,'content_block':[{'creation':{'image':{'key':'fixture-image','image_ori_raw':{'url':'https://example.test/result.png'}}}}]}]}, {'tasks':[{'task_id':'conversation','status':media.GENERAL_TASK_PROCESSING}]})
        self.assertEqual(self.run_agent(c,blank(),'image')['status'],'media_ready')

    def test_user_reference_is_not_a_generated_video(self):
        c=self.client({'messages':[{'user_type':1,'content_block':[{'creation':{'video':{'vid':'reference','video_url':'https://example.test/reference.mp4'}}}]}]})
        with self.assertRaises(media.DoubaoTimeoutError):self.run_agent(c,blank())

    def test_poster_alone_does_not_complete_video(self):
        c=self.client({'messages':[{'user_type':2,'content_block':[{'content':{'poster_url':'https://example.test/poster.jpg'}}]}]})
        with self.assertRaises(media.DoubaoTimeoutError):self.run_agent(c,blank())


class RefusalText(unittest.TestCase):
    """端侧拒绝生成的纯文本回复是终态：不产出 task/media，不能空转到超时。"""

    REFUSAL = ('很抱歉，我目前无法直接读取你消息里附带的视频附件，'
               '不能基于这个原视频做向后延长续写生成。')

    def client(self,chain,heartbeat=None):
        client=object.__new__(media.DoubaoClient)
        client.config=SimpleNamespace(timeout=2,tool_device_id='fixture')
        client._active_tool_runtime=None
        client._pull_chain=Mock(return_value=chain)
        client._post_json=Mock(return_value=heartbeat or {'tasks':[]})
        return client

    def run_agent(self,client,result,kind='video'):
        clock=iter([0,0.1,1,3])
        with patch.object(media.time,'sleep'),patch.object(media.time,'monotonic',side_effect=lambda:next(clock)):
            return client._run_general_agent('conversation',confirmation_conversation_id='conversation',confirmation_result=result,generation_kind=kind)

    def test_refusal_text_is_recognised(self):
        self.assertTrue(media._is_media_refusal(self.REFUSAL))
        self.assertTrue(media._is_media_refusal('视频生成失败，请稍后重试。'))
        self.assertTrue(media._is_media_refusal("I'm sorry, but I can't read the attached video."))
        self.assertFalse(media._is_media_refusal('已为你生成视频，正在处理中。'))
        self.assertFalse(media._is_media_refusal('以上是生成前确认信息，是否按以上信息生成？'))
        # 自查失败后继续生成属于正常流程，不能当终态。
        self.assertFalse(media._is_media_refusal('参考视频无法下载，我将按你的描述继续生成。'))

    def test_negated_failure_is_not_refusal(self):
        # 「生成成功，无失败」是最常见的成功收尾，不能被「生成…失败」误判。
        self.assertFalse(media._is_media_refusal('生成成功，无失败或阻塞；无字幕、无拼接、无水印。'))
        self.assertFalse(media._is_media_refusal('生成没有失败，成片短链已回传。'))
        self.assertFalse(media._is_media_refusal('任务未出错，已交付。'))
        self.assertFalse(media._is_media_refusal('请求0失败。'))
        # 真正的失败仍要命中。
        self.assertTrue(media._is_media_refusal('生成过程中失败了，请重试。'))
        self.assertTrue(media._is_media_refusal('任务失败。'))

    def test_offer_to_optimize_prompt_is_refusal(self):
        # 端侧不出片、改问「要不要我帮你改提示词」：同样没有 media/task，属终态。
        self.assertTrue(media._is_media_refusal('好的，先不生成。需要我继续帮你优化这个提示词吗？'))
        self.assertTrue(media._is_media_refusal('要不要我继续帮你调整这段提示词？'))

    def test_narrative_abort_without_capability_words_is_refusal(self):
        # 线上 cgt-dbw-d4d0b06d… 首跳原文：全句没有「无法/不支持」，靠叙事宣布失败，
        # 旧特征一条都不命中，于是等满 593 次链路轮询（1465s）才报 504。
        text=('这次生成没有完成：工具在执行过程中被素材合规校验拦截，'
              '返回的结果是参考图片里含有不符合规定的人脸，因此没有产出视频，'
              '我也没有自行重试或改动任何参数。\n\n需要你先完成一步设置即可继续：'
              '进入设置入口 → 打开素材合规承诺后就可生成视频')
        self.assertTrue(media._is_media_refusal(text))
        self.assertTrue(media._is_media_refusal('本次生成未能完成，请调整提示词后重试。'))
        self.assertTrue(media._is_media_refusal('参考图被内容审核拦截，因此没有产出视频。'))
        self.assertTrue(media._is_media_refusal('这轮没有生成出成片，我也没有自行重试。'))

    def test_account_setup_missing_is_failover_signal(self):
        # 「打开素材合规承诺后才能生成」是账号侧开关没开：换号能出片，
        # 必须带 code=account_not_configured（可换号 + 账号降权），不是 400 判死。
        text=('这次生成没有完成：工具在执行过程中被素材合规校验拦截，'
              '返回的结果是参考图片里含有不符合规定的人脸，因此没有产出视频。\n\n'
              '需要你先完成一步设置即可继续：进入设置入口 → 点击内容生成与产物设置 → '
              '打开素材合规承诺后就可生成视频')
        r=blank();r['stream_text']=text
        with self.assertRaises(media.DoubaoUpstreamError) as ctx:
            self.client({})._raise_on_media_refusal(r)
        self.assertEqual(ctx.exception.code,'account_not_configured')
        self.assertIn('素材合规承诺',str(ctx.exception))
        self.assertEqual(ctx.exception.text,text)

    def test_progress_note_is_not_treated_as_abort(self):
        # 「没完成 + 还在渲染」是进度播报，不是终态；提前换号会白丢一次生成。
        self.assertFalse(media._is_media_refusal('这次生成没有完成，目前还在渲染中，请稍候。'))
        self.assertFalse(media._is_media_refusal('本次生成没有完成，进度 45%，请耐心等待。'))
        self.assertFalse(media._is_media_refusal('画面渲染完成 45%，请稍候。'))

    def test_refusal_error_carries_full_text_for_failure_record(self):
        reply=('好的，已按参数配置：\n现在开始生成视频，请稍候。\n\n'
               '提示：我当前环境暂不支持直接调用 seedance_2.5 执行视频渲染，'
               '可直接复制下面这段正式生成提示词提交：\n\n海浪拍打礁石，5秒\n\n'
               '需要我继续帮你优化这个提示词吗？')
        r=blank();r['stream_text']=reply
        c=self.client({})
        with self.assertRaises(media.DoubaoMediaRefusalError) as ctx:self.run_agent(c,r)
        # 失败任务记录要整段正文，而不是命中的那一句。
        self.assertEqual(ctx.exception.text,reply)
        self.assertIn('不支持',ctx.exception.snippet)
        self.assertIn('不支持',str(ctx.exception))

    def test_delivered_media_never_raises_on_trailing_offer(self):
        # 成片后助手顺手补一句「需要我继续帮你优化提示词吗」不能判成拒绝。
        r=blank();r['video_urls']=['https://example.test/ok.mp4']
        r['stream_text']='视频已生成完毕。需要我继续帮你优化这个提示词吗？'
        self.client({})._raise_on_media_refusal(r)  # 不抛错即通过

    def test_latest_assistant_text_reads_chain_reply(self):
        chain={'messages':[{'user_type':1,'content_block':[{'content':{'text_block':{'text':'生成一段视频'}}}]},
                           {'user_type':2,'content_block':[{'content':{'text_block':{'text':self.REFUSAL}}}]}]}
        self.assertEqual(media._latest_assistant_text(chain),self.REFUSAL)

    def test_null_text_block_does_not_break_assistant_text(self):
        # 终态消息落盘瞬间 text_block 可能是 null，链式 .get 会把整条请求炸成 500。
        chain={'messages':[{'user_type':2,'content_block':[
            {'content':{'text_block':None,'pc_event_block':'{}'}},
            {'content':{'text_block':{'text':self.REFUSAL}}}]}]}
        self.assertEqual(media._latest_assistant_text(chain),self.REFUSAL)
        r=blank()
        with self.assertRaises(media.DoubaoMediaRefusalError):
            self.client(chain)._raise_on_media_refusal(r,chain)

    def test_refusal_in_chain_fails_without_heartbeat_poll(self):
        chain={'messages':[{'user_type':2,'content_block':[{'content':{'text_block':{'text':self.REFUSAL}}}]}]}
        c=self.client(chain)
        with self.assertRaises(media.DoubaoError) as ctx:self.run_agent(c,blank())
        self.assertNotIsInstance(ctx.exception,media.DoubaoTimeoutError)
        self.assertIn('declined',str(ctx.exception))
        # 首轮心跳后拉到链路即失败，不再继续轮询。
        self.assertLessEqual(c._post_json.call_count,1)

    def test_refusal_in_stream_texts_fails_fast(self):
        r=blank();r['texts']=[self.REFUSAL]
        c=self.client({})
        with self.assertRaises(media.DoubaoError) as ctx:self.run_agent(c,r)
        self.assertNotIsInstance(ctx.exception,media.DoubaoTimeoutError)

    def test_refusal_split_across_stream_fragments_fails_fast(self):
        # 生产上 texts 是增量分片，单条只有几个字；拼不回整句就永远判不出来。
        r=blank();r['texts']=[self.REFUSAL[i:i+3] for i in range(0,len(self.REFUSAL),3)]
        c=self.client({})
        with self.assertRaises(media.DoubaoError) as ctx:self.run_agent(c,r)
        self.assertNotIsInstance(ctx.exception,media.DoubaoTimeoutError)

    def test_refusal_inside_long_reply_with_trailing_offer_fails_fast(self):
        # 线上原样：先报参数、再夹一句「暂不支持」，末尾还给一句「需要我继续优化吗？」
        reply=('好的，已按参数配置：\n✅ 模型：seedance_2.5\n\n现在开始生成视频，请稍候。\n\n'
               '提示：我当前环境暂不支持直接调用 seedance_2.5 执行视频渲染，'
               '如果你是在支持该模型的创作平台，可直接复制下面这段正式生成提示词提交：\n\n'
               '海浪拍打礁石，电影感，480p，5秒\n\n需要我继续帮你优化这个提示词吗？')
        r=blank();r['stream_text']=reply
        c=self.client({})
        with self.assertRaises(media.DoubaoError) as ctx:self.run_agent(c,r)
        self.assertNotIsInstance(ctx.exception,media.DoubaoTimeoutError)
        self.assertIn('不支持',str(ctx.exception))

    def test_stream_text_prompt_echo_is_not_treated_as_refusal(self):
        prompt='生成一个视频，如果无法生成请直接说抱歉'
        r=blank();r['stream_text']=prompt
        c=self.client({})
        c._generation_prompt=prompt
        with self.assertRaises(media.DoubaoTimeoutError):self.run_agent(c,r)

    def test_previous_turn_text_outside_window_does_not_trigger(self):
        # 上一轮正文留在缓冲里也不算本轮被拒：窗口只看尾部。
        r=blank();r['stream_text']=self.REFUSAL+('已按默认参数排好队，正在生成。'*200)
        c=self.client({})
        with self.assertRaises(media.DoubaoTimeoutError):self.run_agent(c,r)

    def test_prompt_echo_is_not_treated_as_refusal(self):
        prompt='生成一个视频，如果生成失败请告诉我'
        r=blank();r['texts']=[prompt]
        c=self.client({})
        c._generation_prompt=prompt
        with self.assertRaises(media.DoubaoTimeoutError):self.run_agent(c,r)

    def test_confirmation_question_still_answers_instead_of_failing(self):
        chain={'messages':[{'conversation_id':'conversation','section_id':'section','index_in_conv':'2','user_type':2,
            'content_block':[{'content':{'text_block':{'text':'以上是生成前确认信息，是否按以上信息生成？'}}}]}]}
        c=self.client(chain)
        self.assertEqual(self.run_agent(c,blank())['status'],'confirmation_requested')


class ProseVideoLink(unittest.TestCase):
    """工具只把成片写成无扩展名短链塞进正文：按 Content-Type 探测归类。"""

    def client(self):
        return object.__new__(media.DoubaoClient)

    def response(self,content_type,url='https://v26-vdl.doubaocdn.com/x'):
        class FakeResponse:
            headers={'Content-Type':content_type}
            def geturl(self):return url
            def __enter__(self):return self
            def __exit__(self,*args):return False
        return FakeResponse()

    def test_short_link_in_assistant_text_is_classified(self):
        r=blank();r['texts']=['任务结果：SUCCEEDED\n视频引用：https://aka.doubaocdn.com/s/0wGGxl3O2b']
        with patch.object(media,'urlopen',return_value=self.response('video/mp4')):
            self.assertTrue(self.client()._resolve_video_media(r))
        self.assertEqual(r['video_urls'],['https://aka.doubaocdn.com/s/0wGGxl3O2b'])
        self.assertEqual(r['media_urls'],['https://aka.doubaocdn.com/s/0wGGxl3O2b'])

    def test_short_link_in_stream_text_is_classified(self):
        r=blank();r['stream_text']='已生成：https://aka.doubaocdn.com/s/abc123'
        with patch.object(media,'urlopen',return_value=self.response('video/mp4')):
            self.assertTrue(self.client()._resolve_video_media(r))
        self.assertEqual(r['video_urls'],['https://aka.doubaocdn.com/s/abc123'])

    def test_non_video_content_type_is_ignored(self):
        r=blank();r['texts']=['参考图 https://aka.doubaocdn.com/s/cover']
        with patch.object(media,'urlopen',return_value=self.response('image/png')):
            self.assertFalse(self.client()._resolve_video_media(r))
        self.assertEqual(r['video_urls'],[])

    def test_foreign_hosts_are_not_probed(self):
        r=blank();r['texts']=['见 https://example.test/clip']
        with patch.object(media,'urlopen') as urlopen_mock:
            self.assertFalse(self.client()._resolve_video_media(r))
        urlopen_mock.assert_not_called()

    def test_failed_probe_is_not_repeated_on_every_poll(self):
        r=blank();r['texts']=['https://aka.doubaocdn.com/s/abc123']
        c=self.client()
        with patch.object(media,'urlopen',return_value=self.response('text/html')) as urlopen_mock:
            self.assertFalse(c._resolve_video_media(r))
            self.assertFalse(c._resolve_video_media(r))
        self.assertEqual(urlopen_mock.call_count,1)


class StreamTextBuffer(unittest.TestCase):
    """chat 流的答案正文是增量碎片，SSE 消费要拼回整段供拒绝判定。"""

    REPLY = ('好的，已按参数配置：\n现在开始生成视频，请稍候。\n\n'
             '提示：我当前环境暂不支持直接调用 seedance_2.5 执行视频渲染，'
             '可直接复制下面这段正式生成提示词提交：\n\n海浪拍打礁石，5秒\n\n'
             '需要我继续帮你优化这个提示词吗？')

    def sse(self, deltas):
        lines=[]
        for index,text in enumerate(deltas):
            envelope={'event_type':2001,'event_id':str(index+1),'event_data':{'patch_op':[
                {'patch_object':1,'patch_type':1,'patch_value':{'content_block':[
                    {'block_type':10000,'block_id':'b1','content':{'text_block':{'text':text}}}]}}]}}
            lines+=['id: %d'%(index+1),'event: STREAM_CHUNK','data: '+json.dumps(envelope,ensure_ascii=False),'']
        return lines

    def test_deltas_are_reassembled_into_readable_text(self):
        pieces=[self.REPLY[i:i+2] for i in range(0,len(self.REPLY),2)]
        result=media.consume_sse(self.sse(pieces))
        self.assertEqual(result['stream_text'],self.REPLY)
        self.assertTrue(media._is_media_refusal(result['stream_text'][-1600:]))

    def test_continuation_appends_to_existing_text(self):
        head=media.consume_sse(self.sse(['很抱歉，我目前','无法直接读取']))
        tail=media.consume_sse(self.sse(['你附带的视频附件。']))
        media._merge_result(head,tail)
        self.assertEqual(head['stream_text'],'很抱歉，我目前无法直接读取你附带的视频附件。')
        self.assertTrue(media._is_media_refusal(head['stream_text']))

    def test_replayed_boundary_event_is_not_duplicated(self):
        head=media.consume_sse(self.sse(['很抱歉，我目前无法直接读取你','附带的视频附件，不能基于']))
        tail=media.consume_sse(self.sse(['附带的视频附件，不能基于','这个原视频延长。']))
        media._merge_result(head,tail)
        self.assertEqual(head['stream_text'],'很抱歉，我目前无法直接读取你附带的视频附件，不能基于这个原视频延长。')

    def test_user_prompt_echo_is_not_collected_as_answer_text(self):
        envelope={'event_type':1,'event_data':{'message':{'user_type':1,'content':json.dumps(
            [{'block_type':10000,'content':{'text_block':{'text':'生成失败就告诉我'}}}],ensure_ascii=False)}}}
        result=media.consume_sse(['event: FULL_MSG_NOTIFY','data: '+json.dumps(envelope,ensure_ascii=False),''])
        self.assertEqual(result['stream_text'],'')


class RefusalHttpBody(unittest.TestCase):
    """拒绝要回 400 + code=media_refusal + 完整正文，网关据此写失败任务记录。"""

    REFUSAL=('提示：我当前环境暂不支持直接调用 seedance_2.5 执行视频渲染，'
             '可直接复制下面这段正式生成提示词提交：\n\n海浪拍打礁石，5秒\n\n'
             '需要我继续帮你优化这个提示词吗？')

    @classmethod
    def setUpClass(cls):
        refusal=cls.REFUSAL

        class RefusingClient:
            transport='http'
            config=SimpleNamespace(generation_concurrency=1,generation_mode='protocol')
            def generate(self,kind,prompt,options):
                raise media.DoubaoMediaRefusalError(
                    'Doubao Work declined the media request: 暂不支持',
                    text=refusal,snippet='我当前环境暂不支持直接调用 seedance_2.5 执行')

        cls.server=ThreadingHTTPServer(('127.0.0.1',0),media.make_handler(RefusingClient(),'fixture-token'))
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()
        cls.base='http://127.0.0.1:%d'%cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close();cls.thread.join(timeout=5)

    def test_video_refusal_returns_400_with_full_text(self):
        request=urllib.request.Request(
            self.base+'/v1/videos/generations',
            data=json.dumps({'prompt':'海浪拍打礁石','model':'seedance_2.5','duration':5}).encode('utf-8'),
            headers={'Content-Type':'application/json','Authorization':'Bearer fixture-token'},
            method='POST')
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request,timeout=10)
        self.assertEqual(raised.exception.code,400)
        payload=json.loads(raised.exception.read().decode('utf-8'))
        # 媒体路由用扁平错误体：网关从这里取 code 与整段拒绝正文。
        self.assertEqual(payload['code'],'media_refusal')
        self.assertEqual(payload['type'],'invalid_request_error')
        self.assertEqual(payload['refusal_text'],self.REFUSAL)
        self.assertIn('declined',payload['error'])


class FinishedTaskWithoutMedia(unittest.TestCase):
    """心跳已 FINISH 但链路没有产物：FINISH 不是终态，轮询到预算为止。

    2026-11-20 实测：主 agent 宣告「已委派子智能体执行」之后，到成片到达之间
    176 秒页面零事件。FINISH 只表示这一轮说完了，因此不再按固定宽限判死；
    唯一的时间上限是总预算。明确失败由语义判定（intent=failed）产生，不在这里。
    """

    def client(self):
        client=object.__new__(media.DoubaoClient)
        client.config=SimpleNamespace(timeout=600,tool_device_id='fixture')
        client._active_tool_runtime=None
        client._pull_chain=Mock(return_value={'messages':[]})
        return client

    def runtime_with_activity(self, *, task=0.0, dispatcher=0.0):
        return SimpleNamespace(
            last_agent_activity=task,
            dispatcher=SimpleNamespace(last_agent_activity=dispatcher),
            raise_if_failed=Mock(),
            downloads_for=Mock(return_value=[]),
        )

    def test_finished_long_ago_keeps_polling_until_deadline(self):
        # FINISH 早于 1 小时也不再判死：子 agent 可能仍在渲染。
        import time as _time
        c=self.client();c.config.timeout=0.01
        with patch.object(media.time,'sleep'):
            with self.assertRaises(media.DoubaoTimeoutError):
                c._merge_chain_media('conv',blank(),'video',
                                     agent_finished_at=_time.monotonic()-3600)
        self.assertGreater(c._pull_chain.call_count,1)

    def test_cloud_environment_also_polls_until_deadline(self):
        # 云端 FINISH 也不再是权威终态：实测会在 FINISH 之后才出片。
        import time as _time
        c=self.client();c.config.timeout=0.01
        c.record_execution_environment('cloud')
        with patch.object(media.time,'sleep'):
            with self.assertRaises(media.DoubaoTimeoutError):
                c._merge_chain_media('conv',blank(),'video',
                                     agent_finished_at=_time.monotonic()-3600)
        self.assertGreater(c._pull_chain.call_count,1)

    def test_local_environment_also_polls_until_deadline(self):
        import time as _time
        c=self.client();c.config.timeout=0.01
        c.record_execution_environment('local')
        with patch.object(media.time,'sleep'):
            with self.assertRaises(media.DoubaoTimeoutError):
                c._merge_chain_media('conv',blank(),'video',
                                     agent_finished_at=_time.monotonic()-3600)
        self.assertGreater(c._pull_chain.call_count,1)

    def test_activity_signals_do_not_change_outcome(self):
        # runtime / dispatcher 的活动信号不再参与判定：有无都轮询到 deadline。
        import time as _time
        now=_time.monotonic()
        for task,dispatcher in ((0.0,0.0),(now,now),(now-3600,now-1800)):
            with self.subTest(task=task,disp=dispatcher):
                c=self.client();c.config.timeout=0.01
                c._active_tool_runtime=self.runtime_with_activity(
                    task=task,dispatcher=dispatcher)
                with patch.object(media.time,'sleep'):
                    with self.assertRaises(media.DoubaoTimeoutError):
                        c._merge_chain_media('conv',blank(),'video',
                                             agent_finished_at=now-3600)
                self.assertGreater(c._pull_chain.call_count,1)

    def test_delivered_media_returns_without_waiting_finish(self):
        # 出片优先：链路一出现成片就返回，与 FINISH 无关。
        c=object.__new__(media.DoubaoClient)
        c.config=SimpleNamespace(timeout=60,tool_device_id='fixture')
        c._active_tool_runtime=None
        c._pull_chain=Mock(return_value={'messages':[]})
        c._video_ready=Mock(return_value=True)
        out=c._merge_chain_media('conv',blank(),'video',agent_finished_at=1.0)
        self.assertEqual(c._pull_chain.call_count,1)
        self.assertIsInstance(out,dict)

if __name__=='__main__':unittest.main(verbosity=2)
