"""业务路由汇总。

注意注册顺序：验收闭环路由带有固定前缀 /api/acceptance 且包含 /scenario、/closures
等两段路径，必须先于通用资源路由的 ``/{module}/{entry_id}`` 注册，否则会被当成
entry_id 为字符串的详情请求而产生 422。
"""

from app.routers import acceptance, cross_ref, resource

ROUTERS = [acceptance, resource, cross_ref]
