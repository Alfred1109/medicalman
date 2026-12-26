"""服务按需导入，避免在启动、授权和统计查询时初始化全部模型客户端。"""
from importlib import import_module

_MODULES = {
    'AuthService': 'auth_service',
    'LLMService': 'llm_service',
    'LLMServiceFactory': 'llm_service',
    'SQLService': 'sql_service',
    'ChartService': 'chart_service',
    'TextAnalysisService': 'text_analysis_service',
    'BaseLLMService': 'base_llm_service',
    'KnowledgeBaseService': 'knowledge_base_service',
}
__all__ = list(_MODULES)


def __getattr__(name):
    if name not in _MODULES:
        raise AttributeError(name)
    return getattr(import_module('.' + _MODULES[name], __name__), name)
