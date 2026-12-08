"""竣工分部验收与病害关闭闭环接口。

路径前缀 /api/acceptance，与通用资源路由 /api/{module} 互补：
- 通用模块接口负责六个台账集合的列表/登记/标准动作；
- 本路由承载叙述场景中的编排动作（幂等核销、修复完成、更正、补核、溯源）。

请求体同时接受英文键与任务叙述中的中文键（依据编号/方案编号/核销请求号等），
便于按业务语言直接驱动。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body

from app.services.acceptance_flow import flow

router = APIRouter(prefix="/api/acceptance", tags=["分部验收与病害关闭"])


def pick(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    return default


def scope_from(data: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    return None


@router.get("/scenario")
def scenario_snapshot() -> dict[str, Any]:
    """返回叙述场景的完整初始/当前快照（西台 A/B、东台 C、伸缩缝 D、依据与链）。"""
    return flow.scenario_snapshot()


@router.get("/overview")
def closure_overview() -> dict[str, Any]:
    """病害关闭清单汇总。"""
    return flow.closure_listing()


# ===== 复测结果 =====

@router.get("/retests")
def list_retests() -> dict[str, Any]:
    return {"ok": True, "items": flow.list_retests(), "total": len(flow.list_retests())}


@router.post("/retests")
def register_retest(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.register_retest(
        retest_no=pick(payload, "retest_no", "复测编号"),
        event_key=pick(payload, "event_key", "物理事件号"),
        bridge=pick(payload, "bridge", "对应桥梁", "桥梁名称", default=""),
        part=pick(payload, "part", "部位", "验收部位", "部位类型", default=""),
        abutment=pick(payload, "abutment", "台位", "桥台", default=""),
        scope=scope_from(payload, "scope", "范围", "证明范围", "位置范围"),
        result=pick(payload, "result", "复测结果", default="合格"),
        measurer=pick(payload, "measurer", "复测人", "记录人", default=""),
        measured_at=pick(payload, "measured_at", "复测时间", "登记时间", default=""),
        note=pick(payload, "note", "备注说明", "备注", default=""),
    )


@router.post("/retests/{retest_no}/qualify")
def qualify_retest(retest_no: str) -> dict[str, Any]:
    return flow.mark_retest_qualified(retest_no)


# ===== 合格依据（分部验收记录） =====

@router.get("/bases")
def list_bases() -> dict[str, Any]:
    items = flow.list_bases()
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/bases/sign")
def sign_basis(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.sign_basis(
        retest_no=pick(payload, "retest_no", "复测编号", default=""),
        basis_no=pick(payload, "basis_no", "依据编号", "验收编号"),
        reviewer=pick(payload, "reviewer", "复核员", "签字人", "签署人", default=""),
        signature=pick(payload, "signature", "原签字", "签字", "签名"),
        signed_at=pick(payload, "signed_at", "签字时间"),
        scope=scope_from(payload, "scope", "范围", "证明范围"),
        note=pick(payload, "note", "备注", default=""),
    )


@router.get("/bases/{basis_no}/trace")
def trace_basis(basis_no: str) -> dict[str, Any]:
    return flow.trace_basis(basis_no)


# ===== 待验收方案 =====

@router.get("/plans")
def list_plans() -> dict[str, Any]:
    items = flow.list_plans()
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/plans")
def register_plan(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.register_plan(
        plan_no=pick(payload, "plan_no", "方案编号", default=""),
        plan_label=pick(payload, "plan_label", "方案代号", "代号", default=""),
        plan_title=pick(payload, "plan_title", "方案名称", "维修工艺", default=""),
        defect_no=pick(payload, "defect_no", "病害编号", default=""),
        bridge=pick(payload, "bridge", "对应桥梁", "桥梁名称", default=""),
        part=pick(payload, "part", "部位", "验收部位", default=""),
        abutment=pick(payload, "abutment", "台位", default=""),
        required_scope=scope_from(payload, "required_scope", "scope", "要求范围", "范围"),
        repair_plan_id=pick(payload, "repair_plan_id", "维修方案id"),
        owner=pick(payload, "owner", "责任人", "编制人", default=""),
    )


# ===== 病害关闭单 / 核销 =====

@router.get("/closures")
def list_closures(plan_no: str | None = None, basis_no: str | None = None,
                  stage: str | None = None) -> dict[str, Any]:
    items = flow.list_closures(plan_no=plan_no, basis_no=basis_no, stage=stage)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/writeoff")
def submit_writeoff(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """A/B 提交核销（竣工验收申报）。同一 request_key 重试返回原受理单。"""
    return flow.submit_writeoff(
        plan_no=pick(payload, "plan_no", "方案编号", default=""),
        basis_no=pick(payload, "basis_no", "依据编号", "合格依据编号", "验收凭据编号", default=""),
        request_key=pick(payload, "request_key", "idempotency_key", "核销请求号",
                         "请求号", "幂等键"),
        operator=pick(payload, "operator", "办理人", "病害关闭员", "提交人", default=""),
        remark=pick(payload, "remark", "备注", "备注说明", default=""),
    )


@router.post("/closures/{closure_no}/complete-repair")
def complete_repair(closure_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """病害关闭员依据已受理核销提交修复完成（响应中断可凭同一请求号重试）。"""
    return flow.submit_repair_completion(
        closure_no,
        request_key=pick(payload, "request_key", "idempotency_key", "请求号"),
        operator=pick(payload, "operator", "办理人", "病害关闭员", default=""),
        evidence=pick(payload, "evidence", "修复完成凭据", "完成证明", "影像编号"),
        remark=pick(payload, "remark", "备注", default=""),
    )


@router.post("/closures/{closure_no}/continue")
def continue_closure(closure_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """从某张关闭单继续未核销工序，返回下一工序与补核链。"""
    return flow.continue_closure(
        closure_no, actor=pick(payload, "actor", "operator", "办理人", default=""))


@router.post("/closures/{closure_no}/finalize")
def finalize_closure(closure_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """范围（含补核）满足后核销办结，回写方案竣工与病害关闭。"""
    return flow.finalize_closure(
        closure_no,
        request_key=pick(payload, "request_key", "idempotency_key", "请求号"),
        operator=pick(payload, "operator", "办理人", default=""),
    )


@router.get("/closures/{closure_no}/trace")
def trace_closure(closure_no: str) -> dict[str, Any]:
    return flow.trace_closure(closure_no)


# ===== 消耗台账 =====

@router.get("/ledger")
def consumption_ledger(basis_no: str | None = None, plan_no: str | None = None,
                      closure_no: str | None = None) -> dict[str, Any]:
    items = flow.ledger(basis_no=basis_no, plan_no=plan_no, closure_no=closure_no)
    return {"ok": True, "items": items, "total": len(items)}


# ===== 更正单 =====

@router.get("/corrections")
def list_corrections(basis_no: str | None = None) -> dict[str, Any]:
    items = flow.list_corrections(basis_no=basis_no)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/corrections")
def issue_correction(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """另一位复核员签发范围更正；自动为受影响原关闭单生成补核单。"""
    return flow.issue_correction(
        basis_no=pick(payload, "basis_no", "依据编号", default=""),
        reviewer=pick(payload, "reviewer", "签发复核员", "复核员", "更正人", default=""),
        corrected_scope=scope_from(payload, "corrected_scope", "corrected_scope",
                                  "更正后范围", "更正范围", "实际证明范围", "scope"),
        reason=pick(payload, "reason", "更正原因", "发现说明", default=""),
        correction_no=pick(payload, "correction_no", "更正编号"),
        issued_at=pick(payload, "issued_at", "签发时间"),
    )


# ===== 补核单 =====

@router.get("/supplements")
def list_supplements(basis_no: str | None = None, closure_no: str | None = None) -> dict[str, Any]:
    items = flow.list_supplements(basis_no=basis_no, closure_no=closure_no)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/supplements")
def create_supplement(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.create_supplement(
        source_closure_no=pick(payload, "source_closure_no", "原关闭单号", "原已受理关闭单号",
                               "closure_no", default=""),
        basis_no=pick(payload, "basis_no", "依据编号", default=""),
        plan_no=pick(payload, "plan_no", "方案编号", default=""),
        required_scope=scope_from(payload, "required_scope", "补核范围", "缺口范围", "scope"),
        correction_no=pick(payload, "correction_no", "更正编号", default=""),
        note=pick(payload, "note", "备注", default=""),
    )


@router.post("/supplements/{supplement_no}/retest")
def supplement_retest(supplement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.register_supplement_retest(
        supplement_no,
        retest_no=pick(payload, "retest_no", "复测编号"),
        event_key=pick(payload, "event_key", "物理事件号"),
        result=pick(payload, "result", "复测结果", default="合格"),
        measurer=pick(payload, "measurer", "复测人", default="孙技师"),
        scope=scope_from(payload, "scope", "补核范围", "范围"),
        measured_at=pick(payload, "measured_at", "复测时间", default=""),
    )


@router.post("/supplements/{supplement_no}/pass")
def supplement_pass(supplement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return flow.pass_supplement(
        supplement_no,
        reviewer=pick(payload, "reviewer", "复核员", "签字人", default="赵衡"),
        signature=pick(payload, "signature", "补核签字", "原签字"),
    )


@router.post("/supplements/{supplement_no}/complete")
def supplement_complete(supplement_no: str) -> dict[str, Any]:
    return flow.complete_supplement(supplement_no)


# ===== 统一溯源入口 =====

@router.get("/trace")
def chain_trace(basis_no: str | None = None, closure_no: str | None = None,
                plan_no: str | None = None) -> dict[str, Any]:
    return flow.chain_trace(basis_no=basis_no, closure_no=closure_no, plan_no=plan_no)
