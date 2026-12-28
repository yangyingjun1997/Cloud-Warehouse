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
    """取可信客户端 IP，与登录限流共用同一受信代理解析实现。

    不直接采信客户端可伪造的 X-Forwarded-For 最左项；仅当 REMOTE_ADDR
    命中 TRUSTED_PROXY_IPS 时才读取 X-Real-IP（优先）或 XFF 最右一跳，
    其余情况一律回退 REMOTE_ADDR。延迟导入避免与模型加载产生循环依赖。

    返回值可能长达 128 字符（与限流共用口径）；写入审计列前由调用方按列宽截断。
    """
    req = request or get_current_request()
    if req is None or not hasattr(req, 'META'):
        return ''
    from .auth_throttle import get_client_ip as get_trusted_client_ip
    return get_trusted_client_ip(req)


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
