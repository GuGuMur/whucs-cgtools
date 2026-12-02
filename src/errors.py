"""统一的异常类型，CLI 依赖这些类型给出可操作的提示。"""

from __future__ import annotations


class WhucsError(Exception):
    """所有工具异常的基类。"""


class ConfigError(WhucsError):
    """配置文件缺失、格式错误或不安全。"""


class AuthError(WhucsError):
    """登录失败（凭据错误、验证码错误、会话失效）。"""


class CaptchaError(AuthError):
    """验证码识别/获取失败。"""


class PlatformError(WhucsError):
    """平台响应不符合预期（页面改版、参数缺失等）。"""


class EnvError(WhucsError):
    """实验容器无法启动或已过期。"""


class RemotePermissionError(WhucsError):
    """远端的课程原始文件不可读写（root:root 0640 一类）。"""


class SyncError(WhucsError):
    """同步失败。"""


class ConflictError(SyncError):
    """本地与远端同时修改，需要 --force 或先处理冲突。"""
