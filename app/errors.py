"""领域异常：服务层只抛这些异常，由 main.py 统一映射为 HTTP 状态码。"""


class UltimindError(Exception):
    """所有领域异常的基类。"""


class BadInput(UltimindError):
    """请求内容不合法（→ 400）。"""


class NotFound(UltimindError):
    """资源不存在（→ 404）。"""


class Conflict(UltimindError):
    """当前状态不允许该操作（→ 409）。"""
