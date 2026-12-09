"""把当前请求存到 thread-local，供审计记录附带 IP/UA（R17-P3-11）。

为什么用中间件而不是改每个 record_operation 调用点：
  record_operation 在服务层被调 100+ 次，逐个加 request 参数侵入太大。
  中间件在请求进入时写入、退出时清理，服务层从 thread-local 读即可。

注意：
  - 只在同步请求路径有效（本项目未用 async view）
  - 用 try/finally 保证清理，避免线程复用导致串号
"""

from threading import local

_state = local()


def set_current_request(request):
    _state.request = request


def clear_current_request():
    if hasattr(_state, 'request'):
        del _state.request


def get_current_request():
    return getattr(_state, 'request', None)


def get_client_ip(request=None):
    """取客户端 IP，优先 X-Forwarded-For（nginx 反代场景）。"""
    req = request or get_current_request()
    if req is None:
        return ''
    forwarded = req.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded:
        # X-Forwarded-For 可能是 "client, proxy1, proxy2"，取第一个
        return forwarded.split(',')[0].strip()[:64]
    return (req.META.get('REMOTE_ADDR') or '')[:64]


def get_user_agent(request=None):
    req = request or get_current_request()
    if req is None:
        return ''
    return (req.META.get('HTTP_USER_AGENT') or '')[:255]


class AuditContextMiddleware:
    """在请求生命周期内提供审计上下文（IP / UA）。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        set_current_request(request)
        try:
            return self.get_response(request)
        finally:
            clear_current_request()
