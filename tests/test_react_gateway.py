"""模型接口的边界、取消与限时测试，完全使用内存 HTTP 传输。"""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

import httpx

from app.services import react_gateway
from app.services.analysis_runtime import AnalysisRuntime
from app.services.react_gateway import DecisionError, choose_action


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.actions = {'breakdown:revenue': '比较收入的科室构成', 'finish': '结束调查'}
        self.state = {'question': '收入为什么减少', 'observations': [{'current': 100, 'prior': 200}]}

    def call(self, handler, *, model='test-model:latest', state=None, actions=None,
             seconds=3, cancelled=lambda: False):
        # 保留真正的 AsyncClient，替换传输层，确保不访问任何真实服务。
        client_class = httpx.AsyncClient
        def local_client(*args, **kwargs):
            self.assertFalse(kwargs.get('trust_env'))
            self.assertFalse(kwargs.get('follow_redirects'))
            self.assertEqual(kwargs.get('base_url'), 'http://127.0.0.1:11434')
            return client_class(*args, transport=httpx.MockTransport(handler), **kwargs)
        with patch('app.services.react_gateway.httpx.AsyncClient', side_effect=local_client):
            return choose_action(model, state if state is not None else self.state,
                                 actions if actions is not None else self.actions,
                                 time.monotonic() + seconds, cancelled)

    def mock_handler(self, content, *, metadata=None, message_extra=None):
        async def handler(request):
            self.assertEqual(request.url.host, '127.0.0.1')
            self.assertEqual(request.url.port, 11434)
            self.assertNotIn('authorization', request.headers)
            payload = json.loads(request.content)
            if request.url.path == '/api/show':
                return httpx.Response(200, json=metadata if metadata is not None else {'details': {}})
            self.assertEqual(request.url.path, '/api/chat')
            self.assertEqual(payload['format']['properties']['action']['enum'], list(self.actions))
            self.assertFalse(payload['think'])
            self.assertFalse(payload['stream'])
            self.assertEqual(json.loads(payload['messages'][1]['content'])['state'], self.state)
            return httpx.Response(200, json={'message': {'content': content, **(message_extra or {})}})
        return handler

    def test_valid_decision_passes_only_offered_action(self):
        self.assertEqual(self.call(self.mock_handler('{"action":"breakdown:revenue"}')),
                         'breakdown:revenue')

    def test_stages_use_local_precedence_and_report_usage_without_input_text(self):
        self.assertEqual(react_gateway.model_name({}), 'qwen4:35b-a3b-fast')
        config = dict(ANALYSIS_OLLAMA_MODEL='shared', ANALYSIS_REACT_ENABLED=True,
                      ANALYSIS_ASSIST_ENABLED=True, ANALYSIS_REACT_ROUNDS=3, ANALYSIS_REACT_SECONDS=10)
        self.assertEqual(react_gateway.model_name(config), 'shared')
        config['ANALYSIS_REACT_MODEL'] = 'explicit'
        runtime = AnalysisRuntime(config, 'auto', None, None)
        self.assertEqual(runtime.model, 'explicit')
        client_type = httpx.AsyncClient

        async def handle(request):
            if request.url.path == '/api/show':
                return httpx.Response(200, json={'details': {}})
            return httpx.Response(200, json={'message': {'content': '{"action":"finish"}'},
                                             'prompt_eval_count': 12, 'eval_count': 3})

        def local(*args, **kwargs):
            return client_type(*args, transport=httpx.MockTransport(handle), **kwargs)
        with patch.object(httpx, 'AsyncClient', side_effect=local):
            self.assertEqual(runtime.call('决策', choose_action, self.state, self.actions), 'finish')
        summary = runtime.summary()
        self.assertEqual((summary['model_calls'], summary['input_tokens'], summary['output_tokens']), (1, 12, 3))
        self.assertNotIn(self.state['question'], str(summary))
        self.assertIsNone(react_gateway.usage.get())

    def test_planning_and_synthesis_do_not_accept_fabricated_content(self):
        for reply in ({'parts':['内科收入', '儿科门诊量']}, {'parts':['内科收入', '外科门诊量'], 'other':1}):
            with patch.object(react_gateway, '_request', return_value=reply), self.assertRaises(DecisionError):
                react_gateway.split_question('local', '内科收入与外科门诊量', time.monotonic()+5, lambda: False)
        for ids in (['fake'], [], ['a', 'a']):
            with patch.object(react_gateway, '_request', return_value={'ids':ids}), self.assertRaises(DecisionError):
                react_gateway.prioritize('local', {}, ['a', 'b'], time.monotonic()+5, lambda: False)

    def test_unoffered_extra_duplicate_and_free_text_are_rejected(self):
        for content in ('{"action":"unknown"}', '{"action":"finish","sql":"drop"}',
                        '{"action":"finish","action":"breakdown:revenue"}',
                        '说明一下 {"action":"finish"}', 'null', '{}'):
            with self.subTest(content=content), self.assertRaises(DecisionError) as failure:
                self.call(self.mock_handler(content))
            self.assertEqual(failure.exception.code, 'invalid')

    def test_hidden_reasoning_or_tool_calls_are_rejected(self):
        for extra in ({'thinking': '内部文本'}, {'tool_calls': [{'function': 'unknown'}]}):
            with self.subTest(extra=extra), self.assertRaises(DecisionError) as failure:
                self.call(self.mock_handler('{"action":"finish"}', message_extra=extra))
            self.assertEqual(failure.exception.code, 'invalid')

    def test_remote_model_and_metadata_do_not_reach_chat(self):
        async def forbid(request):
            self.assertEqual(request.url.path, '/api/show')
            return httpx.Response(200, json={'details': {}, 'remote_host': 'https://example.invalid'})
        with self.assertRaises(DecisionError) as failure:
            self.call(forbid)
        self.assertEqual(failure.exception.code, 'unavailable')
        with self.assertRaises(DecisionError) as failure:
            self.call(forbid, model='model:cloud')
        self.assertEqual(failure.exception.code, 'unavailable')

    def test_http_failure_is_sanitized(self):
        async def handler(request):
            raise httpx.ConnectError('private-detail', request=request)
        with self.assertRaises(DecisionError) as failure:
            self.call(handler)
        self.assertEqual(failure.exception.code, 'unavailable')
        self.assertNotIn('private-detail', str(failure.exception))

    def test_timeout_cancels_in_flight_request(self):
        finished = []
        async def handler(request):
            if request.url.path == '/api/show':
                return httpx.Response(200, json={'details': {}})
            try:
                await asyncio.sleep(10)
            finally:
                finished.append(True)
        start = time.monotonic()
        with self.assertRaises(DecisionError) as failure:
            self.call(handler, seconds=0.15)
        self.assertEqual(failure.exception.code, 'timeout')
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(finished, [True])

    def test_stop_cancels_in_flight_request(self):
        finished = []
        async def handler(request):
            if request.url.path == '/api/show':
                return httpx.Response(200, json={'details': {}})
            try:
                await asyncio.sleep(10)
            finally:
                finished.append(True)
        start = time.monotonic()
        with self.assertRaises(DecisionError) as failure:
            self.call(handler, cancelled=lambda: time.monotonic() - start > 0.1)
        self.assertEqual(failure.exception.code, 'cancelled')
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(finished, [True])

    def test_invalid_deadline_and_non_json_state_fail_before_request(self):
        for state, deadline in (({'bad': float('nan')}, time.monotonic() + 1),
                                ({}, float('nan')), ({}, float('inf'))):
            with self.subTest(state=state, deadline=deadline), self.assertRaises(DecisionError) as failure:
                choose_action('local:latest', state, self.actions, deadline, lambda: False)
            self.assertEqual(failure.exception.code, 'invalid')


if __name__ == '__main__':
    unittest.main()
