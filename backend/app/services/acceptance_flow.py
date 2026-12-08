"""竣工分部验收与病害关闭闭环领域引擎。

本模块是“维修方案竣工后的分部验收记录 + 复测结果核对 + 病害关闭销项”场景的
领域核心，不依赖 Web 框架，可被路由层、通用模块服务和测试直接调用。

业务不变量（与验收场景一一对应）：

1. 维修方案竣工前必须有分部验收记录，且验收凭据来自已登记合格、经复核员签字的
   复测结果（合格依据）。
2. 部位（桥面 / 伸缩缝）与台位（西台 / 东台）严格按实际部位匹配：
   西台的合格结果不能替东台结案；桥面凭据不能用于伸缩缝方案，反之亦然。
3. 同一次物理复测只有一条复测事件（event_key 唯一），成功的物理复测只计一次；
   其签字形成的同一份合格依据可以被同部位的多份方案（A、B）共同销项，
   每份方案各有独立的病害关闭单与消耗记录，互不抢夺办理资格。
4. 核销请求携带幂等键；“回复中断后重试”返回原已受理的关闭单，不重复建单、
   不重复消耗、不重复计次。未带幂等键的同方案同依据重复申报按自然幂等处理。
5. 复核员签发更正后，依据的有效证明范围收窄（例如定位依据只证明西台的一半）；
   原签字与原范围保留可核对；系统为受影响的“原已受理关闭单”生成补核单，
   形成“原关闭单 ← 补核单”的续办链，消耗台账记录真正已消耗的范围与缺口。
6. 更正只作用于被更正的那份依据；东台已签的独立复测/依据保持有效，
   不会因西台更正被撤下。
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.store import store

# ===== 部位 / 台位 / 范围常量 =====

PART_DECK = "桥面"
PART_JOINT = "伸缩缝"
PARTS = (PART_DECK, PART_JOINT)

ABUT_WEST = "西台"
ABUT_EAST = "东台"
ABUTMENTS = (ABUT_WEST, ABUT_EAST)

RANGE_FULL = "全台"
RANGE_WEST_HALF = "西半幅"
RANGE_EAST_HALF = "东半幅"

# 沿桥台纵向的归一化区间 [0, 1]，用于“一半”类定位范围的包含判断。
RANGE_INTERVALS: dict[str, tuple[float, float]] = {
    RANGE_FULL: (0.0, 1.0),
    RANGE_WEST_HALF: (0.0, 0.5),
    RANGE_EAST_HALF: (0.5, 1.0),
}

# 关闭单工序状态
STAGE_ACCEPTED = "已受理"
STAGE_REPAIR_DONE = "修复完成已提交"
STAGE_SUPPLEMENT = "补核中"
STAGE_CLOSED = "已核销"

# 补核单状态
SUP_WAIT = "待补核"
SUP_DOING = "补核中"
SUP_PASSED = "补核合格"
SUP_DONE = "已补核办结"

# 依据状态
BASIS_VALID = "有效"
BASIS_CORRECTED = "已更正"
BASIS_REVOKED = "已撤销"


class FlowRejected(Exception):
    """业务规则拒绝：路由层统一转换为 {ok: False, message: ...} 回执。"""

    def __init__(self, message: str, status_code: int = 200):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ===== 范围归一化与匹配 =====

def normalize_scope(
    value: Any = None,
    *,
    bridge: str | None = None,
    part: str | None = None,
    abutment: str | None = None,
    range_name: str | None = None,
    interval: list[float] | tuple[float, float] | None = None,
) -> dict[str, Any]:
    """把 dict / 中文标签 / JSON 字符串归一为范围描述。

    归一结构：{bridge, part, abutment, range, interval:[lo,hi]}。
    任何缺省维度都允许为空——匹配时双方都声明的维度必须一致/覆盖。
    """
    scope: dict[str, Any] = {}
    if isinstance(value, dict):
        scope = dict(value)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    scope = dict(parsed)
            except json.JSONDecodeError:
                scope = {}
        if not scope:
            scope = _parse_scope_label(text)

    # 常见中文键名别名
    alias = {
        "桥梁": "bridge", "对应桥梁": "bridge", "bridge_name": "bridge",
        "部位": "part", "验收部位": "part", "部位类型": "part", "part_type": "part",
        "台位": "abutment", "桥台": "abutment", "abut": "abutment",
        "范围": "range", "证明范围": "range", "验收范围": "range", "要求范围": "range",
        "range_name": "range",
        "区间": "interval", "interval": "interval",
    }
    normalized: dict[str, Any] = {}
    for key, val in scope.items():
        target = alias.get(str(key), str(key))
        normalized[target] = val

    if bridge is not None:
        normalized["bridge"] = bridge
    if part is not None:
        normalized["part"] = part
    if abutment is not None:
        normalized["abutment"] = abutment
    if range_name is not None:
        normalized["range"] = range_name
    if interval is not None:
        normalized["interval"] = list(interval)

    # 文本里的“西台一半 / 东台一半”归一为半幅
    rng = str(normalized.get("range") or "").strip()
    if not rng:
        iv = normalized.get("interval")
        if iv and len(iv) == 2:
            lo, hi = float(iv[0]), float(iv[1])
            if abs(lo) < 1e-9 and abs(hi - 0.5) < 1e-9:
                rng = RANGE_WEST_HALF
            elif abs(lo - 0.5) < 1e-9 and abs(hi - 1.0) < 1e-9:
                rng = RANGE_EAST_HALF
            else:
                rng = RANGE_FULL
        else:
            rng = RANGE_FULL
    if "一半" in rng or "半幅" in rng:
        if ABUT_WEST in str(normalized.get("abutment") or "") or "西" in rng:
            rng = RANGE_WEST_HALF if "西" in rng or ABUT_WEST in str(normalized.get("abutment") or "") else rng
        if ABUT_EAST in str(normalized.get("abutment") or "") or "东" in rng:
            rng = RANGE_EAST_HALF
    normalized["range"] = rng

    iv = normalized.get("interval")
    if not (isinstance(iv, (list, tuple)) and len(iv) == 2):
        normalized["interval"] = list(RANGE_INTERVALS.get(rng, (0.0, 1.0)))
    else:
        normalized["interval"] = [float(iv[0]), float(iv[1])]

    for dim in ("bridge", "part", "abutment", "range"):
        if normalized.get(dim) is not None:
            normalized[dim] = str(normalized[dim]).strip()
    return normalized


def _parse_scope_label(text: str) -> dict[str, Any]:
    """解析 '滨江大桥/西台/桥面/全台' 或 '西台桥面（西半幅）' 一类标签。"""
    scope: dict[str, Any] = {}
    if PART_JOINT in text or "伸缩缝" in text:
        scope["part"] = PART_JOINT
    elif PART_DECK in text or "桥面" in text:
        scope["part"] = PART_DECK
    if ABUT_WEST in text:
        scope["abutment"] = ABUT_WEST
    elif ABUT_EAST in text:
        scope["abutment"] = ABUT_EAST
    if RANGE_WEST_HALF in text or ("西" in text and ("一半" in text or "半幅" in text)):
        scope["range"] = RANGE_WEST_HALF
    elif RANGE_EAST_HALF in text or ("东" in text and ("一半" in text or "半幅" in text)):
        scope["range"] = RANGE_EAST_HALF
    elif RANGE_FULL in text or "全台" in text:
        scope["range"] = RANGE_FULL
    # 桥梁名：去掉已识别的部位/台位/范围词与分隔符后剩余的第一段
    leftover = re.sub(r"伸缩缝|桥面|西台|东台|西半幅|东半幅|全台|一半|半幅|区间|范围|证明|验收|要求|[0-9.\-~Kk+mＭ ]+",
                      " ", text)
    tokens = [t.strip(" /·，,（）()") for t in re.split(r"[/·\s，,]+", leftover) if t.strip(" /·，,（）()")]
    if tokens:
        scope["bridge"] = tokens[0]
    return scope


def scope_label(scope: dict[str, Any] | None) -> str:
    if not scope:
        return "未指定范围"
    return "·".join(
        str(scope.get(key) or "")
        for key in ("bridge", "part", "abutment", "range")
        if scope.get(key)
    ) or "未指定范围"


def scope_interval(scope: dict[str, Any]) -> tuple[float, float]:
    iv = scope.get("interval")
    if isinstance(iv, (list, tuple)) and len(iv) == 2:
        return float(iv[0]), float(iv[1])
    return RANGE_INTERVALS.get(str(scope.get("range") or RANGE_FULL), (0.0, 1.0))


def scope_covers(cred_scope: dict[str, Any], need_scope: dict[str, Any]) -> tuple[bool, str]:
    """凭据证明范围是否覆盖方案所需范围。返回 (是否覆盖, 原因)。"""
    cred = normalize_scope(cred_scope)
    need = normalize_scope(need_scope)

    cb, nb = cred.get("bridge"), need.get("bridge")
    if cb and nb and cb != nb:
        return False, f"桥梁不一致：验收凭据针对「{cb}」，方案属于「{nb}」"

    cp, np_ = cred.get("part"), need.get("part")
    if cp and np_ and cp != np_:
        return False, f"部位凭据不匹配：「{cp}」的验收凭据不能用于「{np_}」部位的方案结案"

    ca, na = cred.get("abutment"), need.get("abutment")
    if ca and na and ca != na:
        return False, f"台位凭据不匹配：「{ca}」的合格结果不能替「{na}」的方案结案"

    ci = scope_interval(cred)
    ni = scope_interval(need)
    eps = 1e-9
    if ci[0] > ni[0] + eps or ci[1] < ni[1] - eps:
        return (
            False,
            f"证明范围不足：凭据仅证明 {scope_label(cred)}（纵向区间 {ci[0]:.2f}~{ci[1]:.2f}），"
            f"方案要求 {scope_label(need)}（区间 {ni[0]:.2f}~{ni[1]:.2f}）",
        )
    return True, "范围匹配"


def uncovered_intervals(need_scope: dict[str, Any], covered_scope: dict[str, Any]) -> list[tuple[float, float]]:
    """计算 need 区间未被 covered 覆盖的子区间。"""
    need = scope_interval(normalize_scope(need_scope))
    covered = scope_interval(normalize_scope(covered_scope))
    gaps: list[tuple[float, float]] = []
    if covered[0] > need[0] + 1e-9:
        gaps.append((need[0], min(covered[0], need[1])))
    if covered[1] < need[1] - 1e-9:
        gaps.append((max(covered[1], need[0]), need[1]))
    return [(round(lo, 4), round(hi, 4)) for lo, hi in gaps if hi - lo > 1e-6]


def gap_scope(need_scope: dict[str, Any], covered_scope: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[float, float]]]:
    """生成缺口范围描述（供补核单使用）。"""
    need = normalize_scope(need_scope)
    gaps = uncovered_intervals(need, covered_scope)
    gap = dict(need)
    if len(gaps) == 1:
        lo, hi = gaps[0]
        gap["interval"] = [lo, hi]
        if abs(lo - 0.5) < 1e-9 and abs(hi - 1.0) < 1e-9:
            gap["range"] = RANGE_EAST_HALF
        elif abs(lo) < 1e-9 and abs(hi - 0.5) < 1e-9:
            gap["range"] = RANGE_WEST_HALF
        else:
            gap["range"] = f"缺口区间{lo:.2f}~{hi:.2f}"
    elif gaps:
        gap["interval"] = list(gaps[0])
        gap["range"] = "；".join(f"{lo:.2f}~{hi:.2f}" for lo, hi in gaps)
    else:
        gap["interval"] = list(scope_interval(need))
        gap["range"] = need.get("range") or RANGE_FULL
    return gap, gaps


# ===== 领域引擎 =====

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS af_retests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    retest_no TEXT UNIQUE NOT NULL,
    event_key TEXT UNIQUE NOT NULL,
    bridge TEXT NOT NULL,
    part TEXT NOT NULL,
    abutment TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '合格',
    measurer TEXT DEFAULT '',
    measured_at TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT '已登记',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS af_bases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    basis_no TEXT UNIQUE NOT NULL,
    retest_no TEXT NOT NULL,
    bridge TEXT NOT NULL,
    part TEXT NOT NULL,
    abutment TEXT NOT NULL,
    signed_scope_json TEXT NOT NULL,
    effective_scope_json TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '合格',
    reviewer TEXT NOT NULL,
    signature TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '有效',
    correction_no TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS af_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_no TEXT UNIQUE NOT NULL,
    plan_label TEXT DEFAULT '',
    plan_title TEXT DEFAULT '',
    defect_no TEXT DEFAULT '',
    bridge TEXT NOT NULL,
    part TEXT NOT NULL,
    abutment TEXT NOT NULL,
    required_scope_json TEXT NOT NULL,
    repair_plan_id INTEGER,
    owner TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT '待验收',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS af_closures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    closure_no TEXT UNIQUE NOT NULL,
    plan_no TEXT NOT NULL,
    defect_no TEXT DEFAULT '',
    basis_no TEXT NOT NULL,
    request_key TEXT,
    operator TEXT DEFAULT '',
    stage TEXT NOT NULL DEFAULT '已受理',
    created_at TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    completed_repair_at TEXT DEFAULT '',
    finalized_at TEXT DEFAULT '',
    completion_evidence TEXT DEFAULT '',
    note TEXT DEFAULT '',
    replay_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS af_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    closure_no TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL,
    actor TEXT DEFAULT '',
    at TEXT NOT NULL,
    detail_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS af_consumptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumption_no TEXT UNIQUE NOT NULL,
    basis_no TEXT NOT NULL,
    plan_no TEXT NOT NULL,
    closure_no TEXT NOT NULL,
    request_key TEXT DEFAULT '',
    claimed_scope_json TEXT NOT NULL,
    consumed_scope_json TEXT NOT NULL,
    proven_scope_json TEXT,
    gap_scope_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(closure_no, basis_no)
);
CREATE TABLE IF NOT EXISTS af_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no TEXT UNIQUE NOT NULL,
    basis_no TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT DEFAULT '',
    before_scope_json TEXT NOT NULL,
    after_scope_json TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '已签发'
);
CREATE TABLE IF NOT EXISTS af_supplements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplement_no TEXT UNIQUE NOT NULL,
    source_closure_no TEXT NOT NULL,
    correction_no TEXT DEFAULT '',
    basis_no TEXT NOT NULL,
    plan_no TEXT NOT NULL,
    required_scope_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '待补核',
    retest_no TEXT DEFAULT '',
    reviewer TEXT DEFAULT '',
    signature TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT DEFAULT '',
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS af_idem (
    request_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_hash TEXT DEFAULT '',
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class AcceptanceFlow:
    """验收-关闭闭环引擎；一个实例对应一个 sqlite 库（默认与主仓库同库文件）。"""

    def __init__(self, db_path: str | Path | None = None, *, seed: bool = True):
        self.path = str(db_path) if db_path is not None else str(store.path)
        self._init_schema()
        if seed:
            self.seed_scenario()

    # ----- 基础设施 -----

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.path, timeout=15)
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _query(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self._query(sql, args)
        return rows[0] if rows else None

    @staticmethod
    def _loads(text: Any, default: Any = None) -> Any:
        if text is None or text == "":
            return default
        if isinstance(text, (dict, list)):
            return text
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return default

    @staticmethod
    def _dumps(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, default=str)

    def _add_event(self, conn: sqlite3.Connection, closure_no: str, event_type: str,
                   actor: str = "", detail: dict[str, Any] | None = None) -> None:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 AS next_seq FROM af_events WHERE closure_no=?",
            (closure_no,),
        ).fetchone()
        seq = row["next_seq"] if row else 1
        conn.execute(
            "INSERT INTO af_events (closure_no, seq, event_type, actor, at, detail_json) "
            "VALUES (?,?,?,?,?,?)",
            (closure_no, seq, event_type, actor, now_text(), self._dumps(detail or {})),
        )

    # ----- 行投影（中文字段，供通用模块接口与前端直接消费） -----

    def _retest_view(self, r: dict[str, Any]) -> dict[str, Any]:
        scope = self._loads(r.get("scope_json"), {}) or {}
        return {
            "id": r["id"],
            "status": r["status"],
            "复测编号": r["retest_no"],
            "物理事件号": r["event_key"],
            "对应桥梁": r["bridge"],
            "部位": r["part"],
            "台位": r["abutment"],
            "证明范围": scope_label(scope),
            "范围明细": scope,
            "复测结果": r["result"],
            "复测人": r["measurer"],
            "复测时间": r["measured_at"],
            "状态_明细": r["status"],
            "备注": r["note"],
            "created_at": r["created_at"],
            # 英文别名，便于程序化调用
            "retest_no": r["retest_no"], "event_key": r["event_key"],
            "bridge": r["bridge"], "part": r["part"], "abutment": r["abutment"],
            "scope": scope, "result": r["result"], "measurer": r["measurer"],
            "measured_at": r["measured_at"],
        }

    def _basis_view(self, r: dict[str, Any]) -> dict[str, Any]:
        signed = self._loads(r.get("signed_scope_json"), {}) or {}
        effective = self._loads(r.get("effective_scope_json"), {}) or {}
        return {
            "id": r["id"],
            "status": r["status"],
            "依据编号": r["basis_no"],
            "验收编号": r["basis_no"],
            "复测编号": r["retest_no"],
            "对应桥梁": r["bridge"],
            "验收部位": r["part"],
            "部位": r["part"],
            "台位": r["abutment"],
            "签字记载范围": scope_label(signed),
            "证明范围": scope_label(effective),
            "当前有效范围": effective,
            "原签字范围": signed,
            "验收结论": r["result"],
            "复核员": r["reviewer"],
            "原签字": r["signature"],
            "签字时间": r["signed_at"],
            "凭据状态": r["status"],
            "更正编号": r["correction_no"],
            "备注": r["note"],
            "created_at": r["created_at"],
            "basis_no": r["basis_no"], "retest_no": r["retest_no"],
            "reviewer": r["reviewer"], "signature": r["signature"],
            "signed_at": r["signed_at"], "result": r["result"],
            "effective_scope": effective, "signed_scope": signed,
            "correction_no": r["correction_no"],
        }

    def _plan_view(self, r: dict[str, Any]) -> dict[str, Any]:
        scope = self._loads(r.get("required_scope_json"), {}) or {}
        return {
            "id": r["id"],
            "status": r["status"],
            "方案编号": r["plan_no"],
            "方案代号": r["plan_label"],
            "方案名称": r["plan_title"],
            "病害编号": r["defect_no"],
            "对应桥梁": r["bridge"],
            "验收部位": r["part"],
            "台位": r["abutment"],
            "要求范围": scope_label(scope),
            "范围明细": scope,
            "维修方案id": r["repair_plan_id"],
            "责任人": r["owner"],
            "plan_no": r["plan_no"], "required_scope": scope,
        }

    def _closure_view(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": r["id"],
            "status": r["stage"],
            "关闭单号": r["closure_no"],
            "核销单号": r["closure_no"],
            "方案编号": r["plan_no"],
            "病害编号": r["defect_no"],
            "依据编号": r["basis_no"],
            "核销请求号": r["request_key"] or "",
            "办理人": r["operator"],
            "工序状态": r["stage"],
            "创建时间": r["created_at"],
            "受理时间": r["accepted_at"],
            "修复完成时间": r["completed_repair_at"],
            "核销时间": r["finalized_at"],
            "修复完成凭据": r["completion_evidence"],
            "重试次数": r["replay_count"],
            "备注": r["note"],
            "closure_no": r["closure_no"], "plan_no": r["plan_no"],
            "basis_no": r["basis_no"], "stage": r["stage"],
            "request_key": r["request_key"], "operator": r["operator"],
        }

    def _consumption_view(self, r: dict[str, Any]) -> dict[str, Any]:
        claimed = self._loads(r.get("claimed_scope_json"), {}) or {}
        consumed = self._loads(r.get("consumed_scope_json"), {}) or {}
        proven = self._loads(r.get("proven_scope_json"))
        gap = self._loads(r.get("gap_scope_json"))
        return {
            "id": r["id"],
            "消耗编号": r["consumption_no"],
            "凭据编号": r["basis_no"],
            "依据编号": r["basis_no"],
            "方案编号": r["plan_no"],
            "关闭单号": r["closure_no"],
            "核销请求号": r["request_key"] or "",
            "申报范围": scope_label(claimed),
            "实际消耗范围": scope_label(consumed),
            "更正后证明范围": scope_label(proven) if proven else scope_label(consumed),
            "范围缺口": scope_label(gap) if gap else "",
            "申报范围明细": claimed,
            "消耗范围明细": consumed,
            "证明范围明细": proven,
            "缺口范围明细": gap,
            "消耗时间": r["created_at"],
            "consumption_no": r["consumption_no"],
            "basis_no": r["basis_no"], "plan_no": r["plan_no"],
            "closure_no": r["closure_no"],
        }

    def _correction_view(self, r: dict[str, Any]) -> dict[str, Any]:
        before = self._loads(r.get("before_scope_json"), {}) or {}
        after = self._loads(r.get("after_scope_json"), {}) or {}
        return {
            "id": r["id"],
            "status": r["status"],
            "更正编号": r["correction_no"],
            "依据编号": r["basis_no"],
            "签发复核员": r["reviewer"],
            "更正原因": r["reason"],
            "原证明范围": scope_label(before),
            "更正后范围": scope_label(after),
            "原范围明细": before,
            "更正范围明细": after,
            "签发时间": r["issued_at"],
            "更正状态": r["status"],
            "correction_no": r["correction_no"], "basis_no": r["basis_no"],
        }

    def _supplement_view(self, r: dict[str, Any]) -> dict[str, Any]:
        required = self._loads(r.get("required_scope_json"), {}) or {}
        return {
            "id": r["id"],
            "status": r["status"],
            "补核单号": r["supplement_no"],
            "原关闭单号": r["source_closure_no"],
            "续办关闭单号": r["source_closure_no"],
            "更正编号": r["correction_no"],
            "依据编号": r["basis_no"],
            "方案编号": r["plan_no"],
            "补核范围": scope_label(required),
            "补核范围明细": required,
            "状态": r["status"],
            "补核复测编号": r["retest_no"],
            "补核复核员": r["reviewer"],
            "补核签字": r["signature"],
            "创建时间": r["created_at"],
            "办结时间": r["resolved_at"],
            "备注": r["note"],
            "supplement_no": r["supplement_no"],
            "source_closure_no": r["source_closure_no"],
            "closure_no": r["source_closure_no"],
        }

    # ----- 种子场景（与任务叙述的初始状态一致） -----

    def seed_scenario(self) -> None:
        """幂等灌入叙述场景：滨江大桥西台/东台、A/B 两份同部位待验收方案、
        西台一次合格复测与赵衡签字依据、东台独立签字复测、西台伸缩缝依据。"""
        ts = now_text()
        with self._txn() as conn:
            def ignore(sql: str, args: tuple[Any, ...]) -> None:
                conn.execute(f"INSERT OR IGNORE INTO {sql}", args)

            # 方案台账（A/B 同属西台桥面全台；C 属东台桥面；D 属西台伸缩缝）
            plans = [
                ("REPA-A", "A", "西台桥面铣刨重铺方案（方案A）", "DEFE-WX-01", "滨江大桥",
                 PART_DECK, ABUT_WEST, RANGE_FULL, [0.0, 1.0], 101, "周工"),
                ("REPA-B", "B", "西台桥面局部修补方案（方案B）", "DEFE-WX-02", "滨江大桥",
                 PART_DECK, ABUT_WEST, RANGE_FULL, [0.0, 1.0], 102, "周工"),
                ("REPA-C", "C", "东台桥面裂缝处治方案", "DEFE-ET-01", "滨江大桥",
                 PART_DECK, ABUT_EAST, RANGE_FULL, [0.0, 1.0], 103, "吴工"),
                ("REPA-D", "D", "西台伸缩缝止水带更换方案", "DEFE-WX-EJ", "滨江大桥",
                 PART_JOINT, ABUT_WEST, RANGE_FULL, [0.0, 1.0], 104, "周工"),
            ]
            for (no, label, title, defect, bridge, part, abut, rng, iv, rp_id, owner) in plans:
                scope = self._dumps({"bridge": bridge, "part": part, "abutment": abut,
                                     "range": rng, "interval": iv})
                ignore(
                    "af_plans (plan_no, plan_label, plan_title, defect_no, bridge, part, "
                    "abutment, required_scope_json, repair_plan_id, owner, status, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?, '待验收', ?)",
                    (no, label, title, defect, bridge, part, abut, scope, rp_id, owner, ts),
                )

            retests = [
                ("RT-WX-D-01", "PHYS-RET-WX-D-01-20261204", "滨江大桥", PART_DECK, ABUT_WEST,
                 {"bridge": "滨江大桥", "part": PART_DECK, "abutment": ABUT_WEST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "合格", "孙技师", "2026-12-04 09:30", "西台桥面竣工复测，一次物理复测"),
                ("RT-ET-D-01", "PHYS-RET-ET-D-01-20261205", "滨江大桥", PART_DECK, ABUT_EAST,
                 {"bridge": "滨江大桥", "part": PART_DECK, "abutment": ABUT_EAST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "合格", "孙技师", "2026-12-05 14:00", "东台桥面独立复测"),
                ("RT-WX-EJ-01", "PHYS-RET-WX-EJ-01-20261203", "滨江大桥", PART_JOINT, ABUT_WEST,
                 {"bridge": "滨江大桥", "part": PART_JOINT, "abutment": ABUT_WEST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "合格", "陈技师", "2026-12-03 10:15", "西台伸缩缝竣工复测"),
            ]
            for (no, event, bridge, part, abut, scope, result, measurer, at, note) in retests:
                ignore(
                    "af_retests (retest_no, event_key, bridge, part, abutment, scope_json, "
                    "result, measurer, measured_at, status, note, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?, '已登记合格', ?, ?)",
                    (no, event, bridge, part, abut, self._dumps(scope), result,
                     measurer, at, note, ts),
                )

            bases = [
                ("BAS-WX-D-01", "RT-WX-D-01", "滨江大桥", PART_DECK, ABUT_WEST,
                 {"bridge": "滨江大桥", "part": PART_DECK, "abutment": ABUT_WEST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "赵衡", "SIG-ZHAOHENG-20261205-WXD", "2026-12-05 16:20",
                 "西台桥面复测合格依据，复核员赵衡签字，可用于同部位 A、B 方案共同销项"),
                ("BAS-ET-D-01", "RT-ET-D-01", "滨江大桥", PART_DECK, ABUT_EAST,
                 {"bridge": "滨江大桥", "part": PART_DECK, "abutment": ABUT_EAST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "林岚", "SIG-LINLAN-20261206-ETD", "2026-12-06 10:05",
                 "东台桥面独立复测合格依据，复核员林岚签字"),
                ("BAS-WX-EJ-01", "RT-WX-EJ-01", "滨江大桥", PART_JOINT, ABUT_WEST,
                 {"bridge": "滨江大桥", "part": PART_JOINT, "abutment": ABUT_WEST,
                  "range": RANGE_FULL, "interval": [0.0, 1.0]},
                 "赵衡", "SIG-ZHAOHENG-20261204-WXEJ", "2026-12-04 17:40",
                 "西台伸缩缝复测合格依据，与桥面凭据分别使用"),
            ]
            for (no, retest, bridge, part, abut, scope, reviewer, sig, signed_at, note) in bases:
                scope_json = self._dumps(scope)
                ignore(
                    "af_bases (basis_no, retest_no, bridge, part, abutment, signed_scope_json, "
                    "effective_scope_json, result, reviewer, signature, signed_at, status, "
                    "correction_no, note, created_at) "
                    "VALUES (?,?,?,?,?,?,?, '合格', ?, ?, ?, '有效', '', ?, ?)",
                    (no, retest, bridge, part, abut, scope_json, scope_json,
                     reviewer, sig, signed_at, note, ts),
                )

    # ----- 查询 -----

    def list_retests(self) -> list[dict[str, Any]]:
        return [self._retest_view(r) for r in self._query(
            "SELECT * FROM af_retests ORDER BY id")]

    def get_retest(self, retest_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_retests WHERE retest_no=?", (retest_no,))
        return self._retest_view(r) if r else None

    def list_bases(self) -> list[dict[str, Any]]:
        return [self._basis_view(r) for r in self._query(
            "SELECT * FROM af_bases ORDER BY id")]

    def get_basis(self, basis_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_bases WHERE basis_no=?", (basis_no,))
        return self._basis_view(r) if r else None

    def list_plans(self) -> list[dict[str, Any]]:
        return [self._plan_view(r) for r in self._query(
            "SELECT * FROM af_plans ORDER BY id")]

    def get_plan(self, plan_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_plans WHERE plan_no=?", (plan_no,))
        return self._plan_view(r) if r else None

    def list_closures(self, *, plan_no: str | None = None, basis_no: str | None = None,
                      stage: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM af_closures WHERE 1=1"
        args: list[Any] = []
        if plan_no:
            sql += " AND plan_no=?"
            args.append(plan_no)
        if basis_no:
            sql += " AND basis_no=?"
            args.append(basis_no)
        if stage:
            sql += " AND stage=?"
            args.append(stage)
        sql += " ORDER BY id"
        return [self._closure_view(r) for r in self._query(sql, tuple(args))]

    def get_closure(self, closure_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_closures WHERE closure_no=?", (closure_no,))
        if not r:
            return None
        view = self._closure_view(r)
        view["events"] = [
            {
                "seq": e["seq"], "event_type": e["event_type"], "actor": e["actor"],
                "at": e["at"], "detail": self._loads(e["detail_json"], {}) or {},
            }
            for e in self._query(
                "SELECT * FROM af_events WHERE closure_no=? ORDER BY seq", (closure_no,))
        ]
        view["consumptions"] = [
            self._consumption_view(c) for c in self._query(
                "SELECT * FROM af_consumptions WHERE closure_no=? ORDER BY id", (closure_no,))
        ]
        view["supplements"] = [
            self._supplement_view(s) for s in self._query(
                "SELECT * FROM af_supplements WHERE source_closure_no=? ORDER BY id",
                (closure_no,))
        ]
        return view

    def list_corrections(self, *, basis_no: str | None = None) -> list[dict[str, Any]]:
        if basis_no:
            rows = self._query("SELECT * FROM af_corrections WHERE basis_no=? ORDER BY id",
                               (basis_no,))
        else:
            rows = self._query("SELECT * FROM af_corrections ORDER BY id")
        return [self._correction_view(r) for r in rows]

    def get_correction(self, correction_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_corrections WHERE correction_no=?", (correction_no,))
        return self._correction_view(r) if r else None

    def list_supplements(self, *, basis_no: str | None = None,
                         closure_no: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM af_supplements WHERE 1=1"
        args: list[Any] = []
        if basis_no:
            sql += " AND basis_no=?"
            args.append(basis_no)
        if closure_no:
            sql += " AND source_closure_no=?"
            args.append(closure_no)
        sql += " ORDER BY id"
        return [self._supplement_view(r) for r in self._query(sql, tuple(args))]

    def get_supplement(self, supplement_no: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM af_supplements WHERE supplement_no=?", (supplement_no,))
        return self._supplement_view(r) if r else None

    def ledger(self, *, basis_no: str | None = None, plan_no: str | None = None,
               closure_no: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM af_consumptions WHERE 1=1"
        args: list[Any] = []
        if basis_no:
            sql += " AND basis_no=?"
            args.append(basis_no)
        if plan_no:
            sql += " AND plan_no=?"
            args.append(plan_no)
        if closure_no:
            sql += " AND closure_no=?"
            args.append(closure_no)
        sql += " ORDER BY id"
        return [self._consumption_view(r) for r in self._query(sql, tuple(args))]

    # ----- JSON 主数据回写（维修方案 / 病害待办） -----

    def _update_json_row(self, module: str, key_field: str, key_value: str,
                         updates: dict[str, Any]) -> dict[str, Any] | None:
        """把闭环状态回写到既有 JSON 模块记录（repair_plan / defect_record）。

        ``store.edit`` 不 yield 记录列表；事务内活动快照通过 ``store.rows`` 取得，
        对该行的修改会在上下文退出时统一写回 modules 表。
        """
        with store.edit(module):
            records = store.rows(module)
            for row in records:
                if str(row.get(key_field, "")) == str(key_value):
                    row.update(updates)
                    return row
        return None

    def _sync_plan_status(self, plan_no: str, updates: dict[str, Any]) -> None:
        self._update_json_row("repair_plan", "方案编号", plan_no, updates)

    def _sync_defect_todo(self, defect_no: str, updates: dict[str, Any]) -> None:
        if not defect_no:
            return
        self._update_json_row("defect_record", "病害编号", defect_no, updates)

    def _link_plan_defect_ref(self, plan: dict[str, Any]) -> None:
        rp_id = plan.get("repair_plan_id")
        defect_no = plan.get("defect_no")
        if not rp_id or not defect_no:
            return
        defect = store.find_by_field("defect_record", "病害编号", defect_no)
        if defect:
            store.add_cross_ref("repair_plan", int(rp_id), "defect_record",
                                int(defect["id"]), "acceptance_closure")

    # ----- 1) 复测登记（物理事件，唯一计次） -----

    def register_retest(self, *, retest_no: str | None = None, event_key: str | None = None,
                        bridge: str, part: str, abutment: str, scope: Any = None,
                        result: str = "合格", measurer: str = "", measured_at: str = "",
                        note: str = "") -> dict[str, Any]:
        scope_norm = normalize_scope(scope, bridge=bridge, part=part, abutment=abutment)
        if not scope_norm.get("bridge") or not scope_norm.get("part") or not scope_norm.get("abutment"):
            return {"ok": False, "message": "复测必须明确对应桥梁、部位（桥面/伸缩缝）与台位（西台/东台）"}
        ts = now_text()
        retest_no = retest_no or f"RT-{datetime.now().strftime('%Y%m%d%H%M%S')}-{abs(hash((bridge, part, abutment, ts))) % 10000:04d}"
        event_key = event_key or retest_no

        existing = self._one(
            "SELECT * FROM af_retests WHERE retest_no=? OR event_key=?",
            (retest_no, event_key))
        if existing:
            return {"ok": True, "replayed": True,
                    "message": f"复测 {existing['retest_no']} 已登记，同一物理复测不重复计次",
                    "retest": self._retest_view(existing)}

        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_retests (retest_no, event_key, bridge, part, abutment, "
                "scope_json, result, measurer, measured_at, status, note, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (retest_no, event_key, scope_norm["bridge"], scope_norm["part"],
                 scope_norm["abutment"], self._dumps(scope_norm), result, measurer,
                 measured_at or ts, "已登记合格" if result == "合格" else "已登记",
                 note, ts),
            )
        retest = self.get_retest(retest_no)
        return {"ok": True, "replayed": False, "message": f"复测结果 {retest_no} 已登记（{result}）",
                "retest": retest}

    def mark_retest_qualified(self, retest_no: str) -> dict[str, Any]:
        retest = self.get_retest(retest_no)
        if not retest:
            return {"ok": False, "message": f"复测记录 {retest_no} 不存在"}
        with self._txn() as conn:
            conn.execute("UPDATE af_retests SET result='合格', status='已登记合格' WHERE retest_no=?",
                         (retest_no,))
        return {"ok": True, "message": f"复测 {retest_no} 已登记为合格", "retest": self.get_retest(retest_no)}

    # ----- 2) 复核签字形成合格依据 -----

    def sign_basis(self, *, retest_no: str, basis_no: str | None = None, reviewer: str,
                   signature: str | None = None, signed_at: str | None = None,
                   scope: Any = None, note: str = "") -> dict[str, Any]:
        retest = self.get_retest(retest_no)
        if not retest:
            return {"ok": False, "message": f"复测结果 {retest_no} 不存在，无法签认合格依据"}
        if retest["result"] != "合格":
            return {"ok": False, "message": f"复测 {retest_no} 结论为「{retest['result']}」，不能签署合格依据"}
        if not reviewer:
            return {"ok": False, "message": "复核员（签字人）不能为空"}

        if basis_no:
            existed = self.get_basis(basis_no)
            if existed:
                return {"ok": True, "replayed": True,
                        "message": f"合格依据 {basis_no} 已由 {existed['复核员']} 签字，原签字可核对",
                        "basis": existed}
        # 同一次物理复测只对应一份签字依据
        same_retest = self._one("SELECT * FROM af_bases WHERE retest_no=? ORDER BY id LIMIT 1",
                                (retest_no,))
        if same_retest:
            view = self._basis_view(same_retest)
            return {"ok": True, "replayed": True,
                    "message": f"复测 {retest_no} 已签过合格依据 {view['依据编号']}，不重复签发",
                    "basis": view}

        signed_scope = normalize_scope(scope, **{
            "bridge": retest["bridge"], "part": retest["part"], "abutment": retest["abutment"]})
        ts = signed_at or now_text()
        sig = signature or f"SIG-{re.sub(r'[^0-9A-Za-z一-鿿]+', '', reviewer)}-{ts.replace('-', '').replace(':', '').replace(' ', '')}"
        basis_no = basis_no or f"BAS-{retest_no.replace('RT-', '')}"

        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_bases (basis_no, retest_no, bridge, part, abutment, "
                "signed_scope_json, effective_scope_json, result, reviewer, signature, "
                "signed_at, status, correction_no, note, created_at) "
                "VALUES (?,?,?,?,?,?,?, '合格', ?, ?, ?, '有效', '', ?, ?)",
                (basis_no, retest_no, signed_scope["bridge"], signed_scope["part"],
                 signed_scope["abutment"], self._dumps(signed_scope), self._dumps(signed_scope),
                 reviewer, sig, ts, note, now_text()),
            )
        basis = self.get_basis(basis_no)
        # 分部验收结果回写关联病害待办：同范围方案对应的病害待办挂上可核对凭据
        self._writeback_acceptance_todos(basis)
        return {"ok": True, "replayed": False,
                "message": f"复核员 {reviewer} 已签署合格依据 {basis_no}（原签字 {sig}）",
                "basis": basis}

    def _writeback_acceptance_todos(self, basis: dict[str, Any]) -> None:
        """验收合格依据签署后，把同部位待验收方案关联病害的待办回写为“可核销”。"""
        for plan in self.list_plans():
            ok, _ = scope_covers(basis["effective_scope"], plan["required_scope"])
            if not ok:
                continue
            self._sync_defect_todo(plan["defect_no"], {
                "验收结果": "合格",
                "验收依据": basis["依据编号"],
                "验收复核员": basis["复核员"],
                "关闭待办状态": "待核销（已有合格分部验收凭据）",
            })
            self._sync_plan_status(plan["plan_no"], {
                "验收依据": basis["依据编号"],
                "方案状态": "已批准（待竣工验收核销）",
            })

    # ----- 3) 方案登记（自建场景用；种子方案已内置） -----

    def register_plan(self, *, plan_no: str, plan_label: str = "", plan_title: str = "",
                      defect_no: str = "", bridge: str, part: str, abutment: str,
                      required_scope: Any = None, repair_plan_id: int | None = None,
                      owner: str = "") -> dict[str, Any]:
        scope = normalize_scope(required_scope, bridge=bridge, part=part, abutment=abutment)
        if not plan_no or not scope.get("bridge") or not scope.get("part") or not scope.get("abutment"):
            return {"ok": False, "message": "方案编号与范围（桥梁/部位/台位）必填"}
        existing = self.get_plan(plan_no)
        if existing:
            return {"ok": True, "replayed": True, "message": f"方案 {plan_no} 已登记", "plan": existing}
        ts = now_text()
        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_plans (plan_no, plan_label, plan_title, defect_no, bridge, "
                "part, abutment, required_scope_json, repair_plan_id, owner, status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?, '待验收', ?)",
                (plan_no, plan_label, plan_title, defect_no, scope["bridge"], scope["part"],
                 scope["abutment"], self._dumps(scope), repair_plan_id, owner, ts),
            )
        return {"ok": True, "replayed": False, "message": f"待验收方案 {plan_no} 已登记",
                "plan": self.get_plan(plan_no)}

    # ----- 4) 核销请求（幂等受理 + 凭据消耗台账） -----

    def submit_writeoff(self, *, plan_no: str, basis_no: str,
                        request_key: str | None = None, operator: str = "",
                        remark: str = "") -> dict[str, Any]:
        plan = self.get_plan(plan_no)
        if not plan:
            return {"ok": False, "message": f"待验收方案 {plan_no} 不存在，请先登记方案"}
        basis = self.get_basis(basis_no)
        if not basis:
            return {"ok": False, "message": f"合格依据 {basis_no} 不存在"}
        if basis["status"] == BASIS_REVOKED:
            return {"ok": False, "message": f"依据 {basis_no} 已撤销，不能用于核销"}

        ok, reason = scope_covers(basis["effective_scope"], plan["required_scope"])
        if not ok:
            return {"ok": False, "message": reason, "rejected_scope": True}

        # 4.1 显式幂等键：回复中断重试时原样返回首次受理结果
        if request_key:
            idem = self._one("SELECT * FROM af_idem WHERE request_key=? AND kind='writeoff'",
                              (request_key,))
            if idem:
                snapshot = self._loads(idem["response_json"], {}) or {}
                closure_no = snapshot.get("ticket", {}).get("closure_no")
                if closure_no:
                    with self._txn() as conn:
                        conn.execute(
                            "UPDATE af_closures SET replay_count=replay_count+1 WHERE closure_no=?",
                            (closure_no,))
                        self._add_event(conn, closure_no, "重试回放", operator or "客户端重试",
                                        {"request_key": request_key, "note": "回复中断后重试，返回原受理单"})
                ticket = self.get_closure(closure_no) if closure_no else None
                return {**snapshot, "ok": True, "replayed": True,
                        "message": f"核销请求 {request_key} 已受理过，重试返回原关闭单 {closure_no}（幂等，不重复消耗）",
                        "ticket": ticket or snapshot.get("ticket")}

        # 4.2 自然幂等：同一方案对同一份依据已有关闭单（含无键重试）
        prior = self._one(
            "SELECT * FROM af_closures WHERE plan_no=? AND basis_no=? ORDER BY id DESC LIMIT 1",
            (plan_no, basis_no))
        if prior:
            closure_no = prior["closure_no"]
            with self._txn() as conn:
                conn.execute("UPDATE af_closures SET replay_count=replay_count+1 WHERE closure_no=?",
                             (closure_no,))
                self._add_event(conn, closure_no, "重试回放", operator or "客户端重试",
                                {"note": "同一核销申报重试，返回原受理单"})
            return {"ok": True, "replayed": True,
                    "message": f"方案 {plan_no} 对依据 {basis_no} 的核销已受理（单号 {closure_no}），重试不重复建单",
                    "ticket": self.get_closure(closure_no),
                    "consumption": self.ledger(closure_no=closure_no)[0:1] or None}

        # 4.3 首次受理：建关闭单 + 消耗台账
        seq_row = self._one("SELECT COUNT(*) AS n FROM af_closures WHERE plan_no=?", (plan_no,))
        seq = int(seq_row["n"]) + 1 if seq_row else 1
        label = plan.get("方案代号") or plan_no.replace("REPA-", "")
        closure_no = f"CLS-{label}-{seq:03d}"
        cons_no = f"CONS-{label}-{seq:03d}"
        ts = now_text()
        consumed_scope = basis["effective_scope"]  # 受理时点凭据有效范围快照
        claimed_scope = plan["required_scope"]

        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_closures (closure_no, plan_no, defect_no, basis_no, request_key, "
                "operator, stage, created_at, accepted_at, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (closure_no, plan_no, plan.get("病害编号", ""), basis_no, request_key,
                 operator, STAGE_ACCEPTED, ts, ts, remark),
            )
            conn.execute(
                "INSERT INTO af_consumptions (consumption_no, basis_no, plan_no, closure_no, "
                "request_key, claimed_scope_json, consumed_scope_json, proven_scope_json, "
                "gap_scope_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cons_no, basis_no, plan_no, closure_no, request_key or "",
                 self._dumps(claimed_scope), self._dumps(consumed_scope),
                 self._dumps(consumed_scope), None, ts),
            )
            self._add_event(conn, closure_no, "核销受理", operator or "病害关闭员",
                            {"basis_no": basis_no, "request_key": request_key,
                             "consumption_no": cons_no,
                             "consumed_scope": scope_label(consumed_scope)})
            if request_key:
                # 响应快照在事务内构造后写入幂等表
                ticket_view = self._closure_view(dict(conn.execute(
                    "SELECT * FROM af_closures WHERE closure_no=?", (closure_no,)).fetchone()))
                cons_view = self._consumption_view(dict(conn.execute(
                    "SELECT * FROM af_consumptions WHERE consumption_no=?", (cons_no,)).fetchone()))
                result_snapshot = {
                    "ok": True, "replayed": False,
                    "message": f"方案 {plan_no} 的核销请求已受理，关闭单 {closure_no}",
                    "ticket": ticket_view, "consumption": cons_view,
                }
                conn.execute(
                    "INSERT INTO af_idem (request_key, kind, payload_hash, response_json, created_at) "
                    "VALUES (?, 'writeoff', ?, ?, ?)",
                    (request_key, f"{plan_no}|{basis_no}", self._dumps(result_snapshot), ts),
                )

        ticket = self.get_closure(closure_no)
        consumption = self.ledger(closure_no=closure_no)[0]
        # 回写主数据待办
        self._sync_plan_status(plan_no, {
            "核销状态": STAGE_ACCEPTED, "关联关闭单": closure_no, "验收凭据": basis_no})
        self._sync_defect_todo(plan.get("病害编号", ""), {
            "关闭待办状态": f"核销已受理（{closure_no}）",
            "关联关闭单": closure_no, "验收依据": basis_no})
        self._link_plan_defect_ref(plan)
        return {"ok": True, "replayed": False,
                "message": f"方案 {plan_no} 的核销请求已受理，病害关闭单 {closure_no} 已建立；"
                           f"依据 {basis_no} 本次消耗范围：{scope_label(consumed_scope)}",
                "ticket": ticket, "consumption": consumption}

    # ----- 5) 病害关闭员提交修复完成（同样幂等） -----

    def submit_repair_completion(self, closure_no: str, *, request_key: str | None = None,
                                 operator: str = "", evidence: str = "",
                                 remark: str = "") -> dict[str, Any]:
        closure = self.get_closure(closure_no)
        if not closure:
            return {"ok": False, "message": f"关闭单 {closure_no} 不存在"}

        if request_key:
            idem = self._one("SELECT * FROM af_idem WHERE request_key=? AND kind='complete_repair'",
                             (request_key,))
            if idem:
                snapshot = self._loads(idem["response_json"], {}) or {}
                return {**snapshot, "ok": True, "replayed": True,
                        "message": f"修复完成提交 {request_key} 已处理过，重试返回原提交记录"}

        if closure["stage"] in (STAGE_REPAIR_DONE, STAGE_SUPPLEMENT, STAGE_CLOSED):
            with self._txn() as conn:
                conn.execute("UPDATE af_closures SET replay_count=replay_count+1 WHERE closure_no=?",
                             (closure_no,))
                self._add_event(conn, closure_no, "重试回放", operator or "关闭员",
                                 {"note": "修复完成提交响应未达，重试返回原记录"})
            return {"ok": True, "replayed": True,
                    "message": f"关闭单 {closure_no} 的修复完成已提交过（{closure['修复完成时间']}），不重复提交",
                    "ticket": self.get_closure(closure_no)}

        ts = now_text()
        detail = evidence or remark or "修复完成，附现场复测/影像凭据"
        with self._txn() as conn:
            conn.execute(
                "UPDATE af_closures SET stage=?, completed_repair_at=?, completion_evidence=? "
                "WHERE closure_no=?",
                (STAGE_REPAIR_DONE, ts, detail, closure_no))
            self._add_event(conn, closure_no, "修复完成提交", operator or closure["办理人"] or "病害关闭员",
                            {"evidence": detail})
            if request_key:
                ticket_view = self._closure_view(dict(conn.execute(
                    "SELECT * FROM af_closures WHERE closure_no=?", (closure_no,)).fetchone()))
                snapshot = {"ok": True, "replayed": False,
                            "message": f"关闭单 {closure_no} 的修复完成已提交", "ticket": ticket_view}
                conn.execute(
                    "INSERT INTO af_idem (request_key, kind, payload_hash, response_json, created_at) "
                    "VALUES (?, 'complete_repair', ?, ?, ?)",
                    (request_key, closure_no, self._dumps(snapshot), ts))

        self._sync_defect_todo(closure["病害编号"], {
            "关闭待办状态": f"修复完成已提交，待复核（{closure_no}）"})
        self._sync_plan_status(closure["方案编号"], {
            "修复完成凭据": detail, "核销状态": STAGE_REPAIR_DONE})
        return {"ok": True, "replayed": False,
                "message": f"关闭单 {closure_no} 的修复完成已提交，等待复核与补核",
                "ticket": self.get_closure(closure_no)}

    # ----- 6) 复核员签发更正：收窄范围 + 生成补核链 -----

    def issue_correction(self, *, basis_no: str, reviewer: str, corrected_scope: Any,
                         reason: str = "", correction_no: str | None = None,
                         issued_at: str | None = None) -> dict[str, Any]:
        basis = self.get_basis(basis_no)
        if not basis:
            return {"ok": False, "message": f"依据 {basis_no} 不存在"}
        if not reviewer:
            return {"ok": False, "message": "签发更正的复核员不能为空"}

        after = normalize_scope(corrected_scope, bridge=basis["对应桥梁"],
                                part=basis["验收部位"], abutment=basis["台位"])
        before = basis["原签字范围"]
        corr_no = correction_no or f"CORR-{basis_no.replace('BAS-', '')}"
        if self.get_correction(corr_no):
            return {"ok": False, "message": f"更正单 {corr_no} 已存在"}

        ts = issued_at or now_text()
        supplements: list[dict[str, Any]] = []
        affected_consumptions: list[dict[str, Any]] = []

        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_corrections (correction_no, basis_no, reviewer, reason, "
                "before_scope_json, after_scope_json, issued_at, status) "
                "VALUES (?,?,?,?,?,?,?, '已签发')",
                (corr_no, basis_no, reviewer, reason, self._dumps(before),
                 self._dumps(after), ts))
            conn.execute(
                "UPDATE af_bases SET effective_scope_json=?, status=?, correction_no=? "
                "WHERE basis_no=?",
                (self._dumps(after), BASIS_CORRECTED, corr_no, basis_no))

            for c_row in conn.execute(
                    "SELECT * FROM af_consumptions WHERE basis_no=? ORDER BY id", (basis_no,)).fetchall():
                cons = dict(c_row)
                plan = self.get_plan(cons["plan_no"])
                need_scope = plan["required_scope"] if plan else self._loads(cons["claimed_scope_json"], {})
                gap, gaps = gap_scope(need_scope, after)
                conn.execute(
                    "UPDATE af_consumptions SET proven_scope_json=?, gap_scope_json=? WHERE id=?",
                    (self._dumps(after), self._dumps(gap) if gaps else None, cons["id"]))
                cons_view = self._consumption_view(cons)
                cons_view["更正后证明范围"] = scope_label(after)
                cons_view["范围缺口"] = scope_label(gap) if gaps else ""
                affected_consumptions.append(cons_view)
                if not gaps:
                    continue  # 更正后范围仍覆盖该方案，无需补核

                sup_no = f"SUP-{cons['closure_no'][4:]}"
                existed_sup = conn.execute(
                    "SELECT * FROM af_supplements WHERE supplement_no=?", (sup_no,)).fetchone()
                if existed_sup:
                    supplements.append(self._supplement_view(dict(existed_sup)))
                    continue
                conn.execute(
                    "INSERT INTO af_supplements (supplement_no, source_closure_no, correction_no, "
                    "basis_no, plan_no, required_scope_json, status, created_at, note) "
                    "VALUES (?,?,?,?,?,?, '待补核', ?, ?)",
                    (sup_no, cons["closure_no"], corr_no, basis_no, cons["plan_no"],
                     self._dumps(gap), ts,
                     f"更正 {corr_no} 收窄依据证明范围，缺口 {scope_label(gap)}，"
                     f"由原关闭单 {cons['closure_no']} 继续补核"))
                self._add_event(conn, cons["closure_no"], "更正签发", reviewer,
                                {"correction_no": corr_no, "supplement_no": sup_no,
                                 "after_scope": scope_label(after), "gap_scope": scope_label(gap),
                                 "reason": reason})
                sup_row = conn.execute(
                    "SELECT * FROM af_supplements WHERE supplement_no=?", (sup_no,)).fetchone()
                supplements.append(self._supplement_view(dict(sup_row)))

        # 回写受影响病害待办
        for sup in supplements:
            self._sync_defect_todo(
                sup["方案编号"] and (self.get_plan(sup["方案编号"]) or {}).get("defect_no", ""),
                {"关闭待办状态": f"依据更正，待补核（{sup['补核单号']}）"})

        return {
            "ok": True,
            "message": f"复核员 {reviewer} 已签发更正 {corr_no}：{basis_no} 有效证明范围由"
                       f"「{scope_label(before)}」收窄为「{scope_label(after)}」；"
                       f"已为 {len(supplements)} 张原关闭单生成续办补核单",
            "correction": self.get_correction(corr_no),
            "basis": self.get_basis(basis_no),
            "supplements": supplements,
            "consumptions": affected_consumptions,
        }

    # ----- 7) 补核工序 -----

    def create_supplement(self, *, source_closure_no: str, basis_no: str, plan_no: str,
                           required_scope: Any, correction_no: str = "", note: str = "") -> dict[str, Any]:
        closure = self.get_closure(source_closure_no)
        if not closure:
            return {"ok": False, "message": f"原关闭单 {source_closure_no} 不存在"}
        gap = normalize_scope(required_scope)
        sup_no = f"SUP-{source_closure_no[4:]}-{datetime.now().strftime('%H%M%S')}"
        ts = now_text()
        with self._txn() as conn:
            conn.execute(
                "INSERT INTO af_supplements (supplement_no, source_closure_no, correction_no, "
                "basis_no, plan_no, required_scope_json, status, created_at, note) "
                "VALUES (?,?,?,?,?,?, '待补核', ?, ?)",
                (sup_no, source_closure_no, correction_no, basis_no, plan_no,
                 self._dumps(gap), ts, note))
            self._add_event(conn, source_closure_no, "生成补核单", "系统",
                            {"supplement_no": sup_no, "scope": scope_label(gap)})
        return {"ok": True, "message": f"补核单 {sup_no} 已建立，继续办理原关闭单 {source_closure_no}",
                "supplement": self.get_supplement(sup_no)}

    def register_supplement_retest(self, supplement_no: str, *, retest_no: str | None = None,
                                   event_key: str | None = None, result: str = "合格",
                                   measurer: str = "孙技师", scope: Any = None,
                                   measured_at: str = "") -> dict[str, Any]:
        sup = self.get_supplement(supplement_no)
        if not sup:
            return {"ok": False, "message": f"补核单 {supplement_no} 不存在"}
        if sup["补核复测编号"]:
            return {"ok": True, "replayed": True,
                    "message": f"补核复测 {sup['补核复测编号']} 已登记", "supplement": sup}
        gap_scope = sup["补核范围明细"]
        retest = self.register_retest(
            retest_no=retest_no or f"RT-SUP-{supplement_no.replace('SUP-', '')}",
            event_key=event_key or f"PHYS-{supplement_no}-{datetime.now().strftime('%Y%m%d')}",
            bridge=gap_scope.get("bridge", "滨江大桥"), part=gap_scope.get("part", ""),
            abutment=gap_scope.get("abutment", ""), scope=scope or gap_scope,
            result=result, measurer=measurer, measured_at=measured_at)
        if not retest["ok"]:
            return retest
        rt_no = retest["retest"]["复测编号"]
        with self._txn() as conn:
            conn.execute("UPDATE af_supplements SET retest_no=?, status=? WHERE supplement_no=?",
                         (rt_no, SUP_DOING, supplement_no))
            conn.execute("UPDATE af_closures SET stage=? WHERE closure_no=? AND stage!=?",
                         (STAGE_SUPPLEMENT, sup["原关闭单号"], STAGE_CLOSED))
            self._add_event(conn, sup["原关闭单号"], "补核复测登记", measurer,
                            {"supplement_no": supplement_no, "retest_no": rt_no,
                             "scope": scope_label(retest["retest"]["范围明细"])})
        return {"ok": True, "replayed": retest.get("replayed", False),
                "message": f"补核复测 {rt_no} 已登记（新的物理复测事件，覆盖缺口范围）",
                "supplement": self.get_supplement(supplement_no), "retest": retest["retest"]}

    def pass_supplement(self, supplement_no: str, *, reviewer: str = "赵衡",
                        signature: str | None = None) -> dict[str, Any]:
        sup = self.get_supplement(supplement_no)
        if not sup:
            return {"ok": False, "message": f"补核单 {supplement_no} 不存在"}
        if not sup["补核复测编号"]:
            return {"ok": False, "message": "补核复测尚未登记，不能签补核合格"}
        retest = self.get_retest(sup["补核复测编号"])
        if not retest or retest["result"] != "合格":
            return {"ok": False, "message": "补核复测结论非合格，不能签补核合格"}
        sig = signature or f"SIG-SUP-{supplement_no}-{reviewer}"
        ts = now_text()
        with self._txn() as conn:
            conn.execute(
                "UPDATE af_supplements SET status=?, reviewer=?, signature=?, resolved_at=? "
                "WHERE supplement_no=?",
                (SUP_PASSED, reviewer, sig, ts, supplement_no))
            self._add_event(conn, sup["原关闭单号"], "补核合格签字", reviewer,
                            {"supplement_no": supplement_no, "signature": sig})
        return {"ok": True, "message": f"补核单 {supplement_no} 经 {reviewer} 签认合格（签字 {sig}）",
                "supplement": self.get_supplement(supplement_no)}

    def complete_supplement(self, supplement_no: str) -> dict[str, Any]:
        sup = self.get_supplement(supplement_no)
        if not sup:
            return {"ok": False, "message": f"补核单 {supplement_no} 不存在"}
        if sup["status"] != SUP_PASSED:
            return {"ok": False, "message": f"补核单当前状态为「{sup['status']}」，须先签补核合格"}
        ts = now_text()
        with self._txn() as conn:
            conn.execute("UPDATE af_supplements SET status=?, resolved_at=? WHERE supplement_no=?",
                         (SUP_DONE, ts, supplement_no))
        return {"ok": True, "message": f"补核单 {supplement_no} 已办结，原关闭单可继续核销",
                "supplement": self.get_supplement(supplement_no)}

    # ----- 8) 从某张关闭单继续未核销工序 -----

    def _closure_coverage(self, closure: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
        """合并依据当前有效范围与已签合格补核复测范围，判断是否覆盖方案要求。"""
        plan = self.get_plan(closure["方案编号"])
        if not plan:
            return False, []
        need = plan["required_scope"]
        intervals: list[tuple[float, float]] = []
        evidences: list[dict[str, Any]] = []
        basis = self.get_basis(closure["依据编号"])
        if basis and basis["status"] != BASIS_REVOKED:
            iv = scope_interval(basis["effective_scope"])
            intervals.append(iv)
            evidences.append({"type": "basis", "no": basis["依据编号"], "scope": basis["当前有效范围"],
                              "interval": iv})
        for sup in closure.get("supplements", []):
            if sup["status"] in (SUP_PASSED, SUP_DONE) and sup["补核复测编号"]:
                rt = self.get_retest(sup["补核复测编号"])
                if rt:
                    iv = scope_interval(rt["scope"])
                    intervals.append(iv)
                    evidences.append({"type": "supplement_retest", "no": rt["复测编号"],
                                      "supplement_no": sup["补核单号"], "scope": rt["scope"],
                                      "interval": iv})
        # 合并区间
        if not intervals:
            return False, evidences
        intervals.sort()
        merged: list[list[float]] = [list(intervals[0])]
        for lo, hi in intervals[1:]:
            if lo <= merged[-1][1] + 1e-9:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        ni = scope_interval(need)
        covered = any(abs(m[0] - ni[0]) < 1e-9 and m[1] >= ni[1] - 1e-9 for m in merged) or \
            (merged and merged[0][0] <= ni[0] + 1e-9 and merged[-1][1] >= ni[1] - 1e-9)
        return covered, evidences

    def continuation_view(self, closure_no: str) -> dict[str, Any]:
        closure = self.get_closure(closure_no)
        if not closure:
            return {"ok": False, "message": f"关闭单 {closure_no} 不存在"}
        covered, evidences = self._closure_coverage(closure)
        pending_sups = [s for s in closure["supplements"] if s["status"] not in (SUP_PASSED, SUP_DONE)]
        if closure["stage"] == STAGE_CLOSED:
            next_action = "已办结"
        elif closure["stage"] == STAGE_ACCEPTED:
            next_action = "提交修复完成"
        elif pending_sups:
            next_action = "办理补核（登记补核复测并由复核员签合格）"
        elif not covered:
            next_action = "补齐缺口补核"
        else:
            next_action = "核销办结"
        return {
            "ok": True,
            "closure_no": closure_no,
            "next_action": next_action,
            "coverage_ready": covered,
            "evidences": evidences,
            "pending_supplements": pending_sups,
            "supplements": closure["supplements"],
        }

    def continue_closure(self, closure_no: str, *, actor: str = "") -> dict[str, Any]:
        view = self.continuation_view(closure_no)
        if not view.get("ok"):
            return view
        with self._txn() as conn:
            self._add_event(conn, closure_no, "继续办理", actor or "病害关闭员",
                             {"next_action": view["next_action"],
                              "coverage_ready": view["coverage_ready"]})
        closure = self.get_closure(closure_no)
        return {"ok": True,
                "message": f"已从关闭单 {closure_no} 继续未核销工序，下一步：{view['next_action']}",
                "ticket": closure, **{k: v for k, v in view.items() if k != "ok"}}

    # ----- 9) 核销办结：两份方案各自闭环 -----

    def finalize_closure(self, closure_no: str, *, request_key: str | None = None,
                         operator: str = "") -> dict[str, Any]:
        closure = self.get_closure(closure_no)
        if not closure:
            return {"ok": False, "message": f"关闭单 {closure_no} 不存在"}

        if request_key:
            idem = self._one("SELECT * FROM af_idem WHERE request_key=? AND kind='finalize'",
                              (request_key,))
            if idem:
                snapshot = self._loads(idem["response_json"], {}) or {}
                return {**snapshot, "ok": True, "replayed": True,
                        "message": f"办结请求 {request_key} 已处理过，重试返回原结果"}

        if closure["stage"] == STAGE_CLOSED:
            return {"ok": True, "replayed": True,
                    "message": f"关闭单 {closure_no} 已核销办结，方案责任已结清",
                    "ticket": closure}

        covered, evidences = self._closure_coverage(closure)
        if not covered:
            pending = [s["补核单号"] for s in closure["supplements"]
                       if s["status"] not in (SUP_PASSED, SUP_DONE)]
            return {"ok": False,
                    "message": f"关闭单 {closure_no} 的凭据范围尚不能覆盖方案要求；"
                               f"待办补核单：{('、'.join(pending) if pending else '需新建补核')}，"
                               f"补核合格后方可核销办结",
                    "pending_supplements": pending}

        ts = now_text()
        with self._txn() as conn:
            conn.execute("UPDATE af_closures SET stage=?, finalized_at=? WHERE closure_no=?",
                         (STAGE_CLOSED, ts, closure_no))
            for sup in conn.execute(
                    "SELECT supplement_no FROM af_supplements WHERE source_closure_no=? "
                    "AND status=?", (closure_no, SUP_PASSED)).fetchall():
                conn.execute("UPDATE af_supplements SET status=?, resolved_at=? WHERE supplement_no=?",
                             (SUP_DONE, ts, sup["supplement_no"]))
            self._add_event(conn, closure_no, "核销办结", operator or closure["办理人"] or "病害关闭员",
                            {"evidences": [e["no"] for e in evidences]})
            if request_key:
                ticket_view = self._closure_view(dict(conn.execute(
                    "SELECT * FROM af_closures WHERE closure_no=?", (closure_no,)).fetchone()))
                snapshot = {"ok": True, "replayed": False,
                            "message": f"关闭单 {closure_no} 已核销办结", "ticket": ticket_view}
                conn.execute(
                    "INSERT INTO af_idem (request_key, kind, payload_hash, response_json, created_at) "
                    "VALUES (?, 'finalize', ?, ?, ?)",
                    (request_key, closure_no, self._dumps(snapshot), ts))

        # 主数据闭环：维修方案竣工、病害待办关闭
        self._sync_plan_status(closure["方案编号"], {
            "status": "已竣工", "pending": False, "方案状态": "已竣工",
            "核销状态": STAGE_CLOSED, "竣工时间": ts, "关联关闭单": closure_no})
        self._sync_defect_todo(closure["病害编号"], {
            "status": "已修复", "pending": False, "关闭待办状态": "已关闭",
            "关联关闭单": closure_no})
        return {"ok": True, "replayed": False,
                "message": f"关闭单 {closure_no} 已办结：方案 {closure['方案编号']} 竣工、"
                           f"关联病害 {closure['病害编号']} 关闭；各方案责任独立结清",
                "ticket": self.get_closure(closure_no), "evidences": evidences}

    def apply_plan_completion(self, *, plan_no: str, basis_no: str,
                              request_key: str | None = None, operator: str = "",
                              evidence: str = "") -> dict[str, Any]:
        """供维修方案「竣工验收」动作调用：幂等受理核销 → 提交修复完成 → 办结。"""
        w = self.submit_writeoff(plan_no=plan_no, basis_no=basis_no,
                                 request_key=request_key, operator=operator)
        if not w["ok"]:
            return w
        ticket = w["ticket"]
        if ticket["stage"] == STAGE_ACCEPTED:
            c = self.submit_repair_completion(
                ticket["closure_no"], operator=operator,
                evidence=evidence or "随维修方案竣工验收提交修复完成凭据")
            if not c["ok"]:
                return c
        return self.finalize_closure(ticket["closure_no"], operator=operator)

    # ----- 10) 清单与溯源 -----

    def closure_listing(self) -> dict[str, Any]:
        closures = self.list_closures()
        items: list[dict[str, Any]] = []
        for c in closures:
            plan = self.get_plan(c["方案编号"])
            items.append({
                **c,
                "方案名称": plan["方案名称"] if plan else "",
                "范围": plan["要求范围"] if plan else "",
                "责任已办结": c["工序状态"] == STAGE_CLOSED,
                "补核单": [s["补核单号"] for s in c.get("supplements", [])],
            })
        summary = {
            "方案总数": len(self.list_plans()),
            "关闭单总数": len(closures),
            "已受理": sum(1 for c in closures if c["stage"] == STAGE_ACCEPTED),
            "修复完成已提交": sum(1 for c in closures if c["stage"] == STAGE_REPAIR_DONE),
            "补核中": sum(1 for c in closures if c["stage"] == STAGE_SUPPLEMENT),
            "已核销": sum(1 for c in closures if c["stage"] == STAGE_CLOSED),
            "待补核单": sum(1 for s in self.list_supplements() if s["status"] == SUP_WAIT),
            "物理复测事件数": len(self.list_retests()),
            "合格依据数": len(self.list_bases()),
            "凭据消耗次数": len(self.ledger()),
        }
        return {"ok": True, "summary": summary, "items": items}

    def trace_basis(self, basis_no: str) -> dict[str, Any]:
        basis = self.get_basis(basis_no)
        if not basis:
            return {"ok": False, "message": f"依据 {basis_no} 不存在"}
        retest = self.get_retest(basis["复测编号"])
        consumptions = self.ledger(basis_no=basis_no)
        closures = [self.get_closure(c["关闭单号"]) for c in self.list_closures(basis_no=basis_no)]
        corrections = self.list_corrections(basis_no=basis_no)
        supplements = self.list_supplements(basis_no=basis_no)
        return {
            "ok": True,
            "basis": basis,
            "retest": retest,
            "signature_audit": {
                "依据编号": basis["依据编号"],
                "对应复测编号": basis["复测编号"],
                "物理复测事件号": retest["物理事件号"] if retest else None,
                "物理复测计次": 1 if retest else 0,
                "原签字复核员": basis["复核员"],
                "原签字": basis["原签字"],
                "签字时间": basis["签字时间"],
                "对应方案": [
                    {"方案编号": c["方案编号"], "关闭单号": c["关闭单号"]}
                    for c in consumptions
                ],
            },
            "corrections": corrections,
            "consumptions": consumptions,
            "closures": closures,
            "supplement_chains": supplements,
            "message": f"依据 {basis_no} 溯源：原签字 {basis['原签字']}（{basis['复核员']}），"
                       f"已被 {len(consumptions)} 份方案消耗，物理复测计 1 次",
        }

    def trace_closure(self, closure_no: str) -> dict[str, Any]:
        closure = self.get_closure(closure_no)
        if not closure:
            return {"ok": False, "message": f"关闭单 {closure_no} 不存在"}
        basis_trace = self.trace_basis(closure["依据编号"])
        view = self.continuation_view(closure_no)
        return {
            "ok": True,
            "closure": closure,
            "continuation": {k: v for k, v in view.items() if k != "ok"},
            "basis_trace": basis_trace if basis_trace.get("ok") else None,
            "message": f"关闭单 {closure_no} 全链：受理→修复完成→更正补核→核销",
        }

    def chain_trace(self, *, basis_no: str | None = None, closure_no: str | None = None,
                    plan_no: str | None = None) -> dict[str, Any]:
        if closure_no:
            return self.trace_closure(closure_no)
        if basis_no:
            return self.trace_basis(basis_no)
        if plan_no:
            closures = self.list_closures(plan_no=plan_no)
            if not closures:
                plan = self.get_plan(plan_no)
                return {"ok": True, "plan": plan, "closures": [],
                        "message": f"方案 {plan_no} 尚未提交核销"}
            return self.trace_closure(closures[-1]["关闭单号"])
        return {"ok": False, "message": "请提供 basis_no / closure_no / plan_no 之一"}

    def scenario_snapshot(self) -> dict[str, Any]:
        star = self.trace_basis("BAS-WX-D-01")
        east = self.trace_basis("BAS-ET-D-01")
        return {
            "ok": True,
            "bridge": {"桥梁编号": "BRID-005", "桥梁名称": "滨江大桥",
                       "说明": "西台/东台两岸桥台；桥面与伸缩缝部位分别验收"},
            "plans": self.list_plans(),
            "retests": self.list_retests(),
            "bases": self.list_bases(),
            "closure_listing": self.closure_listing(),
            "corrections": self.list_corrections(),
            "supplements": self.list_supplements(),
            "ledger": self.ledger(),
            "west_deck_chain": star,
            "east_deck_chain": east,
            "isolation_rules": [
                "西台依据不能替东台方案结案",
                "桥面依据不能用于伸缩缝方案，反之亦然",
                "更正仅收窄被更正依据的范围，不撤下东台独立复测",
                "同一物理复测跨 A/B 只计一次，每份方案各有独立关闭单",
            ],
        }


# 进程级单例：路由与通用服务共享同一份持久化闭环数据
flow = AcceptanceFlow()
