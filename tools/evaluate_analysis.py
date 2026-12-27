"""用固定合成数据从问答入口复验本机模型。仅请求本机 Ollama。"""
import argparse
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]


def check_model():
    from flask.config import Config
    from app.services import react_gateway
    config = Config(str(ROOT))
    config.from_prefixed_env()
    model = react_gateway.model_name(config)
    started = time.monotonic()
    try:
        react_gateway.choose_action(model, {'question': '检查本机结构化输出，无业务数据。'},
                                    {'finish': '结束检查'}, started + 90, lambda: False)
        status = 'ok'
    except react_gateway.DecisionError as exc:
        status = exc.code
    print(json.dumps(dict(model=model, status=status, elapsed=round(time.monotonic()-started, 2))))
    return 0 if status == 'ok' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-model', action='store_true', help='仅检查模型是否支持本机结构化决策')
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    with TemporaryDirectory(prefix='analysis-eval-') as work:
        original = Path.cwd()
        os.chdir(work)
        try:
            with redirect_stdout(sys.stderr):
                from app.config import base
            base.SESSION_FILE_DIR = work + '/sessions'
            if args.check_model:
                return check_model()
            from test_analysis_react import InvestigationTests
            from app.services.react_gateway import model_name
            with redirect_stdout(sys.stderr):
                InvestigationTests.setUpClass()
            try:
                case = InvestigationTests()
                case.client = case.login(1)
                case.app.config.update(ANALYSIS_ASSIST_ENABLED=True)
                print(json.dumps({'model': model_name(case.app.config), 'synthetic': True}), flush=True)
                passed = True
                for q, amount, values, mode in [
                    (case.question, 400, {'revenue': 600}, 'model'),
                    (case.question, 1200, {'revenue': 1400}, 'model'),
                    ('2026年11月内科收入和外科门诊量分别是多少', 400, {'revenue': 400, 'outpatient': 1}, 'paired'),
                    ('2026年11月内科收入占全院收入的比例是多少', 400, {'share_revenue': 400 / 600 * 100}, None),
                    ('2026年11月科室收入排名前1名', 400, {'rank_revenue': [{'department': '内科', 'value': 400}]}, None),
                    (case.question, 400, {'revenue': 600}, 'deep'),
                    ('请帮我查一下2026年11月内科收入，同时看看外科门诊量', 400,
                     {'revenue': 400, 'outpatient': 1}, 'split'),
                    ('2026年11月内科收入为什么环比下降，外科门诊量是多少', 1200,
                     {'revenue': 1200, 'outpatient': 1}, 'mixed'),
                ]:
                    case.amount(amount)
                    start = time.monotonic()
                    result = case.ask(q, background=True, react_mode='deep' if mode == 'deep' else 'auto')
                    while result['status'] in ('queued', 'running') and time.monotonic() - start < 150:
                        time.sleep(.2)
                        result = case.client.get('/chat/runs/' + result['run_id']).get_json()
                    investigation = result.get('react', {})
                    ok = (result['status'] == 'completed' and result.get('values') == values and
                          (mode not in ('model', 'deep') or investigation.get('mode') == 'model'))
                    if mode == 'deep':
                        roles = {d['role']: d['actions'] for d in result.get('delegations', [])}
                        ok = ok and bool(roles.get('财务分析')) and bool(roles.get('数据复核'))
                    if mode == 'paired':
                        ok = ok and result.get('runtime', {}).get('model_calls') == 0
                    if mode == 'mixed':
                        opposites = result.get('synthesis', {}).get('counterevidence', [])
                        ok = (ok and investigation.get('mode') == 'model' and len(opposites) == 1 and
                              opposites[0].get('evidence_ids') == ['E1'] and
                              'react' not in result['subresults'][1])
                    if mode == 'split':
                        ok = ok and result.get('planning') == 'model'
                    if mode == 'model' and amount == 400:
                        actions = [row['action'] for row in investigation.get('trace', [])]
                        ok = ok and 'breakdown:revenue' in actions and 'focus:outpatient' in actions
                    if amount == 1200:
                        ok = ok and '不支持收入下降' in result.get('answer', '')
                    passed = passed and ok
                    print(json.dumps(dict(question=q, case=mode, amount=amount, ok=ok, elapsed=round(time.monotonic()-start, 2),
                                          **{k: result.get(k) for k in ('status', 'values', 'answer', 'react',
                                             'runtime', 'planning', 'delegations', 'synthesis')}),
                                     ensure_ascii=False), flush=True)
            finally:
                InvestigationTests.tearDownClass()
        finally:
            os.chdir(original)
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
