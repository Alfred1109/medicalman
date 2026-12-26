"""兼容原有 LangChain 调用方。所有工具经由同一授权、核算和历史记录入口。"""
import json
import uuid

from flask import current_app
from flask_login import current_user

from .access import can_analyze


class StandardLangChainAgent:
    def process_query(self, user_query, *, knowledge=False):
        if not can_analyze(current_user):
            raise PermissionError('此账号暂无分析权限。')
        if not isinstance(user_query, str) or not user_query.strip() or len(user_query) > 8000:
            raise ValueError('请输入有效的分析问题。')
        return current_app.extensions['analysis_tasks'].submit(
            current_user.id, uuid.uuid4().hex,
            {'message': user_query, 'knowledge_settings': {'enabled': knowledge}})


standard_agent = StandardLangChainAgent()


def _tool(name, description, knowledge=False):
    from langchain_core.tools import Tool

    def invoke(query):
        return json.dumps(standard_agent.process_query(query, knowledge=knowledge), ensure_ascii=False)
    return Tool(name=name, description=description, func=invoke)


def create_medical_sql_tool():
    return _tool('medical_sql', '按明确的日期、范围与指标执行只读核算，输入自然语言。')


def create_medical_knowledge_tool():
    return _tool('medical_knowledge', '检索已审核的本地资料并返回引用位置。', True)


def create_analysis_tool():
    return _tool('medical_analysis', '按指定时间比较运营指标并核对数据缺口。')
