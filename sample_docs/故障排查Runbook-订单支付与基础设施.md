# 故障排查 Runbook：订单、支付与基础设施

> 适用对象：值班研发、SRE 与平台工程师。排查原则：**先看指标与时间窗、再看错误日志、再核对最近变更与开关，最后验证回滚方案**；任何回滚、重启、清理操作必须人工确认后执行。

## 通用排查步骤

1. 确认受影响服务、开始时间与影响范围（错误率、P95 延迟、QPS、依赖变更）。
2. 查询该服务最近 15 分钟健康指标，判断是否异常（错误率是否显著高于基线、延迟是否超过 2 倍基线、资源使用率是否接近上限）。
3. 按 `ERROR` 级别或关键错误词查询最近 15–30 分钟日志，记录报错特征与首次出现时间。
4. 查询最近 120 分钟内的发布、配置、Feature Flag 与数据库变更（变更单 CHG 编号与回滚方案）。
5. 对照历史故障与 Runbook，评估回滚或降级；高风险操作（回滚、重启、清理日志）需人工审批。
6. 需要建故障工单时使用 P1（核心业务不可用）/ P2（部分受损）/ P3（低影响）分级并附证据。

## 订单服务（order-service）

- 典型现象：创建订单接口 5xx 激增、错误日志出现 `inventory lock timeout`、`InventoryLockException` 或 `inventory.lock.v2`。
- 排查要点：
  1. 检查最近 30 分钟是否有 `inventory.lock.v2` 开关变更或放量调整；
  2. 检查 Redis 锁等待、重试队列深度与连接池指标；
  3. 若错误与开关变更时间吻合，优先回滚 `inventory.lock.v2` 放量至 10%（参考变更单 CHG-2041 的回滚方案），观察 5 分钟错误率是否回落。
- 禁止事项：不要在未确认前直接重启订单服务或清空 Redis 锁。

## 支付服务（payment-service）

- 典型现象：支付接口响应变慢、超时、错误日志出现 `connection pool exhausted`、`HikariPool-1 - Connection is not available`、`slow query detected`。
- 排查要点：
  1. 检查数据库连接池活跃数/最大值与等待超时设置；
  2. 查找慢查询涉及的 SQL 与最近上线的对账/查询开关（如 `payment.reconcile.v2`）；
  3. 检查 `payment_order` 等大表是否存在缺失索引（如 `merchant_id, created_at` 联合索引）；
  4. 可先关闭可疑开关（如 `payment.reconcile.v2`）降级，必要时回滚变更单 CHG-2036。
- 禁止事项：不要直接 kill 数据库会话或重启主库。

## 网关服务（gateway-api）

- 典型现象：大量 502/504、错误日志出现 `no such host`、`lookup ... on ...:53: server misbehaving`、`upstream unavailable`。
- 排查要点：
  1. 检查上游服务域名解析与网关上游配置（ConfigMap `gateway-upstreams`）是否刚发生变更；
  2. 对照最近 30 分钟配置变更（如把 `auth-service.svc.cluster.local` 误改为 `auth-service.prod.svc.cluster.local`）；
  3. 确认 DNS 解析失败后，回滚 ConfigMap 到上一版本并热加载（参考 CHG-2039 回滚方案），验证解析恢复。
- 禁止事项：不要在未回滚配置前盲目扩容网关实例。

## MySQL 主库（mysql-primary）

- 典型现象：写入失败、错误日志出现 `Disk space critically low`、`binlog write failed: No space left on device`、`writes suspended`。
- 排查要点：
  1. 检查 `/var/lib/mysql` 磁盘使用率与增长来源（general_log、binlog、慢查询日志、临时文件）；
  2. 检查是否临时开启了 `general_log` 未关闭（参考 CHG-2028）；关闭 general_log 并清理/轮转日志；
  3. 按备份与保留策略清理过期 binlog（谨慎操作，需 DBA 双人确认），并评估增加磁盘或归档。
- 禁止事项：不要直接删除数据文件或进行不可逆清理。

## Redis 缓存（cache-redis）

- 典型现象：缓存命中率下降、延迟升高、日志出现 `maxmemory reached`、`evicting keys`、`allkeys-lru`。
- 排查要点：
  1. 检查 `maxmemory` 配置与淘汰策略是否近期被调整（如从 8gb 降到 2gb、策略改为 allkeys-lru，参考 CHG-2044）；
  2. 观察到大量 key 被淘汰且命中率下降时，优先回滚容量与策略配置（恢复 maxmemory 与 volatile-lru）；
  3. 评估热点 key 与过期时间设置，避免关键会话数据被淘汰。
- 禁止事项：不要执行 `FLUSHALL`、`FLUSHDB`。

## 通知服务（notification-service）

- 典型现象：发送全部失败、Pod `CrashLoopBackOff`、错误日志出现 `missing required environment variable SMS_GATEWAY_URL`、`Readiness probe failed`。
- 排查要点：
  1. 检查最近发布（如镜像 `notification-service:2.14.0`，参考 CHG-2047）与 ConfigMap/Secret 是否同步更新；
  2. 补齐必需环境变量（如 `SMS_GATEWAY_URL`）并重建 Pod，或回滚到上一稳定版本 `notification-service:2.13.2`；
  3. 验证就绪探针与发送成功率恢复。
- 禁止事项：不要在未确认配置差异前反复重试发布。

## 报表服务（report-service）

- 典型现象：工作日早上或整点查询变慢、QPS 较平时升高，但错误率、P95 延迟与资源水位均在正常范围。
- 排查要点：
  1. 检查是否存在定时报表任务（`scheduled batch report`、`daily_settlement`）与财务批量下载高峰；
  2. 若无 ERROR 日志、无近期变更、指标正常，则属于预期流量波动，**不判定为故障**，继续观察即可；
  3. 如确需优化，记录慢报表并另行排期优化。

## 值班升级与沟通

- P1：5 分钟内响应，15 分钟内升级值班经理，30 分钟内给出对外口径。
- P2：15 分钟内响应，2 小时内恢复或提供降级方案。
- 故障恢复后 3 个工作日内基于证据与时间线完成复盘（Postmortem），明确根因、改进项、负责人和截止时间。
