"""竣工分部验收 / 复测依据 / 病害关闭闭环场景测试。

用例按任务叙述的时间线编排，逐段固化业务不变量：
- 西台一次物理复测登记合格、复核员签字形成合格依据，A/B 两份同部位待验收方案共用；
- A 核销请求回复中断后重试，返回原受理单（幂等、不重复消耗）；
- B 用同一份依据申报，两份方案各自建单办结，但物理复测只计一次；
- A 提交修复完成后，另一位复核员签发范围更正（只证明西台一半）；
- 更正为原已受理关闭单生成补核单，溯源可查续办链与实际消耗范围；
- 从 B 继续未核销工序，补核后两份方案责任各自结清；
- 东台独立签字复测始终有效，不被西台更正撤下；
- 桥面/伸缩缝、西台/东台严格隔离，凭据不得跨部位跨台位结案。

运行：cd backend && .venv/bin/python -m pytest tests/test_acceptance_closure.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile

# 与 test_cross_module.py 一致：先指定临时数据库，再导入应用组件
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
TMP_DIR = tempfile.mkdtemp(prefix="acceptance_closure_db_")
os.environ["WORKBENCH_DB"] = os.path.join(TMP_DIR, "workbench.sqlite3")

import pytest  # noqa: E402

from app.store import store  # noqa: E402
from app.services.acceptance_flow import (  # noqa: E402
    AcceptanceFlow,
    flow,
    normalize_scope,
    scope_covers,
)
from app.services.repair_plan import RepairPlanService  # noqa: E402


WEST_BASIS = "BAS-WX-D-01"
EAST_BASIS = "BAS-ET-D-01"
WEST_JOINT_BASIS = "BAS-WX-EJ-01"
WEST_RETEST_EVENT = "PHYS-RET-WX-D-01-20261204"


# ===== 范围匹配单元规则 =====

class TestScopeMatching:
    def test_half_scope_coverage(self):
        west_full = normalize_scope({"bridge": "滨江大桥", "part": "桥面",
                                     "abutment": "西台", "range": "全台"})
        west_half = normalize_scope({"bridge": "滨江大桥", "part": "桥面",
                                       "abutment": "西台", "range": "西半幅"})
        east_full = normalize_scope({"bridge": "滨江大桥", "part": "桥面",
                                     "abutment": "东台", "range": "全台"})
        joint = normalize_scope({"bridge": "滨江大桥", "part": "伸缩缝",
                                 "abutment": "西台", "range": "全台"})
        assert scope_covers(west_full, west_full)[0]
        assert scope_covers(west_full, west_half)[0]
        assert not scope_covers(west_half, west_full)[0]  # 一半不能覆盖全台要求
        ok, msg = scope_covers(west_full, east_full)
        assert not ok and "台位" in msg
        ok, msg = scope_covers(west_full, joint)
        assert not ok and "部位" in msg

    def test_label_parsing(self):
        s = normalize_scope("滨江大桥/西台/桥面/西半幅")
        assert s["bridge"] == "滨江大桥" and s["abutment"] == "西台"
        assert s["part"] == "桥面" and s["range"] == "西半幅"
        assert s["interval"] == [0.0, 0.5]


# ===== 叙述主场景（单测内按时间线顺序执行） =====

class TestNarrativeScenario:
    def test_01_seeded_preconditions(self):
        """初始状态：西台一次合格复测 + 赵衡签字依据；A/B 同部位待验收；东台独立依据。"""
        rt = flow.get_retest("RT-WX-D-01")
        assert rt is not None and rt["复测结果"] == "合格"
        assert rt["物理事件号"] == WEST_RETEST_EVENT

        basis = flow.get_basis(WEST_BASIS)
        assert basis is not None and basis["凭据状态"] == "有效"
        assert basis["复核员"] == "赵衡"
        assert basis["原签字"] == "SIG-ZHAOHENG-20261205-WXD"
        assert basis["复测编号"] == "RT-WX-D-01"
        assert basis["当前有效范围"]["interval"] == [0.0, 1.0]

        plan_a = flow.get_plan("REPA-A")
        plan_b = flow.get_plan("REPA-B")
        assert plan_a["台位"] == "西台" and plan_a["验收部位"] == "桥面"
        assert plan_b["required_scope"] == plan_a["required_scope"]  # 同部位同范围
        assert flow.get_basis(EAST_BASIS)["复核员"] == "林岚"
        assert flow.get_basis(WEST_JOINT_BASIS)["验收部位"] == "伸缩缝"

        # 物理复测事件全局只有一条西台桥面原始事件
        originals = [r for r in flow.list_retests() if r["物理事件号"] == WEST_RETEST_EVENT]
        assert len(originals) == 1

    def test_02_a_writeoff_then_interrupted_retry_is_idempotent(self):
        """A 提交核销；回复中断后用同一请求号重试，返回原受理单，不重复建单/消耗。"""
        r1 = flow.submit_writeoff(
            plan_no="REPA-A", basis_no=WEST_BASIS,
            request_key="KEY-A-WRITEOFF-001", operator="病害关闭员·马磊")
        assert r1["ok"], r1["message"]
        assert r1["replayed"] is False
        a_no = r1["ticket"]["关闭单号"]
        assert a_no.startswith("CLS-A-")
        assert r1["consumption"]["依据编号"] == WEST_BASIS
        assert r1["consumption"]["实际消耗范围"].endswith("全台")

        # 同一幂等键重试（响应丢失场景）
        r2 = flow.submit_writeoff(
            plan_no="REPA-A", basis_no=WEST_BASIS,
            request_key="KEY-A-WRITEOFF-001", operator="病害关闭员·马磊")
        assert r2["ok"] and r2["replayed"] is True
        assert r2["ticket"]["关闭单号"] == a_no

        # 不带键的自然重试同样回到原单
        r3 = flow.submit_writeoff(plan_no="REPA-A", basis_no=WEST_BASIS,
                                  operator="病害关闭员·马磊")
        assert r3["ok"] and r3["replayed"] is True
        assert r3["ticket"]["关闭单号"] == a_no

        # 只有一张 A 关闭单、一条消耗、一个幂等记录
        assert len(flow.list_closures(plan_no="REPA-A")) == 1
        assert len(flow.ledger(plan_no="REPA-A")) == 1
        ticket = flow.get_closure(a_no)
        assert ticket["重试次数"] == 2
        replay_events = [e for e in ticket["events"] if e["event_type"] == "重试回放"]
        assert len(replay_events) == 2

    def test_03_b_shares_same_basis_but_gets_own_closure(self):
        """B 用同一份依据申报竣工验收：独立关闭单与消耗；物理复测仍只计一次。"""
        rb = flow.submit_writeoff(
            plan_no="REPA-B", basis_no=WEST_BASIS,
            request_key="KEY-B-WRITEOFF-001", operator="病害关闭员·马磊")
        assert rb["ok"], rb["message"]
        b_no = rb["ticket"]["关闭单号"]
        assert b_no.startswith("CLS-B-")
        assert b_no != "CLS-A-001"

        closures = flow.list_closures(basis_no=WEST_BASIS)
        assert {c["方案编号"] for c in closures} == {"REPA-A", "REPA-B"}
        assert len(flow.ledger(basis_no=WEST_BASIS)) == 2  # 每份方案各一条消耗

        # 依据未被“消耗完”，仍有效且原签字保留
        basis = flow.get_basis(WEST_BASIS)
        assert basis["凭据状态"] == "有效" and basis["原签字"] == "SIG-ZHAOHENG-20261205-WXD"

        # 西台成功的物理复测只有一个事件，跨 A/B 引用不产生第二条复测
        west_events = [r for r in flow.list_retests()
                       if r["物理事件号"] == WEST_RETEST_EVENT]
        assert len(west_events) == 1
        trace = flow.trace_basis(WEST_BASIS)
        assert trace["signature_audit"]["物理复测计次"] == 1
        assert {item["方案编号"] for item in trace["signature_audit"]["对应方案"]} == \
            {"REPA-A", "REPA-B"}

    def test_04_a_repair_completion_with_delayed_response(self):
        """关闭员依据 A 的核销提交修复完成；响应迟迟未到，重试不重复提交。"""
        a_no = "CLS-A-001"
        c1 = flow.submit_repair_completion(
            a_no, request_key="CMP-A-001", operator="病害关闭员·马磊",
            evidence="西台桥面 A 方案修复完成照片与自检记录")
        assert c1["ok"], c1["message"]
        assert c1["ticket"]["工序状态"] == "修复完成已提交"

        c2 = flow.submit_repair_completion(a_no, request_key="CMP-A-001")
        assert c2["ok"] and c2["replayed"] is True
        c3 = flow.submit_repair_completion(a_no, operator="病害关闭员·马磊")
        assert c3["ok"] and c3["replayed"] is True

        ticket = flow.get_closure(a_no)
        done_events = [e for e in ticket["events"] if e["event_type"] == "修复完成提交"]
        assert len(done_events) == 1  # 首次提交只落一条事件

    def test_05_second_reviewer_issues_scope_correction(self):
        """另一位复核员发现定位依据只证明西台一半并签发更正；原签字保留，补核链生成。"""
        east_before = flow.get_basis(EAST_BASIS)
        joint_before = flow.get_basis(WEST_JOINT_BASIS)

        corr = flow.issue_correction(
            basis_no=WEST_BASIS, reviewer="复核员·沈括",
            corrected_scope={"bridge": "滨江大桥", "part": "桥面", "abutment": "西台",
                              "range": "西半幅", "interval": [0.0, 0.5]},
            reason="定位依据测点坐标仅覆盖西台 K0+000~K0+030（西半幅），"
                   "原“西台全台合格”的定位证明不足")
        assert corr["ok"], corr["message"]
        corr_no = corr["correction"]["更正编号"]
        assert corr_no == "CORR-WX-D-01"

        basis = flow.get_basis(WEST_BASIS)
        assert basis["凭据状态"] == "已更正"
        assert basis["更正编号"] == corr_no
        assert basis["当前有效范围"]["interval"] == [0.0, 0.5]
        # 原签字人与原签字、原记载范围均可核对，不被更正覆盖
        assert basis["复核员"] == "赵衡"
        assert basis["原签字"] == "SIG-ZHAOHENG-20261205-WXD"
        assert basis["原签字范围"]["interval"] == [0.0, 1.0]

        supplements = corr["supplements"]
        assert len(supplements) == 2  # A、B 两张已受理关闭单都受影响
        by_plan = {s["方案编号"]: s for s in supplements}
        sup_a = by_plan["REPA-A"]
        sup_b = by_plan["REPA-B"]
        # 补核单必须指回“原已受理的关闭单”继续补核
        assert sup_a["原关闭单号"] == "CLS-A-001"
        assert sup_b["原关闭单号"] == "CLS-B-001"
        assert sup_a["更正编号"] == corr_no
        assert sup_a["补核范围明细"]["interval"] == [0.5, 1.0]  # 缺口=东半幅

        # 台账记录真正已消耗范围与更正后证明范围
        for cons in flow.ledger(basis_no=WEST_BASIS):
            assert cons["证明范围明细"]["interval"] == [0.0, 0.5]
            assert cons["缺口范围明细"]["interval"] == [0.5, 1.0]
            assert "全台" in cons["实际消耗范围"]  # 受理时按原依据全台快照消耗

        # 东台独立复测/依据不因西台更正被撤下
        east_after = flow.get_basis(EAST_BASIS)
        assert east_after["凭据状态"] == "有效"
        assert east_after["原签字"] == east_before["原签字"]
        assert east_after["复核员"] == "林岚"
        assert east_after["当前有效范围"]["interval"] == [0.0, 1.0]
        assert flow.list_corrections(basis_no=EAST_BASIS) == []
        # 西台伸缩缝依据同样不受桥面更正影响
        joint_after = flow.get_basis(WEST_JOINT_BASIS)
        assert joint_after["凭据状态"] == "有效"
        assert joint_after["原签字"] == joint_before["原签字"]

        # 把关键单据号存到实例属性供后续步骤使用
        type(self).sup_a_no = sup_a["补核单号"]
        type(self).sup_b_no = sup_b["补核单号"]

    def test_06_trace_from_b_reaches_original_closure_and_consumed_scope(self):
        """从 B 溯源：能查到 A 原已受理关闭由哪张补核单续办，以及实际消耗范围。"""
        sup_a_no = type(self).sup_a_no

        # 以 B 方案为入口的统一溯源
        trace_b = flow.chain_trace(plan_no="REPA-B")
        assert trace_b["ok"]
        assert trace_b["closure"]["关闭单号"] == "CLS-B-001"

        # 依据级全链：包含 A 的原关闭单与其补核单
        basis_trace = flow.trace_basis(WEST_BASIS)
        closure_nos = {c["关闭单号"] for c in basis_trace["closures"]}
        assert {"CLS-A-001", "CLS-B-001"} <= closure_nos
        chain_links = {(s["补核单号"], s["原关闭单号"])
                       for s in basis_trace["supplement_chains"]}
        assert (sup_a_no, "CLS-A-001") in chain_links
        assert (type(self).sup_b_no, "CLS-B-001") in chain_links

        # A 关闭单详情里挂着续办补核单与事件链
        trace_a = flow.trace_closure("CLS-A-001")
        sup_links = [(s["补核单号"], s["原关闭单号"]) for s in trace_a["closure"]["supplements"]]
        assert (sup_a_no, "CLS-A-001") in sup_links
        event_types = {e["event_type"] for e in trace_a["closure"]["events"]}
        assert {"核销受理", "修复完成提交", "更正签发"} <= event_types
        assert any(e["event_type"] == "更正签发" and
                   e["detail"].get("supplement_no") == sup_a_no
                   for e in trace_a["closure"]["events"])

    def test_07_cross_location_and_cross_part_credentials_are_rejected(self):
        """西台结果不能替东台结案；桥面/伸缩缝凭据不得互用；拒绝不产生单据。"""
        r_east_plan_with_west = flow.submit_writeoff(
            plan_no="REPA-C", basis_no=WEST_BASIS, request_key="X1")
        assert not r_east_plan_with_west["ok"] and "台位" in r_east_plan_with_west["message"]

        r_west_plan_with_east = flow.submit_writeoff(
            plan_no="REPA-A", basis_no=EAST_BASIS, request_key="X2")
        assert not r_west_plan_with_east["ok"] and "台位" in r_west_plan_with_east["message"]

        r_joint_plan_with_deck = flow.submit_writeoff(
            plan_no="REPA-D", basis_no=WEST_BASIS, request_key="X3")
        assert not r_joint_plan_with_deck["ok"] and "部位" in r_joint_plan_with_deck["message"]

        r_deck_plan_with_joint = flow.submit_writeoff(
            plan_no="REPA-A", basis_no=WEST_JOINT_BASIS, request_key="X4")
        assert not r_deck_plan_with_joint["ok"] and "部位" in r_deck_plan_with_joint["message"]

        # 被拒绝的申报不得创建关闭单/消耗
        assert flow.list_closures(plan_no="REPA-C") == []
        assert flow.list_closures(plan_no="REPA-D") == []
        assert len(flow.ledger(basis_no=EAST_BASIS)) == 0
        assert len(flow.ledger(basis_no=WEST_JOINT_BASIS)) == 0

    def test_08_continue_b_through_supplement_and_close_its_responsibility(self):
        """从 B 继续未核销工序：提交修复完成 → 补核复测（新物理事件）→ 签字 → 办结 B。"""
        b_no = "CLS-B-001"
        sup_b_no = type(self).sup_b_no

        cb = flow.submit_repair_completion(
            b_no, request_key="CMP-B-001", operator="病害关闭员·马磊",
            evidence="B 方案修复完成凭据")
        assert cb["ok"], cb["message"]

        cont = flow.continue_closure(b_no, actor="病害关闭员·马磊")
        assert cont["ok"] and "补核" in cont["next_action"]
        assert cont["coverage_ready"] is False  # 更正后半幅未覆盖全台

        rt = flow.register_supplement_retest(sup_b_no, measurer="孙技师", result="合格")
        assert rt["ok"], rt["message"]
        sup_after_rt = rt["supplement"]
        new_retest_no = sup_after_rt["补核复测编号"]
        assert new_retest_no
        new_rt = flow.get_retest(new_retest_no)
        assert new_rt["物理事件号"] != WEST_RETEST_EVENT  # 补核是新的物理测量事件
        assert new_rt["scope"]["interval"] == [0.5, 1.0]  # 只补缺口东半幅

        ps = flow.pass_supplement(sup_b_no, reviewer="赵衡",
                                  signature="SIG-SUP-B-001-ZHAOHENG")
        assert ps["ok"] and ps["supplement"]["状态"] == "补核合格"
        assert flow.complete_supplement(sup_b_no)["ok"]

        cont_ready = flow.continuation_view(b_no)
        assert cont_ready["coverage_ready"] is True  # 西半幅依据 + 东半幅补核合并覆盖

        fb = flow.finalize_closure(b_no, request_key="FIN-B-001", operator="病害关闭员·马磊")
        assert fb["ok"], fb["message"]
        assert flow.get_closure(b_no)["工序状态"] == "已核销"

        # 主数据回写：B 方案竣工、B 病害关闭
        rp_b = store.find_by_field("repair_plan", "方案编号", "REPA-B")
        assert rp_b["status"] == "已竣工" and rp_b["pending"] is False
        d_b = store.find_by_field("defect_record", "病害编号", "DEFE-WX-02")
        assert d_b["status"] == "已修复" and d_b["pending"] is False
        assert d_b["关闭待办状态"] == "已关闭"

    def test_09_complete_a_supplement_and_both_responsibilities_settled(self):
        """A 走完补核并办结；关闭清单两份方案各自责任结清；原始物理复测仍只计一次。"""
        a_no = "CLS-A-001"
        sup_a_no = type(self).sup_a_no

        rt = flow.register_supplement_retest(sup_a_no, measurer="孙技师", result="合格")
        assert rt["ok"], rt["message"]
        assert flow.pass_supplement(sup_a_no, reviewer="赵衡",
                                    signature="SIG-SUP-A-001-ZHAOHENG")["ok"]
        assert flow.complete_supplement(sup_a_no)["ok"]

        fa = flow.finalize_closure(a_no, request_key="FIN-A-001")
        assert fa["ok"], fa["message"]
        assert flow.get_closure(a_no)["工序状态"] == "已核销"

        rp_a = store.find_by_field("repair_plan", "方案编号", "REPA-A")
        assert rp_a["status"] == "已竣工"
        d_a = store.find_by_field("defect_record", "病害编号", "DEFE-WX-01")
        assert d_a["status"] == "已修复"

        listing = flow.closure_listing()
        assert listing["summary"]["关闭单总数"] == 2
        assert listing["summary"]["已核销"] == 2
        settled = {item["方案编号"]: item["责任已办结"] for item in listing["items"]}
        assert settled == {"REPA-A": True, "REPA-B": True}

        # 重试没有制造第二条原始复测或额外消耗
        assert len([r for r in flow.list_retests()
                    if r["物理事件号"] == WEST_RETEST_EVENT]) == 1
        assert len(flow.ledger(basis_no=WEST_BASIS)) == 2
        assert listing["summary"]["凭据消耗次数"] == 2

        # 东台依据始终有效，东台方案 C 未被西台流程带动
        assert flow.get_basis(EAST_BASIS)["凭据状态"] == "有效"
        assert flow.list_closures(plan_no="REPA-C") == []

    def test_10_canonical_repair_plan_acceptance_gate_uses_east_basis(self):
        """通用维修方案「竣工验收」动作对管控方案核对凭据：东台 C 凭独立依据竣工；
        无凭据/错部位凭据时拒绝并提示实际部位。"""
        service = RepairPlanService()
        rp_c = store.find("repair_plan", 103)
        assert rp_c["status"] == "已批准"

        # 无任何凭据且方案未约定依据 → 拒绝，状态不变
        stripped = {**rp_c, "约定依据": "", "验收依据": ""}
        entry, msg = service._acceptance_completion(stripped, {}, None)
        assert entry is None and "分部验收管控" in msg

        # 西台依据不能用于东台 C（跨台位）→ 拒绝
        entry, msg = service.run_action(
            103, "竣工验收",
            context={"basis_no": WEST_BASIS, "operator": "病害关闭员·马磊"})
        assert entry is None and "台位" in msg
        assert store.find("repair_plan", 103)["status"] == "已批准"
        assert flow.list_closures(plan_no="REPA-C") == []

        # 凭东台独立签字依据走 canonical 动作 → 成功竣工
        entry, msg = service.run_action(
            103, "竣工验收",
            context={"basis_no": EAST_BASIS, "operator": "病害关闭员·马磊"})
        assert entry is not None, msg
        rp_c = store.find("repair_plan", 103)
        assert rp_c["status"] == "已竣工"
        # 东台关闭单与消耗独立存在，且没有触发任何西台更正
        c_closures = flow.list_closures(plan_no="REPA-C")
        assert len(c_closures) == 1 and c_closures[0]["依据编号"] == EAST_BASIS
        assert flow.get_basis(EAST_BASIS)["凭据状态"] == "有效"

        # 非管控的历史方案（REPA-002，id=2）保持原状态机，不要求验收凭据
        entry2, msg2 = service.run_action(2, "竣工验收")
        assert entry2 is not None and entry2["status"] == "已竣工", msg2


# ===== HTTP 接口与通用模块表面 =====

class TestHttpAndGenericSurface:
    def test_http_scenario_and_idempotent_retry(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app) as client:
            resp = client.get("/api/acceptance/scenario")
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] and len(body["plans"]) >= 4

            # 通用模块列表：六个新台账均可经 /api/{module} 访问
            for key, min_rows in [("retest_result", 3), ("acceptance_record", 3),
                                  ("closure_order", 2), ("correction_order", 1),
                                  ("supplement_order", 2), ("consumption_ledger", 2)]:
                r = client.get(f"/api/{key}")
                assert r.status_code == 200, (key, r.text)
                assert r.json()["total"] >= min_rows, key

            # 独立的一套 HTTP 场景（唯一编号），验证路由/别名/幂等重试
            assert client.post("/api/acceptance/retests", json={
                "复测编号": "RT-HTTP-1", "物理事件号": "PHYS-HTTP-1",
                "对应桥梁": "HTTP测试桥", "部位": "桥面", "台位": "西台",
                "证明范围": "HTTP测试桥/西台/桥面/全台", "复测结果": "合格",
                "复测人": "测试技师"}).json()["ok"]
            assert client.post("/api/acceptance/bases/sign", json={
                "复测编号": "RT-HTTP-1", "依据编号": "BAS-HTTP-1",
                "复核员": "复核员·HTTP"}).json()["ok"]
            assert client.post("/api/acceptance/plans", json={
                "方案编号": "REPA-HTTP-A", "方案代号": "HA", "病害编号": "DEFE-HTTP-1",
                "对应桥梁": "HTTP测试桥", "验收部位": "桥面", "台位": "西台",
                "要求范围": "HTTP测试桥/西台/桥面/全台"}).json()["ok"]

            w1 = client.post("/api/acceptance/writeoff", json={
                "方案编号": "REPA-HTTP-A", "依据编号": "BAS-HTTP-1",
                "核销请求号": "HTTP-KEY-1", "办理人": "关闭员·HTTP"})
            assert w1.status_code == 200 and w1.json()["ok"]
            http_no = w1.json()["ticket"]["关闭单号"]

            w2 = client.post("/api/acceptance/writeoff", json={
                "方案编号": "REPA-HTTP-A", "依据编号": "BAS-HTTP-1",
                "核销请求号": "HTTP-KEY-1"})
            assert w2.json()["replayed"] is True
            assert w2.json()["ticket"]["关闭单号"] == http_no

            # 通用资源动作（带 context）：提交修复完成 → 核销办结
            rows = client.get("/api/closure_order",
                               params={"方案编号": "REPA-HTTP-A"}).json()["items"]
            assert len(rows) == 1
            cid = rows[0]["id"]
            act1 = client.post(f"/api/closure_order/{cid}/actions",
                               json={"action": "提交修复完成",
                                     "context": {"办理人": "关闭员·HTTP"}})
            assert act1.json()["ok"], act1.text
            act2 = client.post(f"/api/closure_order/{cid}/actions",
                               json={"action": "核销办结"})
            assert act2.json()["ok"], act2.text

            # 溯源接口
            tr = client.get("/api/acceptance/trace",
                            params={"closure_no": http_no}).json()
            assert tr["ok"] and tr["closure"]["关闭单号"] == http_no

    def test_generic_module_alias_and_csv(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app) as client:
            # 别名键同样分派到同一引擎
            assert client.get("/api/disease_closure").status_code == 200
            assert client.get("/api/basis_correction").status_code == 200
            assert client.get("/api/recheck_order").status_code == 200
            assert client.get("/api/basis_consumption").status_code == 200
            # 导出 CSV 包含新台账中文字段头
            csv_resp = client.get("/api/consumption_ledger/export")
            assert csv_resp.status_code == 200
            assert "消耗编号" in csv_resp.text and "实际消耗范围" in csv_resp.text
            # 台账禁止手工登记
            create = client.post("/api/consumption_ledger",
                                 json={"values": {"消耗编号": "X"}})
            assert create.json()["ok"] is False


# ===== 隔离库上的迷你全链（引擎构造即播种，互不污染） =====

class TestIsolatedFlowMiniChain:
    def test_two_plans_one_retest_correction_supplement(self, tmp_path):
        db = tmp_path / "isolated.sqlite3"
        f = AcceptanceFlow(db_path=db)
        f.register_retest(retest_no="RT-I-1", event_key="PHYS-I-1",
                          bridge="隔离桥", part="桥面", abutment="西台",
                          scope={"bridge": "隔离桥", "part": "桥面", "abutment": "西台",
                                 "range": "全台", "interval": [0, 1]})
        f.sign_basis(retest_no="RT-I-1", basis_no="BAS-I-1", reviewer="复核甲")
        f.register_plan(plan_no="P1", plan_label="P1", bridge="隔离桥", part="桥面",
                        abutment="西台", required_scope={"range": "全台"})
        f.register_plan(plan_no="P2", plan_label="P2", bridge="隔离桥", part="桥面",
                        abutment="西台", required_scope={"range": "全台"})

        a = f.submit_writeoff(plan_no="P1", basis_no="BAS-I-1", request_key="K1")
        b = f.submit_writeoff(plan_no="P2", basis_no="BAS-I-1", request_key="K2")
        assert a["ok"] and b["ok"]
        # 重试 A 幂等
        assert f.submit_writeoff(plan_no="P1", basis_no="BAS-I-1",
                                 request_key="K1")["replayed"] is True
        # 更正为半幅
        corr = f.issue_correction(basis_no="BAS-I-1", reviewer="复核乙",
                                  corrected_scope={"range": "西半幅"})
        assert len(corr["supplements"]) == 2
        for sup in corr["supplements"]:
            f.register_supplement_retest(sup["补核单号"])
            f.pass_supplement(sup["补核单号"], reviewer="复核甲")
            f.complete_supplement(sup["补核单号"])
        assert f.finalize_closure(a["ticket"]["关闭单号"])["ok"]
        assert f.finalize_closure(b["ticket"]["关闭单号"])["ok"]
        listing = f.closure_listing()
        assert listing["summary"]["已核销"] == 2
        # 本迷你链的物理复测：原始 1 次 + 两份补核各 1 次 = 3 个事件
        chain_retests = [r for r in f.list_retests()
                         if r["复测编号"] == "RT-I-1" or r["复测编号"].startswith("RT-SUP-P")]
        assert len(chain_retests) == 3
        # 原始物理复测仍只有一条（跨 P1/P2 共用不重复计次）
        assert len([r for r in f.list_retests() if r["物理事件号"] == "PHYS-I-1"]) == 1
