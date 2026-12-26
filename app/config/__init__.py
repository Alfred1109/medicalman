"""配置导出。"""
import os

from .base import BaseConfig, DATABASE_PATH
from .development import DevelopmentConfig
from .production import ProductionConfig


class TestingConfig(BaseConfig):
    """测试环境配置。"""

    TESTING = True
    WTF_CSRF_ENABLED = False
    DATABASE_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'instance', 'medical_workload_test.db'))
    SQLALCHEMY_DATABASE_URI = f"sqlite:///{DATABASE_PATH}"


config_dict = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'production': ProductionConfig,
    'default': DevelopmentConfig,
}


def get_config(name=None):
    """根据环境名称返回配置类。"""
    env_name = (name or os.environ.get('FLASK_ENV') or 'default').lower()
    return config_dict.get(env_name, DevelopmentConfig)


config = get_config()

__all__ = ['BaseConfig', 'DevelopmentConfig', 'ProductionConfig', 'TestingConfig', 'config', 'config_dict', 'get_config']
