import importlib
import sys
from flask import Flask, render_template, request, g, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user
from flask_wtf.csrf import CSRFProtect
import os
from datetime import timedelta, datetime
import logging
from logging.handlers import RotatingFileHandler
from app.config import DevelopmentConfig, config_dict
from pathlib import Path
from werkzeug.middleware.proxy_fix import ProxyFix


def _import_session_class():
    """避免项目根目录的 flask_session 运行目录遮蔽第三方包。"""
    project_root = Path(__file__).resolve().parent.parent
    original_sys_path = list(sys.path)
    try:
        sys.path = [
            path for path in sys.path
            if Path(path or os.getcwd()).resolve() != project_root
        ]
        return importlib.import_module('flask_session').Session
    finally:
        sys.path = original_sys_path

# 修改导入ydata_profiling的方式，使其不会重复打印提示信息
try:
    import ydata_profiling
    YDATA_PROFILING_AVAILABLE = True
except ImportError:
    try:
        # 有时候包名与导入名不一致，尝试其他方式
        from pandas_profiling import ProfileReport
        YDATA_PROFILING_AVAILABLE = True
    except ImportError:
        YDATA_PROFILING_AVAILABLE = False
        # 仅在实际运行而非导入时打印
        if __name__ != 'app':
            print("提示: ydata_profiling 包未安装，将使用替代方案提供基本数据分析功能")

# 初始化扩展
db = SQLAlchemy()
Session = _import_session_class()
session = Session()
login_manager = LoginManager()
csrf = CSRFProtect()

@login_manager.user_loader
def load_user(user_id):
    """加载用户对象"""
    from app.models.user import User

    return db.session.get(User, int(user_id))

def create_app(config_name=None, overrides=None):
    """
    应用工厂函数，创建并配置Flask应用
    
    参数:
        config_name: 配置名称，默认为None，将使用环境变量中的配置
        
    返回:
        Flask应用实例
    """
    app = Flask(__name__, 
                template_folder='../templates',
                static_folder='../static')
    
    env_name = (config_name or os.environ.get('FLASK_ENV') or 'development').lower()
    config_class = config_dict.get(env_name, DevelopmentConfig)

    # 加载配置
    app.config.from_object(config_class)
    
    app.config.update(DEMO_MODE=False, ANALYSIS_ROLES=['admin', 'analyst'],
                      ANALYSIS_MODEL_ENABLED=False, ANALYSIS_WORKERS=2,
                      ANALYSIS_REACT_ENABLED=not app.testing, ANALYSIS_REACT_MODEL=None,
                      ANALYSIS_REACT_ROUNDS=6, ANALYSIS_REACT_SECONDS=90,
                      ANALYSIS_ASSIST_ENABLED=not app.testing,
                      ANALYSIS_TODAY=None, ANALYSIS_WATCH_INTERVAL=3600)
    app.config.from_prefixed_env()
    if overrides:
        app.config.update(overrides)
    for switch in ('ANALYSIS_REACT_ENABLED', 'ANALYSIS_ASSIST_ENABLED'):
        if type(app.config[switch]) is not bool:
            raise ValueError(f'{switch} 请使用 true 或 false。')
    for name, upper in (('ANALYSIS_REACT_ROUNDS', 10), ('ANALYSIS_REACT_SECONDS', 120)):
        if type(app.config[name]) is not int or not 1 <= app.config[name] <= upper:
            raise ValueError(f'{name} 必须为 1 至 {upper} 的整数。')
    if hasattr(config_class, 'init_app'):
        config_class.init_app(app)

    # SQLAlchemy、统计 SQL 和后台任务一律以当前应用为准。
    # 演示库有独立路径，不能通过传入其他数据库地址来开启演示写入。
    db_path = Path(app.config['DATABASE_PATH']).resolve()
    if app.config['DEMO_MODE'] is True:
        if env_name == 'production':
            raise ValueError('生产环境不能开启演示模式。')
        demo = Path(app.instance_path) / 'demo' / 'demonstration.sqlite3'
        if demo.resolve() == db_path or demo.is_symlink() or demo.parent.is_symlink():
            raise ValueError('演示数据库必须独立。')
        db_path = demo
        app.config.update(SESSION_COOKIE_NAME='medicalman_demo',
                          SESSION_FILE_DIR=str(demo.parent / 'sessions'))
    else:
        app.config['DEMO_MODE'] = False
    db_path.parent.mkdir(parents=True, exist_ok=True)
    app.config['DATABASE_PATH'] = str(db_path)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    app.config['ANALYSIS_ROOT'] = str(db_path.with_name(db_path.name + '.analysis'))
    if not isinstance(app.config['ANALYSIS_ROLES'], (tuple, list)):
        raise ValueError('ANALYSIS_ROLES 应为角色列表。')
    from app.services.access import protect_analysis
    app.before_request(protect_analysis)

    # 初始化扩展
    db.init_app(app)
    session.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)  # 初始化 CSRF 保护
    
    # 设置登录视图
    login_manager.login_view = 'auth.login'
    login_manager.login_message = '请先登录'
    login_manager.login_message_category = 'warning'
    
    # 注册蓝图
    register_blueprints(app)
    
    # 注册错误处理
    register_error_handlers(app)
    
    # 注册上下文处理器
    register_context_processors(app)
    
    # 初始化日志
    init_logger(app)
    
    with app.app_context():
        # 只创建应用自身的 ORM 表。常规启动不进行业务数据播种或重建。
        db.create_all()

    @app.cli.command("seed-demo")
    def seed_demo():
        """只向显式选择的隔离演示库生成样例。"""
        import click
        if not app.config['DEMO_MODE']:
            raise click.ClickException('请先以 FLASK_DEMO_MODE=true 启动独立演示环境。')
        from app.utils.demo_data_generator import DemoDataGenerator
        if not DemoDataGenerator.initialize_all_demo_data():
            raise click.ClickException('演示数据生成未完成。')
        click.echo('独立演示库已初始化。')

    import click

    @app.cli.command('analysis-role')
    @click.argument('username')
    @click.argument('role', type=click.Choice(['analyst', 'user']))
    def analysis_role(username, role):
        """由本机运维显式授予或撤销已有普通账号的分析权限。"""
        from app.models.user import User
        user = User.query.filter_by(username=username).one_or_none()
        if not user or user.role not in ('analyst', 'user'):
            raise click.ClickException('未找到可变更的普通或分析师账号。')
        user.role = role
        db.session.commit()
        click.echo(f'账号 {username} 的角色已设为 {role}。')

    from app.services.analysis_tasks import install_tasks
    install_tasks(app)
    return app

def register_blueprints(app):
    """注册蓝图"""
    from app.routes.main_routes import main_bp, dashboard_bp
    from app.routes.dashboard_routes import dashboard_api_bp
    from app.routes.api_routes import api_bp
    from app.routes.auth_routes import auth_bp
    from app.routes.ai_chat_routes import ai_chat_bp
    from app.routes.analytics_routes import analytics_bp
    from app.routes.intake_routes import intake_bp
    from app.routes.nlp_routes import nlp_bp
    from app.routes.settings_routes import settings_bp
    
    # 首先注册主路由(处理根路径)
    app.register_blueprint(main_bp)
    
    # 然后注册认证路由
    app.register_blueprint(auth_bp, url_prefix='/auth')
    
    # 然后注册仪表盘API路由
    app.register_blueprint(dashboard_api_bp, url_prefix='/api/dashboard')
    
    # 然后注册仪表盘视图路由
    app.register_blueprint(dashboard_bp)
    
    # 最后注册其他路由
    app.register_blueprint(api_bp, url_prefix='/api')
    app.register_blueprint(ai_chat_bp, url_prefix='/chat')
    app.register_blueprint(analytics_bp, url_prefix='/analytics')
    app.register_blueprint(intake_bp, url_prefix='/analytics/intake')
    app.register_blueprint(nlp_bp, url_prefix='/nlp')
    app.register_blueprint(settings_bp, url_prefix='/settings')

def register_error_handlers(app):
    """注册错误处理器"""
    
    from flask_wtf.csrf import CSRFError

    @app.errorhandler(CSRFError)
    def expired_form(error):
        if request.is_json or request.blueprint == 'ai_chat':
            return jsonify(success=False, message='会话校验失败，请刷新页面后重试。'), 400
        return error

    @app.errorhandler(404)
    def page_not_found(e):
        return render_template('errors/404.html'), 404
    
    @app.errorhandler(500)
    def internal_server_error(e):
        return render_template('errors/500.html'), 500

def register_context_processors(app):
    """注册上下文处理器"""
    # 仅在显式准备好本机资源后切换。应用启动和请求均不会下载依赖。
    app.config['LOCAL_ANALYSIS_ASSETS'] = (Path(app.static_folder) / 'analysis-vendor').is_dir()
    
    @app.context_processor
    def inject_current_year():
        return {'current_year': datetime.now().year}

def init_logger(app):
    """初始化日志配置"""
    if not os.path.exists('logs'):
        os.mkdir('logs')
        
    file_handler = RotatingFileHandler('logs/medical_workload.log', 
                                      maxBytes=10240, 
                                      backupCount=10)
    
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
    ))
    
    file_handler.setLevel(logging.INFO)
    app.logger.addHandler(file_handler)
    app.logger.setLevel(logging.INFO)
    app.logger.info('医疗工作量系统启动')
