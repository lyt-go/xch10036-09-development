"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.bridge_register import BridgeRegisterService
from app.services.sensor_deploy import SensorDeployService
from app.services.strain_data import StrainDataService
from app.services.vibration_data import VibrationDataService
from app.services.displacement_data import DisplacementDataService
from app.services.inspection_task import InspectionTaskService
from app.services.defect_record import DefectRecordService
from app.services.repair_plan import RepairPlanService
from app.services.load_test import LoadTestService
from app.services.corrosion_monitor import CorrosionMonitorService
from app.services.cable_force import CableForceService
from app.services.temperature_monitor import TemperatureMonitorService
from app.services.tendon_monitor import TendonMonitorService
from app.services.damage_predict import DamagePredictService
from app.services.bearing_monitor import BearingMonitorService
from app.services.wind_monitor import WindMonitorService
from app.services.expansion_joint import ExpansionJointService
from app.services.crack_monitor import CrackMonitorService
from app.services.ai_model_config import AiModelConfigService
from app.services.report_generate import ReportGenerateService
from app.services.acceptance_modules import (
    RetestResultService,
    AcceptanceRecordService,
    ClosureOrderService,
    CorrectionOrderService,
    SupplementOrderService,
    ConsumptionLedgerService,
)

# 验收闭环台账服务实例（别名键与业务叙述中的叫法保持一致，共用同一引擎）
retest_result_service = RetestResultService()
acceptance_record_service = AcceptanceRecordService()
closure_order_service = ClosureOrderService()
correction_order_service = CorrectionOrderService()
supplement_order_service = SupplementOrderService()
consumption_ledger_service = ConsumptionLedgerService()

SERVICES: dict[str, BaseModuleService] = {
    "bridge_register": BridgeRegisterService(),
    "sensor_deploy": SensorDeployService(),
    "strain_data": StrainDataService(),
    "vibration_data": VibrationDataService(),
    "displacement_data": DisplacementDataService(),
    "inspection_task": InspectionTaskService(),
    "defect_record": DefectRecordService(),
    "repair_plan": RepairPlanService(),
    "load_test": LoadTestService(),
    "corrosion_monitor": CorrosionMonitorService(),
    "cable_force": CableForceService(),
    "temperature_monitor": TemperatureMonitorService(),
    "tendon_monitor": TendonMonitorService(),
    "damage_predict": DamagePredictService(),
    "bearing_monitor": BearingMonitorService(),
    "wind_monitor": WindMonitorService(),
    "expansion_joint": ExpansionJointService(),
    "crack_monitor": CrackMonitorService(),
    "ai_model_config": AiModelConfigService(),
    "report_generate": ReportGenerateService(),
    # ===== 竣工分部验收与病害关闭闭环 =====
    "retest_result": retest_result_service,
    "retest": retest_result_service,
    "复测结果": retest_result_service,
    "acceptance_record": acceptance_record_service,
    "acceptance_basis": acceptance_record_service,
    "分部验收记录": acceptance_record_service,
    "closure_order": closure_order_service,
    "disease_closure": closure_order_service,
    "closure_list": closure_order_service,
    "病害关闭单": closure_order_service,
    "correction_order": correction_order_service,
    "basis_correction": correction_order_service,
    "更正单": correction_order_service,
    "supplement_order": supplement_order_service,
    "recheck_order": supplement_order_service,
    "补核单": supplement_order_service,
    "consumption_ledger": consumption_ledger_service,
    "basis_consumption": consumption_ledger_service,
    "消耗台账": consumption_ledger_service,
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
