"""维修方案领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

竣工环节接入“分部验收 + 复测依据”闭环：
- 普通种子方案保持原有状态机，竣工验收不额外加凭据门槛（兼容既有流程与测试）；
- 带实际部位/台位验收要求的方案（如滨江大桥西台 A/B、东台 C、西台伸缩缝 D），
  竣工验收必须核对同部位、同台位、范围覆盖的合格依据，核销链路走
  ``app.services.acceptance_flow`` 的幂等受理与消耗台账。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RepairPlanService(BaseModuleService):
    MODULE = "repair_plan"
    ENTITY = "维修方案"
    OPERATION_TERM = "提交审批"
    ACTION_HOLD = None
    LIST_FIELDS = ["方案编号", "对应病害", "维修工艺", "材料清单", "工期预估", "编制人", "方案状态", "备注说明"]
    REQUIRED_FIELDS = ["方案编号", "对应病害", "维修工艺"]
    STATUS_ORDER = ["编制中", "待审批", "已批准", "已竣工"]
    ACTION_RULES = {"提交审批": "待审批", "批准方案": "已批准", "竣工验收": "已竣工"}
    NEGATIVE_ACTIONS = []

    @staticmethod
    def _is_acceptance_controlled(entry: dict[str, Any]) -> bool:
        """是否为必须凭分部验收凭据竣工的管控方案。"""
        if entry.get("验收管控") is True or str(entry.get("验收管控", "")).lower() in ("true", "是", "1"):
            return True
        return bool(entry.get("验收部位") and entry.get("台位"))

    def run_action(
        self,
        entry_id: int,
        action: str,
        context: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action == "竣工验收":
            entry = store.find(self.MODULE, entry_id)
            if entry is not None and self._is_acceptance_controlled(entry):
                return self._acceptance_completion(entry, context or {}, idempotency_key)
        return super().run_action(
            entry_id, action,
            context=context, idempotency_key=idempotency_key, remark=remark)

    def _acceptance_completion(
        self,
        entry: dict[str, Any],
        context: dict[str, Any],
        idempotency_key: str | None,
    ) -> tuple[dict[str, Any] | None, str]:
        from app.services.acceptance_flow import flow

        plan_no = entry.get("方案编号", "")
        basis_no = (
            context.get("basis_no")
            or context.get("依据编号")
            or context.get("合格依据编号")
            or entry.get("约定依据")
            or entry.get("验收依据")
        )
        if not basis_no:
            return None, (
                f"方案 {plan_no} 属于分部验收管控方案，竣工验收须提供与"
                f"「{entry.get('验收部位', '')}/{entry.get('台位', '')}」实际部位一致的"
                f"合格验收凭据（context.basis_no / 依据编号）"
            )

        result = flow.apply_plan_completion(
            plan_no=plan_no,
            basis_no=basis_no,
            request_key=idempotency_key or context.get("request_key") or context.get("核销请求号"),
            operator=context.get("operator") or context.get("办理人") or entry.get("编制人", ""),
            evidence=context.get("evidence") or context.get("修复完成凭据"),
        )
        if not result.get("ok"):
            return None, result["message"]

        # 闭环引擎已把方案回写为已竣工；再走一次标准状态动作保证状态机/钩子一致。
        updated, message = super().run_action(entry["id"], "竣工验收")
        ticket_no = result.get("ticket", {}).get("closure_no") if result.get("ticket") else ""
        return updated or entry, f"{result['message']}；维修方案已竣工验收（关闭单 {ticket_no}）"
