"""凭据消耗台账模块服务：核销受理自动生成的消耗范围流水（只读核对）。"""
from __future__ import annotations

from app.services.acceptance_modules import ConsumptionLedgerService

__all__ = ["ConsumptionLedgerService"]
