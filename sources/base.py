"""各来源共用的数据契约，不包含配置凭据或平台依赖。"""
from dataclasses import dataclass
from typing import Any


class SourceError(ValueError):
    """可安全展示给用户的错误；不得包含密钥、Cookie 或原始响应。"""


@dataclass
class Batch:
    # 每条记录含 msg_id、group_id（原始群/课程ID）、group_name、sender、text、ts。
    # 可选 deadline 为确定的本地 ISO 截止时间；入库去重和断点提交由管理器负责。
    records: list[dict[str, Any]]
    cursor: dict[str, Any]
