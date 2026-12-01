"""跨语改译单审核（M7）。

一批改译单通过档案发布入口提交；每张单携带工坊预约试片时使用的原检索词与
已约试片标识。系统按同一套在线查询链路（归一 -> 发布时钟选版 -> 许可过滤 ->
召回 -> 择优 -> 试片回执）逐单裁定放行或拦截，并把放行的译名合并为一个新的
生效版本。改译单以单号幂等：重试只回原结果，不新增版本。
"""

from .contracts import (
    RELEASE,
    REJECT,
    REASON_COLLISION,
    REASON_DEAD_ONLY,
    REASON_BOOKED_UNRESOLVED,
    REASON_BOOKED_UNCLAIMABLE,
    REASON_INVALID_RULE,
    REASON_RULE_INACTIVE,
    REASON_GUARD_INVALID,
    ReviewBatch,
    RevisionOrder,
    parse_review_batch,
)
from .guard import adjudicate_order
from .service import review_batch

__all__ = [
    'RELEASE', 'REJECT',
    'REASON_COLLISION', 'REASON_DEAD_ONLY', 'REASON_BOOKED_UNRESOLVED',
    'REASON_BOOKED_UNCLAIMABLE', 'REASON_INVALID_RULE', 'REASON_RULE_INACTIVE',
    'REASON_GUARD_INVALID',
    'ReviewBatch', 'RevisionOrder', 'parse_review_batch',
    'adjudicate_order', 'review_batch',
]
