# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 租约登记的时区迁移

旧版租约表只有 `YYYY-MM-DD HH:MM` 墙上时间，到期判断依赖服务器时区。`/api/lease` 把可核实的旧记录迁移成带时区时刻，旧字段和旧任务号查询保持不变：

```sh
curl -X POST http://127.0.0.1:8000/api/lease/migrate
curl http://127.0.0.1:8000/api/lease/by-task/TASK-20251201-002
```

- 有 `派发秒数` 的记录按“派发秒数 + 租约时长”确定 `到期秒数`，时区由墙上时间与派发秒数的偏移核实并记录。
- 只有墙上时间但登记了 `时区` 的记录按该时区换算；当地时间在夏令时回拨处对应两个实际时点时返回 `尚缺依据` 与两个候选秒数，不按服务器当前时区挑一个。
- 两项都没有的存量单保持原样，`时间迁移状态` 为 `待补证`，`effective_expiry_seconds` 为空；续约和回执返回 409 并列出 `missing`。
- `POST /api/lease/evidence` 补证派发秒数或时区后，才能续办。
- `POST /api/lease/renew` 以“续约基准 + 目标到期秒数”幂等：写成功但回包丢失后恢复同一次续约只返回原轮次，不会再加时长。续约基准必须是本租约已登记的有效轮次边界。
- `POST /api/lease/ack` 按本租约自己的 `到期秒数` 与有效轮次核验，墙上时间相同的另一条租约不会继承别人的延长。

