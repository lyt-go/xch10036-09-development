"""验收闭环六个台账集合的通用模块服务。

这些服务把 acceptance_flow 引擎的关系型台账投影成与其它模块一致的
``{id, 中文字段..., status}`` 行，使统一资源路由（列表/登记/动作/导出）
和前端工作台可以按既有约定访问复测、分部验收依据、关闭单、更正单、
补核单与消耗台账；编排级幂等流程仍走 /api/acceptance 专用路由。
"""
from __future__ import annotations

from typing import Any

from app.services.acceptance_flow import (
    STAGE_ACCEPTED,
    STAGE_CLOSED,
    STAGE_REPAIR_DONE,
    STAGE_SUPPLEMENT,
    FlowRejected,
    flow,
)
from app.services.base import BaseModuleService


def _paginate(rows: list[dict[str, Any]], service: BaseModuleService,
              filters: dict[str, str] | None, keyword: str | None,
              status: str | None, page: int, size: int) -> tuple[list[dict[str, Any]], int]:
    if filters:
        for field, expected in filters.items():
            if field in service.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
    if keyword and service.LIST_FIELDS:
        field = service.LIST_FIELDS[0]
        rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    total = len(rows)
    start = (page - 1) * size
    return rows[start:start + size], total


class RetestResultService(BaseModuleService):
    """复测结果：一次物理复测一条事件，event_key 唯一保证只计一次。"""

    MODULE = "retest_result"
    ENTITY = "复测结果"
    LIST_FIELDS = ["复测编号", "物理事件号", "对应桥梁", "部位", "台位", "证明范围",
                   "复测结果", "复测人", "复测时间", "备注"]
    REQUIRED_FIELDS = ["复测编号", "对应桥梁", "部位", "台位"]
    STATUS_ORDER = ["待复测", "已登记", "已登记合格", "不合格"]
    ACTION_RULES = {"登记复测": "已登记", "登记合格": "已登记合格", "确认合格": "已登记合格"}
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        return _paginate(flow.list_retests(), self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.list_retests() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        result = flow.register_retest(
            retest_no=values.get("复测编号") or values.get("retest_no"),
            event_key=values.get("物理事件号") or values.get("event_key"),
            bridge=values.get("对应桥梁") or values.get("bridge", ""),
            part=values.get("部位") or values.get("验收部位") or values.get("part", ""),
            abutment=values.get("台位") or values.get("abutment", ""),
            scope=values.get("证明范围") or values.get("范围") or values.get("scope"),
            result=values.get("复测结果") or "合格",
            measurer=values.get("复测人") or values.get("measurer", ""),
            measured_at=values.get("复测时间") or values.get("measured_at", ""),
            note=values.get("备注") or values.get("备注说明", ""),
        )
        if not result["ok"]:
            raise FlowRejected(result["message"])
        return result["retest"], []

    def run_action(self, entry_id, action, context=None, idempotency_key=None, remark=None):
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        if action in ("登记合格", "确认合格", "登记复测"):
            result = flow.mark_retest_qualified(row["复测编号"])
            return (self.get_entry(entry_id), result["message"]) if result["ok"] else (None, result["message"])
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"


class AcceptanceRecordService(BaseModuleService):
    """分部验收记录：复核员签字后的合格依据，可被同部位多份方案共同销项。"""

    MODULE = "acceptance_record"
    ENTITY = "分部验收记录"
    LIST_FIELDS = ["依据编号", "复测编号", "对应桥梁", "验收部位", "台位", "证明范围",
                   "验收结论", "复核员", "原签字", "签字时间", "凭据状态", "备注"]
    REQUIRED_FIELDS = ["依据编号", "复测编号", "复核员"]
    STATUS_ORDER = ["待签字", "有效", "已更正", "已撤销"]
    ACTION_RULES = {"复核签字": "有效", "签署合格依据": "有效", "核对原签字": "有效"}
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        return _paginate(flow.list_bases(), self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.list_bases() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in ("复测编号", "复核员") if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        result = flow.sign_basis(
            retest_no=values.get("复测编号", ""),
            basis_no=values.get("依据编号") or values.get("验收编号"),
            reviewer=values.get("复核员") or values.get("签字人", ""),
            signature=values.get("原签字") or values.get("签字"),
            signed_at=values.get("签字时间"),
            scope=values.get("证明范围") or values.get("范围"),
            note=values.get("备注") or "",
        )
        if not result["ok"]:
            raise FlowRejected(result["message"])
        return result["basis"], []

    def run_action(self, entry_id, action, context=None, idempotency_key=None, remark=None):
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        if action in ("复核签字", "签署合格依据", "核对原签字"):
            audit = flow.trace_basis(row["依据编号"])
            msg = (f"依据 {row['依据编号']} 原签字可核对：{row['复核员']} / {row['原签字']}"
                   f"（{row['签字时间']}），对应复测 {row['复测编号']}，"
                   f"已关联 {len(audit.get('signature_audit', {}).get('对应方案', []))} 份方案")
            return row, msg
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"


class ClosureOrderService(BaseModuleService):
    """病害关闭单（核销单）：一份方案一张单，幂等受理、独立办结。"""

    MODULE = "closure_order"
    ENTITY = "病害关闭单"
    LIST_FIELDS = ["关闭单号", "方案编号", "病害编号", "依据编号", "核销请求号",
                   "办理人", "工序状态", "受理时间", "核销时间", "备注"]
    REQUIRED_FIELDS = ["方案编号", "依据编号"]
    STATUS_ORDER = ["已受理", "修复完成已提交", "补核中", "已核销"]
    ACTION_RULES = {
        "提交核销": STAGE_ACCEPTED,
        "核销请求": STAGE_ACCEPTED,
        "申报竣工验收": STAGE_ACCEPTED,
        "提交修复完成": STAGE_REPAIR_DONE,
        "继续办理": STAGE_SUPPLEMENT,
        "继续核销": STAGE_SUPPLEMENT,
        "继续补核": STAGE_SUPPLEMENT,
        "核销办结": STAGE_CLOSED,
        "竣工验收": STAGE_CLOSED,
    }
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = flow.list_closures()
        return _paginate(rows, self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.list_closures() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        result = flow.submit_writeoff(
            plan_no=values.get("方案编号", ""),
            basis_no=values.get("依据编号", ""),
            request_key=values.get("核销请求号") or values.get("request_key") or values.get("幂等键"),
            operator=values.get("办理人") or values.get("病害关闭员", ""),
            remark=values.get("备注") or values.get("备注说明", ""),
        )
        if not result["ok"]:
            raise FlowRejected(result["message"])
        return result["ticket"], []

    def run_action(self, entry_id, action, context=None, idempotency_key=None, remark=None):
        context = context or {}
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        no = row["关闭单号"]
        key = idempotency_key or context.get("request_key") or context.get("核销请求号")
        if action in ("提交核销", "核销请求", "申报竣工验收"):
            # 关闭单已存在即视为核销已受理；重复动作按幂等核对返回原单
            trace = flow.get_closure(no)
            return self.get_entry(entry_id), (
                f"关闭单 {no} 已受理（方案 {row['方案编号']}，依据 {row['依据编号']}），"
                f"当前工序：{trace['工序状态']}")
        if action == "提交修复完成":
            result = flow.submit_repair_completion(
                no, request_key=key,
                operator=context.get("办理人") or context.get("operator") or row.get("办理人", ""),
                evidence=context.get("修复完成凭据") or context.get("evidence"),
                remark=remark or context.get("remark", ""))
        elif action in ("继续办理", "继续核销", "继续补核"):
            result = flow.continue_closure(
                no, actor=context.get("办理人") or context.get("operator", ""))
            return self.get_entry(entry_id), result["message"] if result["ok"] else result["message"]
        elif action in ("核销办结", "竣工验收"):
            result = flow.finalize_closure(no, request_key=key,
                                           operator=context.get("办理人") or "")
        else:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if not result["ok"]:
            return None, result["message"]
        return self.get_entry(entry_id), result["message"]


class CorrectionOrderService(BaseModuleService):
    """更正单：复核员对依据证明范围的更正，只作用于被更正依据。"""

    MODULE = "correction_order"
    ENTITY = "更正单"
    LIST_FIELDS = ["更正编号", "依据编号", "签发复核员", "更正原因", "原证明范围",
                   "更正后范围", "签发时间", "更正状态"]
    REQUIRED_FIELDS = ["依据编号", "签发复核员"]
    STATUS_ORDER = ["已签发"]
    ACTION_RULES = {"签发更正": "已签发", "更正签发": "已签发"}
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        return _paginate(flow.list_corrections(), self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.list_corrections() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in ("依据编号", "签发复核员") if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        result = flow.issue_correction(
            basis_no=values.get("依据编号", ""),
            reviewer=values.get("签发复核员") or values.get("复核员", ""),
            corrected_scope=values.get("更正后范围") or values.get("更正范围") or values.get("范围"),
            reason=values.get("更正原因") or values.get("发现说明", ""),
            correction_no=values.get("更正编号"),
        )
        if not result["ok"]:
            raise FlowRejected(result["message"])
        return result["correction"], []

    def run_action(self, entry_id, action, context=None, idempotency_key=None, remark=None):
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        if action == "签发更正" or action == "更正签发":
            return row, f"更正单 {row['更正编号']} 已签发，依据 {row['依据编号']} 范围已收窄并生成补核链"
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"


class SupplementOrderService(BaseModuleService):
    """补核单：续办原已受理关闭单的范围缺口，链路上溯原关闭单。"""

    MODULE = "supplement_order"
    ENTITY = "补核单"
    LIST_FIELDS = ["补核单号", "原关闭单号", "更正编号", "依据编号", "方案编号",
                   "补核范围", "状态", "补核复测编号", "补核复核员", "创建时间"]
    REQUIRED_FIELDS = ["原关闭单号", "方案编号", "依据编号"]
    STATUS_ORDER = ["待补核", "补核中", "补核合格", "已补核办结"]
    ACTION_RULES = {
        "登记补核复测": "补核中",
        "登记补核": "补核中",
        "补核合格": "补核合格",
        "补核签认": "补核合格",
        "完成补核": "已补核办结",
        "办结补核": "已补核办结",
    }
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        return _paginate(flow.list_supplements(), self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.list_supplements() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        result = flow.create_supplement(
            source_closure_no=values.get("原关闭单号", ""),
            basis_no=values.get("依据编号", ""),
            plan_no=values.get("方案编号", ""),
            required_scope=values.get("补核范围") or values.get("缺口范围") or values.get("范围"),
            correction_no=values.get("更正编号", ""),
            note=values.get("备注", ""),
        )
        if not result["ok"]:
            raise FlowRejected(result["message"])
        return result["supplement"], []

    def run_action(self, entry_id, action, context=None, idempotency_key=None, remark=None):
        context = context or {}
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        no = row["补核单号"]
        if action in ("登记补核复测", "登记补核"):
            result = flow.register_supplement_retest(
                no,
                retest_no=context.get("复测编号"),
                result=context.get("复测结果", "合格"),
                measurer=context.get("复测人", "孙技师"),
                scope=context.get("补核范围") or context.get("范围"))
        elif action in ("补核合格", "补核签认"):
            result = flow.pass_supplement(
                no, reviewer=context.get("复核员") or context.get("签字人", "赵衡"),
                signature=context.get("补核签字"))
        elif action in ("完成补核", "办结补核"):
            result = flow.complete_supplement(no)
        else:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if not result["ok"]:
            return None, result["message"]
        return self.get_entry(entry_id), result["message"]


class ConsumptionLedgerService(BaseModuleService):
    """凭据消耗台账：系统在核销受理时自动生成，只可核对不可手工登记。"""

    MODULE = "consumption_ledger"
    ENTITY = "凭据消耗台账"
    LIST_FIELDS = ["消耗编号", "依据编号", "方案编号", "关闭单号", "核销请求号",
                   "申报范围", "实际消耗范围", "更正后证明范围", "范围缺口", "消耗时间"]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["已消耗"]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        return _paginate(flow.ledger(), self, filters, keyword, status, page, size)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next((r for r in flow.ledger() if r["id"] == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        raise FlowRejected("凭据消耗台账由核销受理自动生成，用于核对实际消耗范围，不允许手工登记")
