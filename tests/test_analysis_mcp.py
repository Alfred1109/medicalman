"""Black-box checks of the local stdio metric catalog adapter."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'tools' / 'analysis_mcp.py'
METRICS = ROOT / 'app' / 'services' / 'metrics.py'


def request(method, ident=None, params=None):
    message = {'jsonrpc': '2.0', 'method': method}
    if ident is not None:
        message['id'] = ident
    if params is not None:
        message['params'] = params
    return json.dumps(message, ensure_ascii=False).encode() + b'\n'


INIT = request('initialize', 1, {'protocolVersion': '2025-06-18', 'capabilities': {},
                                'clientInfo': {'name': 'test', 'version': '1'}})
READY = request('notifications/initialized')


class CatalogStdioTests(unittest.TestCase):
    def exchange(self, *messages):
        with TemporaryDirectory(prefix='mcp-catalog-test-') as cwd:
            proc = subprocess.run([sys.executable, '-B', str(SERVER)], input=b''.join(messages),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
                                  timeout=10, check=True)
            self.assertEqual(list(Path(cwd).iterdir()), [], 'server created files in working directory')
        self.assertEqual(proc.stderr, b'')
        return [json.loads(line) for line in proc.stdout.decode('utf-8').splitlines()]

    def test_real_process_catalog_matches_domain_owner(self):
        spec = importlib.util.spec_from_file_location('reference_metrics', METRICS)
        metrics = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(metrics)
        responses = self.exchange(INIT, READY, request('tools/list', 2),
            request('tools/call', 3, {'name': 'list_metrics', 'arguments': {}}),
            request('tools/call', 4, {'name': 'describe_metric', 'arguments': {'metric': 'performance'}}))
        self.assertEqual([row['id'] for row in responses], [1, 2, 3, 4])
        self.assertEqual(responses[0]['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(responses[0]['result']['capabilities'], {'tools': {'listChanged': False}})
        self.assertEqual({item['name'] for item in responses[1]['result']['tools']},
                         {'list_metrics', 'describe_metric'})
        data = responses[2]['result']['structuredContent']['metrics']
        self.assertEqual({item['key'] for item in data}, set(metrics.metric_catalog()))
        item = responses[3]['result']['structuredContent']
        self.assertEqual(item, {'key': 'performance', **metrics.metric_catalog()['performance']})
        self.assertEqual(json.loads(responses[3]['result']['content'][0]['text']), item)
        self.assertFalse(responses[3]['result']['isError'])
        self.assertIn('denominator', item)
        self.assertIn('version', item)

    def test_state_and_invalid_tool_arguments(self):
        responses = self.exchange(request('tools/list', 0), INIT, request('tools/list', 2), READY,
            request('tools/call', 3, {'name': 'execute_sql', 'arguments': {'sql': 'select 1'}}),
            request('tools/call', 4, {'name': 'list_metrics', 'arguments': {'extra': 1}}),
            request('tools/call', 5, {'name': 'describe_metric', 'arguments': {'metric': '../private'}}),
            request('tools/call', 6, {'name': 'describe_metric', 'arguments': {'metric': 'revenue', 'sql': 'select 1'}}),
            request('tools/call', 7, {'name': 'describe_metric', 'arguments': {'metric': 'revenue'}}),
            request('resources/list', 8))
        self.assertEqual([r['id'] for r in responses], list(range(9)))
        self.assertEqual(responses[0]['error']['code'], -32002)
        self.assertEqual(responses[2]['error']['code'], -32002)
        for index in (3, 4, 5, 6):
            self.assertEqual(responses[index]['error']['code'], -32602)
        self.assertEqual(responses[7]['result']['structuredContent']['key'], 'revenue')
        self.assertEqual(responses[8]['error']['code'], -32601)

    def test_malformed_messages_and_size_limit_do_not_break_next_request(self):
        oversized = b' ' * 65537 + b'\n'
        responses = self.exchange(b'not-json\n',
            b'{"jsonrpc":"2.0","id":1,"id":2,"method":"initialize"}\n',
            oversized, INIT, READY, request('ping', 2))
        self.assertEqual([r['error']['code'] for r in responses[:3]], [-32700] * 3)
        self.assertEqual(responses[3]['id'], 1)
        self.assertEqual(responses[4], {'jsonrpc': '2.0', 'id': 2, 'result': {}})

    def test_version_negotiation_does_not_claim_unsupported_client_version(self):
        init = request('initialize', 'v', {'protocolVersion': '9999-01-01', 'capabilities': {},
                                           'clientInfo': {'name': 'test', 'version': '1'}})
        response = self.exchange(init)[0]
        self.assertEqual(response['result']['protocolVersion'], '2025-06-18')


if __name__ == '__main__':
    unittest.main()
