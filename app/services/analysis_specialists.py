"""深入调查的本机子任务。只分配已有工具的子集，没有 SQL、文件或再次委派能力。"""
from dataclasses import dataclass

from .analysis_experts import AGENTS


@dataclass(frozen=True)
class Skill:
    name: str
    goal: str
    tools: tuple
    turns: int


_DOMAIN = {
    '财务分析': '先核对收入变动贡献或同表收支构成。如已定位科室，再查该科室业务量。',
    '运营量分析': '优先核查工作量变化来自哪些科室，再用相关业务量交叉核实。',
    '医保与病组分析': '用例数、费用或病例组合核对业务变化，不能推断结算或盈亏。',
    '绩效分析': '区分目标量改变和实际量改变，核对达成率的分子与分母。',
}
_REVIEW = Skill('数据复核', '检查原指标两期记录覆盖和数据质量。缺报不能当成零。', ('coverage', 'quality'), 1)


class Specialists:
    """各自只看主指标和自己的工具摘要。供应商调用、回放和停止均由同一个上级执行器管理。"""
    def __init__(self, facts, enabled):
        self.pending = []
        self.completed = []
        if not enabled:
            return
        names = {AGENTS[key].name for key, fact in facts.items() if fact and fact['comparable']}
        if len(names) == 1:
            name = names.pop()
            self.pending.append(Skill(name, _DOMAIN[name], ('breakdown', 'target', 'metric', 'focus'), 2))
        self.pending.append(_REVIEW)

    def assign(self, state, menu, trace):
        # 保留最后一轮给主调查。子任务不能继承用户原文、附件、资料或其他子任务私有记录。
        while self.pending and state['remaining'] >= 1:
            skill = self.pending[0]
            allowed = {key: value for key, value in menu.items() if key.partition(':')[0] in skill.tools}
            if not allowed:
                self.pending.pop(0)
                continue
            allowed['return'] = '证据足够或无法继续，将结果交回主调查'
            state.update(role=skill.name, question=skill.goal,
                         observations=[dict(action=t['action'], observation=t['observation']) for t in trace
                                       if t['action'].startswith('primary:') or t.get('role') == skill.name])
            return skill, allowed
        return None, menu

    def record(self, skill, action):
        if not self.completed or self.completed[-1]['role'] != skill.name:
            self.completed.append(dict(role=skill.name, goal=skill.goal, actions=[]))
        row = self.completed[-1]
        if action != 'return':
            row['actions'].append(action)
        if len(row['actions']) >= skill.turns or action == 'return':
            self.pending.pop(0)
