# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 换班交接动作

| 动作 | 用途 |
| --- | --- |
| `plan-intake-handover` | 只读试算：给定接班柜配额、可接来源和最多改柜户数，返回最坏差距最小的整单安排；也可校验自带的 `assignment`。无解时 `feasible=false`，不写库。 |
| `publish-intake-offers` | 请求体可带 `handover`，在发布事务内把上一班回执交给接班柜；不带且原柜仍在册时自动原样交接（仅换簿名）。可带 `max_gap_points` 守住签字时答应的最坏差距。 |
| `read-intake-handover` | 按交接号回看签字时各柜接的回执、改柜户数和最坏差距。 |
| `read-shift-intake` | 按交接链汇总当班各柜的收件、谢绝、失约与待答数及回执号；晚到答复自动记在当前接班柜。 |

差距用精确分数（`gap_numerator`/`gap_denominator`）与百分点 `gap_points`
同时返回。尚未答复的回执每人有收件或不收两种可能，最坏差距取所有可能答复中的
最大值；失约按未收计算。一批最多十二张回执、接班柜最多四家。
