# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

租期、换班交接和完成判定由 `backend/app/lease_rules.py` 统一提供，实际队列与 `dispatch_lease` 登记确认共用同一份规则。换班后可用原投递号找回投递库中的真实交接：

```sh
# 只读核对：投递库事实 + 登记端同号确认
curl http://127.0.0.1:8000/api/dispatch/handoff/RADIO-017
# 办理接续：按投递号、领取方、到期时刻核验后消费已办结结果并登记一次
curl -X POST http://127.0.0.1:8000/api/dispatch/handoff -H 'Content-Type: application/json' \
  -d '{"reference":"RADIO-017","worker":"node-01","expires":1699999999.0}'
```

接续只消费投递库中已经办结的真实结果；甲的原 token 到期或乙已接手后再交回，`/ack` 与新入口 `/jobs/{id}/complete` 同样返回 HTTP 409，已办结的确认重发仍找回同一回执。登记库暂时不可用时，接续依据投递库事实返回 `已完成`（`registry.synced=false`），且 `claimable=false`、`requeued=false` 表明该笔没有再次进入领取。

