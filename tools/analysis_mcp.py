#!/usr/bin/env python3
"""Local MCP stdio adapter for the project's read-only metric catalog.

Run with ``venv/bin/python -B tools/analysis_mcp.py``. This deliberately loads
only the metric module and implements the 2025-06-18 stdio subset needed for
catalog discovery. It neither initializes the Flask app nor opens a database.
"""
import importlib.util
import json
from pathlib import Path
import sys
import time
from collections import deque

PROTOCOL_VERSION = '2025-06-18'
MAX_MESSAGE_BYTES = 65536
RATE_COUNT = 120
RATE_WINDOW_SECONDS = 10


def _load_catalog():
    path = Path(__file__).resolve().parents[1] / 'app' / 'services' / 'metrics.py'
    spec = importlib.util.spec_from_file_location('medicalman_mcp_metrics', path)
    if spec is None or spec.loader is None:
        raise RuntimeError('无法加载指标目录')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.metric_catalog


metric_catalog = _load_catalog()

TOOLS = [
    {
        'name': 'list_metrics',
        'description': '列出项目指标、单位和分组。指标口径需由业务方确认。',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
    },
    {
        'name': 'describe_metric',
        'description': '查询一个现有指标的定义、来源、单位、公式、分母和口径版本。',
        'inputSchema': {
            'type': 'object',
            'properties': {'metric': {'type': 'string', 'minLength': 1, 'maxLength': 64}},
            'required': ['metric'],
            'additionalProperties': False,
        },
        'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
    },
]


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _bad_constant(_):
    raise ValueError('invalid number')


def _error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def _result(request_id, result):
    return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def _tool_result(data):
    return {
        'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False, allow_nan=False)}],
        'structuredContent': data,
        'isError': False,
    }


class Server:
    def __init__(self):
        self.phase = 'new'
        self.calls = deque()

    def handle(self, message):
        if not isinstance(message, dict):
            return _error(None, -32600, 'Invalid Request')
        if message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
            return _error(None, -32600, 'Invalid Request')
        has_id = 'id' in message
        request_id = message.get('id')
        if has_id and (isinstance(request_id, bool) or not isinstance(request_id, (int, str))):
            return _error(None, -32600, 'Invalid Request')
        method = message['method']
        params = message.get('params', {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, 'Invalid params') if has_id else None

        if not has_id:
            if method == 'notifications/initialized' and self.phase == 'initializing':
                self.phase = 'ready'
            return None

        now = time.monotonic()
        while self.calls and self.calls[0] <= now - RATE_WINDOW_SECONDS:
            self.calls.popleft()
        if len(self.calls) >= RATE_COUNT:
            return _error(request_id, -32000, 'Request rate limit exceeded')
        self.calls.append(now)

        if method == 'initialize':
            if self.phase != 'new':
                return _error(request_id, -32600, 'Already initialized')
            if (not isinstance(params.get('protocolVersion'), str)
                    or not isinstance(params.get('capabilities'), dict)
                    or not isinstance(params.get('clientInfo'), dict)
                    or not isinstance(params['clientInfo'].get('name'), str)
                    or not isinstance(params['clientInfo'].get('version'), str)):
                return _error(request_id, -32602, 'Invalid params')
            self.phase = 'initializing'
            return _result(request_id, {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'medicalman-metric-catalog', 'version': '1.0.0'},
                'instructions': '指标定义来自本项目，业务方仍需确认统计口径。',
            })
        if method == 'ping':
            valid = not (set(params) - {'_meta'}) and ('_meta' not in params or isinstance(params['_meta'], dict))
            return _result(request_id, {}) if valid else _error(request_id, -32602, 'Invalid params')
        if self.phase != 'ready':
            return _error(request_id, -32002, 'Server not initialized')
        if method == 'tools/list':
            if set(params) - {'_meta'} or ('_meta' in params and not isinstance(params['_meta'], dict)):
                return _error(request_id, -32602, 'Invalid params')
            return _result(request_id, {'tools': TOOLS})
        if method != 'tools/call':
            return _error(request_id, -32601, 'Method not found')
        if set(params) - {'name', 'arguments', '_meta'} or not isinstance(params.get('name'), str):
            return _error(request_id, -32602, 'Invalid params')
        if '_meta' in params and not isinstance(params['_meta'], dict):
            return _error(request_id, -32602, 'Invalid params')
        name = params['name']
        args = params.get('arguments', {})
        if not isinstance(args, dict):
            return _error(request_id, -32602, 'Invalid params')
        catalog = metric_catalog()
        if name == 'list_metrics':
            if args:
                return _error(request_id, -32602, 'Invalid params')
            value = {'metrics': [{'key': key, 'label': item['label'], 'unit': item['unit'],
                                  'group': item['group']} for key, item in catalog.items()]}
        elif name == 'describe_metric':
            key = args.get('metric')
            if set(args) != {'metric'} or not isinstance(key, str) or not 1 <= len(key) <= 64:
                return _error(request_id, -32602, 'Invalid params')
            if key not in catalog:
                return _error(request_id, -32602, 'Unknown metric')
            value = {'key': key, **catalog[key]}
        else:
            return _error(request_id, -32602, 'Unknown tool')
        return _result(request_id, _tool_result(value))


def _write(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def main():
    server = Server()
    stream = sys.stdin.buffer
    while True:
        line = stream.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_MESSAGE_BYTES:
            while line and not line.endswith(b'\n'):
                line = stream.readline(MAX_MESSAGE_BYTES + 1)
            _write(_error(None, -32700, 'Message too large'))
            continue
        try:
            message = json.loads(line.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_bad_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            _write(_error(None, -32700, 'Parse error'))
            continue
        try:
            response = server.handle(message)
        except Exception:
            response = _error(message.get('id') if isinstance(message, dict) else None,
                              -32603, 'Internal error')
        if response is not None:
            _write(response)


if __name__ == '__main__':
    main()
