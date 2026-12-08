<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">桥梁健康监测智能分析系统</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">桥梁工程师、检测技师和结构分析师共同监测桥梁健康状态，采集传感器数据，AI模型分析结构损伤趋势后按规范生成评估报告。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "桥梁档案", path: "/bridge_register" }, { label: "传感器部署", path: "/sensor_deploy" }, { label: "应变数据", path: "/strain_data" }, { label: "振动数据", path: "/vibration_data" }, { label: "位移监测", path: "/displacement_data" }, { label: "巡检任务", path: "/inspection_task" }, { label: "病害记录", path: "/defect_record" }, { label: "维修方案", path: "/repair_plan" }, { label: "复测结果", path: "/retest_result" }, { label: "分部验收", path: "/acceptance_record" }, { label: "病害关闭单", path: "/closure_order" }, { label: "验收更正单", path: "/correction_order" }, { label: "补核单", path: "/supplement_order" }, { label: "凭据消耗台账", path: "/consumption_ledger" }, { label: "荷载试验", path: "/load_test" }, { label: "腐蚀监测", path: "/corrosion_monitor" }, { label: "索力监测", path: "/cable_force" }, { label: "温度监测", path: "/temperature_monitor" }, { label: "预应力监测", path: "/tendon_monitor" }, { label: "损伤预测", path: "/damage_predict" }, { label: "支座监测", path: "/bearing_monitor" }, { label: "风振监测", path: "/wind_monitor" }, { label: "伸缩缝监测", path: "/expansion_joint" }, { label: "裂缝监测", path: "/crack_monitor" }, { label: "AI模型配置", path: "/ai_model_config" }, { label: "报告生成", path: "/report_generate" }]
</script>
