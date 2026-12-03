# 高速绿通查验复核入口实验运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m tollappeal init-db --force
PYTHONPATH=src python3 -m tollappeal status
PYTHONPATH=src python3 -m tollappeal route-appeal --query "活鱼水车申诉 水产" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m tollappeal demo-dirty
```

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18250/healthz
curl -s http://127.0.0.1:18250/routes
docker compose restart
curl -s http://127.0.0.1:18250/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/appeals` 获取新回执。熔断跳闸/复位（切回对照）与政策停办也会推进 `restriction` 世代，使受影响旧回执立即失效。
- **SQLite 路径覆盖**：通过环境变量 `TOLLAPPEAL_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。

## 5. 分域熔断与实验臂约束

- **护栏按路段统计**：SRM 失衡与失败率护栏按 `plaza_region` 分域计算（遥测摘要 `guardrail.scope_region`）。查询带 `zone` 时仅评估该路段；护栏越界自动跳闸只写该路段开关，其他路段维持正常分流，避免共享入口把故障扩散或全网停摆。
- **手动分域/全局开关**：`POST /api/v1/breaker/trip` 与 `/reset` 携带 `region` 只作用于该路段；不携带 `region` 写全局开关，影响全部路段。`GET /healthz` 的 `breaker_states` 列出全部开关及其作用域。
- **熔断不越权**：熔断后强制对照臂，严格按通道自身臂归属过滤；若本区对照通道也被政策停办，返回空清单与 `TOL_BREAKER_NO_CONTROL_ENTRY`，绝不兜底露出实验组入口。
- **通道臂确定性**：通道臂是通道稳定属性（种子装载与增量发布均写入 `extra_meta.arm`，缺失时按 `layer+lane_id` 哈希兜底）。同一通道无论经种子装载还是增量发布，参与分流都归入同一实验臂，不随请求主体漂移。

```bash
# 仅对华东主线手动熔断/复位，不影响西南等其他路段
curl -s -X POST http://127.0.0.1:18250/api/v1/breaker/trip \
  -H 'Content-Type: application/json' \
  -d '{"region":"华东主线","reason":"OPS_HOLD_EAST","at":"2026-12-02T12:00:00Z"}'
curl -s -X POST http://127.0.0.1:18250/api/v1/breaker/reset \
  -H 'Content-Type: application/json' -d '{"region":"华东主线"}'
```
