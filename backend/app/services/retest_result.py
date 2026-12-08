"""复测结果模块服务：物理复测事件登记与合格确认。

领域引擎与台账实现见 ``app.services.acceptance_flow``，
通用投影/动作适配见 ``app.services.acceptance_modules``。
"""
from __future__ import annotations

from app.services.acceptance_modules import RetestResultService

__all__ = ["RetestResultService"]
