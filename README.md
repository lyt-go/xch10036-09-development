# 桥梁健康监测智能分析系统

桥梁工程师、检测技师和结构分析师共同监测桥梁健康状态，采集传感器数据，AI模型分析结构损伤趋势后按规范生成评估报告。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 桥梁档案 | `bridge_register` | 桥梁档案 | 桥梁编号、桥梁名称、结构类型 |
| 传感器部署 | `sensor_deploy` | 传感器档案 | 传感器编号、传感器类型、安装位置 |
| 应变数据 | `strain_data` | 应变记录 | 记录编号、传感器编号、应变值 |
| 振动数据 | `vibration_data` | 振动记录 | 记录编号、传感器编号、振动频率 |
| 位移监测 | `displacement_data` | 位移记录 | 记录编号、传感器编号、水平位移 |
| 巡检任务 | `inspection_task` | 巡检任务 | 任务编号、对应桥梁、巡检类型 |
| 病害记录 | `defect_record` | 病害记录 | 病害编号、对应桥梁、病害类型 |
| 维修方案 | `repair_plan` | 维修方案 | 方案编号、对应病害、维修工艺 |
| 荷载试验 | `load_test` | 试验记录 | 试验编号、对应桥梁、试验类型 |
| 腐蚀监测 | `corrosion_monitor` | 腐蚀记录 | 记录编号、对应桥梁、检测部位 |
| 索力监测 | `cable_force` | 索力记录 | 记录编号、对应桥梁、拉索编号 |
| 温度监测 | `temperature_monitor` | 温度记录 | 记录编号、对应桥梁、测点位置 |
| 预应力监测 | `tendon_monitor` | 预应力记录 | 记录编号、对应桥梁、钢束编号 |
| 损伤预测 | `damage_predict` | 预测结果 | 预测编号、对应桥梁、预测模型 |
| 支座监测 | `bearing_monitor` | 支座记录 | 记录编号、对应桥梁、支座编号 |
| 风振监测 | `wind_monitor` | 风振记录 | 记录编号、对应桥梁、风速值 |
| 伸缩缝监测 | `expansion_joint` | 伸缩缝记录 | 记录编号、对应桥梁、缝编号 |
| 裂缝监测 | `crack_monitor` | 裂缝记录 | 记录编号、对应桥梁、裂缝位置 |
| AI模型配置 | `ai_model_config` | 模型配置 | 模型编号、模型名称、预测目标 |
| 报告生成 | `report_generate` | 评估报告 | 报告编号、对应桥梁、报告类型 |

## 竣工分部验收与病害关闭闭环

维修方案竣工前必须具备**与实际部位一致的分部验收记录**，验收凭据来自已登记合格、
经复核员签字的**复测结果**。该闭环在通用资源路由之外提供领域引擎
`backend/app/services/acceptance_flow.py`（sqlite 持久化，表前缀 `af_`）与专用路由
`/api/acceptance`，并把六个台账同时注册为通用模块（可经 `/api/<module>` 列表/登记/动作）：

| 模块 key | 业务对象 | 说明 |
| --- | --- | --- |
| `retest_result` | 复测结果 | 一次物理复测一条事件（`物理事件号` 唯一），成功的物理复测只计一次 |
| `acceptance_record` | 分部验收记录 / 合格依据 | 复核员对合格复测签字，保存原签字；同部位多份方案可共用 |
| `closure_order` | 病害关闭单（核销单） | 一份方案一张单；核销请求支持幂等键，中断重试返回原受理单 |
| `correction_order` | 更正单 | 复核员收窄依据证明范围（如只证明西台一半），只作用于被更正依据 |
| `supplement_order` | 补核单 | 指回原已受理关闭单（`原关闭单号`），登记缺口复测并签合格后续办 |
| `consumption_ledger` | 凭据消耗台账 | 自动生成的消耗流水：申报范围、实际消耗范围、更正后证明范围、缺口 |

核心不变量：

- **部位/台位严格匹配**：桥面与伸缩缝各用各的凭据；西台合格不能替东台结案，
  桥面凭据不能用于伸缩缝方案（`scope_covers` 做桥梁/部位/台位/纵向区间四层校验）。
- **一份依据、多份方案、各结各的责任**：西台一次复测签字的 `BAS-WX-D-01`
  同时支撑 `REPA-A`、`REPA-B` 两份同部位待验收方案；每张关闭单各有消耗记录，
  但原始物理复测事件始终只有一条，重试不重复建单、不重复消耗。
- **中断重试幂等**：`POST /api/acceptance/writeoff` 传同一 `request_key`
  （或同方案同依据的自然重试）返回原关闭单与首次回执；修复完成提交同样幂等。
- **更正与补核可溯源**：更正签发后，受影响的原关闭单自动生成补核单；
  `GET /api/acceptance/trace?basis_no=...`、`/closures/{no}/trace`
  可查到“原已受理关闭单 ← 补核单”的续办链、原签字与真正消耗的范围。
- **更正不跨台位**：西台更正不撤下东台独立签字依据 `BAS-ET-D-01`（林岚签字）。

内置叙述场景（种子数据，桥梁 `BRID-005 滨江大桥`）：

- 西台桥面：复测 `RT-WX-D-01`（赵衡签字依据 `BAS-WX-D-01`）→ 方案 `REPA-A`/`REPA-B`；
- 东台桥面：独立复测 `RT-ET-D-01`（林岚签字依据 `BAS-ET-D-01`）→ 方案 `REPA-C`；
- 西台伸缩缝：`RT-WX-EJ-01` / `BAS-WX-EJ-01` → 方案 `REPA-D`。

典型编排（也可直接运行 `backend/tests/test_acceptance_closure.py` 查看完整断言）：

```bash
# 场景快照（含全部种子实体与链条）
curl http://127.0.0.1:8000/api/acceptance/scenario
# A 提交核销（带幂等键；响应中断后用同一键重试）
curl -X POST http://127.0.0.1:8000/api/acceptance/writeoff \
  -H 'Content-Type: application/json' \
  -d '{"方案编号":"REPA-A","依据编号":"BAS-WX-D-01","核销请求号":"KEY-A-1","办理人":"马磊"}'
# B 用同一份依据申报
curl -X POST http://127.0.0.1:8000/api/acceptance/writeoff \
  -H 'Content-Type: application/json' \
  -d '{"方案编号":"REPA-B","依据编号":"BAS-WX-D-01","核销请求号":"KEY-B-1"}'
# 复核员签发范围更正（只证明西半幅）→ 自动生成 A/B 补核单
curl -X POST http://127.0.0.1:8000/api/acceptance/corrections \
  -H 'Content-Type: application/json' \
  -d '{"依据编号":"BAS-WX-D-01","签发复核员":"沈括","更正后范围":{"range":"西半幅","interval":[0,0.5]},"更正原因":"定位依据只覆盖西台一半"}'
# 溯源：原关闭单由哪张补核单续办、实际消耗哪个范围
curl 'http://127.0.0.1:8000/api/acceptance/trace?basis_no=BAS-WX-D-01'
```

闭环测试：`cd backend && .venv/bin/python -m pytest tests/test_acceptance_closure.py -q`
（15 个用例覆盖完整时间线、HTTP 幂等、跨部位隔离与隔离库迷你链；全量 `pytest tests/`
为 83 个用例全部通过。）

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
