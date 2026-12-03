# 广播节目补档索引接口与数据说明

档案台编目员查询地方广播补录音轨时，使用 `POST /api/find-recording`。可以在调用之前查看 `GET /healthz` 和 `GET /routes`。

## 查询契约

```json
{
  "at": 1796176800,
  "request": "replay-normal",
  "query": "找 午间补档",
  "facts": {
    "program": "noon",
    "duration": 140,
    "max_gap": 2,
    "max_loss": 3,
    "copy": true
  },
  "limit": 6
}
```

`request` 是同一身份下的幂等键。`at` 使用 UTC Unix 秒，省略时取当前时间。`limit` 范围为 1 至 20。已验证身份可通过 `follows` 指向自己的上一条请求，查询词「还有呢」会沿用原问题，并读取当前词典、目录与授权。相同请求键不能用于不同的输入。批量查询发送到 `POST /api/find-recording/batch`，请求体为 `{"queries":[...]}`，最多 24 条，整批使用同一个发布版号。

| 请求字段 | JSON 类型 | 示例 |
|---|---|---|
| `program` | 字符串 | `"noon"` |
| `duration` | 整数 | `140` |
| `max_gap` | 整数 | `2` |
| `max_loss` | 整数 | `3` |
| `copy` | 布尔 | `true` |

查询也接受 ` 节目=值`，可直接提供 `program`。同一字段在两处给值时必须一致。

## 检索签重放

编目员对已签发的检索签（`served_requests` 中按身份与 `request` 保存的响应单）发起重放，供播控按当前目录、词典与授权确认仍可用的音轨。入口为 `POST /api/replay`（等价别名 `POST /api/find-recording/replay`，读者权限），CLI 为 `PYTHONPATH=src python3 -m aircheck replay --input 文件`；在现有 `POST /api/find-recording` 请求体中带 `"ticket": "<原签单号>"` 或 `"replay": "<原签单号>"` 也会进入同一重放流程。

```json
{
  "request": "replay-run-001",
  "ticket": "replay-normal",
  "at": 1796176900
}
```

- `request` 是本次重放动作的单号；`ticket` 是被重放的原签单号，必须属于当前身份（`市场:角色:名称`），否则返回 `REPLAY_TICKET_NOT_FOUND`（404）。省略 `ticket` 时按“同一单号重放原签”处理，即 `request` 本身就是原签单号；直接把原查询载荷（含 `query`、`facts`、`limit`）发给 `replay` 同样适用。`at` 省略时沿用原签请求时刻，保证状态未变时可逐字段对账。
- 重放只读原签单：任何重放与重试都不会更新或覆盖 `served_requests` 中的原响应、版号与输入指纹；目录切版或回滚后用同一原单号重试，原签单保持签发时的样子。
- 合并口径为“原排名锚定 + 空位补位”：原签 `rows` 按原排名顺序逐条在当前状态下复核，仍可用的旧候选全部保留并维持原先后顺序（响应行内 `rank` 为合并结果的连续名次，原名次记录在 `replay.carried[].original_rank`）；当前目录重查得到、且不在旧签中的可用候选，按当前业务裁决顺序只补入 `limit - 已保留旧候选数` 的剩余名额，因此新候选即使新鲜排名更高，也不会挤掉仍可用的旧候选。
- 停播（`SERVICE_STOPPED`）、撤回或切版/回滚移除（`TRACK_WITHDRAWN`，跨回滚的撤回标记持续保留）、受众或复制授权收窄（`ACCESS_REVOKED`、`AUDIENCE_NOT_PERMITTED`、`COPY_NOT_LICENSED`）、窗口过期（`TRACK_EXPIRED`，左闭右开）的旧签音轨一律不放行，并在 `replay.dropped` 中给出原名次、原修订号、当前修订号与原因。
- 响应保持普通检索回执的 `status/rows/metrics/filters/query/versions/business_result/recording_copy` 形状，另加 `replay` 对账块（`carried`、`dropped`、`supplemented`、`order`、`counts`、`unchanged`、各阶段版号与信号头）。`metrics` 仍满足 `considered = eligible + withheld`，`indexed` 与当前倒排可见池计数一致；状态与原签完全相同（版号、设置指纹、信号头、请求时刻均未变）时，`rows` 与 `metrics` 和原签结果一致，`replay.unchanged` 为 `true`。

## 写入和发布

| 路由 | 关键字段 | 处理 |
|---|---|---|
| `POST /api/import` | `batch`, `rows` | 暂存待发布记录，返回通过数与隔离行。 |
| `POST /api/publish` | `expected`, `batch` 或 `aliases` | 对发布头做版本比较，生成新快照。 |
| `POST /api/rollback` | `expected`, `target` | 保留持续撤回标记与缩小后的授权范围。 |
| `POST /api/signals` | `event`, `target`, `kind`, `revision`, `at`, `data` | 按目标修订号写入实时事件，重试使用原事件键。 |
| `GET /api/state` | 操作员身份 | 查看版本历史和近期响应汇总。 |

发布响应的 `impact` 下用 `program_coverage` 展示本版业务目录。运行状态的 `traffic.recording_copy` 汇总近期查询中实际出具的结果和拒绝原因。

来源行具有 `key`、`revision`、`label`、`body`、`market`、`group`、`opens`、`closes`、`audience`、`tags` 和领域专用的 `fields`。词典条目包括 `term`、`target`、`locale`、`from`、`until` 与 `priority`。增量撤单只提交 `key`、`revision` 和 `withdraw: true`。时间窗口采用左闭右开。

## 检索与响应

本服务使用 `按字段加权的 BM25F` 文本检索和 `proximity` 辅助路径。每路先确定名次，再加总 `1 / (28 + rank)`。无权限和已停用记录不进入倒排集合。授权变动以当前时间和请求时间中较晚的时间核验，特征观测仍读取请求时点。每个返回结果附业务判定理由、来源和对象修订号。`metrics.considered` 等于 `eligible + withheld`，`rendered` 受结果数量上限约束。

`status=insufficient_evidence` 表示没有可返回的业务结果。常见请求错误包括 `OBJECT_REQUIRED`、`REQUEST_ID_CONFLICT`、`EDITION_ADVANCED`、`REPLAY_TICKET_NOT_FOUND`。写请求和读取发布状态要求配置的操作员令牌，匿名查询只能使用读者权限，不能承接其他查询的会话上下文。
