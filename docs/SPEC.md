# 业务接口与发布契约

`POST /substitute` 接收对象。`text` 为查询内容，`context` 包含业务参数，`limit` 限制返回条数。
`session` 与正整数 `turn` 必须一起出现。只有运营角色可以显式回放 `at`。时间为 UTC Unix 秒，区间左闭右开。
请求中的角色字段不参与授权。HTTP 角色由凭证分配，CLI 的 `--role` 由已获本地数据库访问权限的操作员传入。

`GET /healthz` 返回健康状态和当前发布游标。`GET /routes` 列出所有路由。
`POST /substitute/batch` 接收最多 30 个无会话请求，返回逐条结果与汇总。
`POST /substitute/inspect` 返回查询归一、来源、许可过滤、召回和排序的统计，需要运营角色。

## 跨语改译审核

`POST /translation-reviews`（运营角色）是改译单批次的发布审核入口。请求体为
`{"batch_id"?, "effective", "expected_cursor"?, "orders": [...]}`；也接受单张改译单
对象（含 `id` 与 `rule`/`original_query`）。每张单包含：

- `id`：改译单号，幂等键；同一单号配合相同载荷重试只返回原裁定，不新增版本；
  同号不同载荷返回 409。
- `rule`：拟上线的跨语译名规则（即发布档案的 `rules` 行，`from`/`to`/`begin`/`until`/
  `priority`/`zone`）。同 `from` 词与同 `zone` 的既有规则按“改译替换”处理，新槽位追加。
- `original_query`：已约试片时工坊使用的原检索词，请求形状为
  `{"text", "context"?, "limit"?}`（也可用 `original_term` 给裸词）。
- `booked`：`{"record_id"?, "tile_ref"?}`，已约试片的档案记录与样片编号。
- `roles`：守卫模拟使用的工坊角色（默认 `["workshop"]`），只影响档案可见性，不参与授权。

系统对每张单在同一裁定时刻 `effective` 上跑完整在线链路（归一→选版→许可过滤→
召回→排序→试片回执），并给出 `release`/`reject` 裁定与证据：

- 所约试片仍可领时，候选译名（上线后）用原词搜出的首个可领建议必须仍是该试片
  （`record_id`/`tile_ref` 双标识核对，优先业务回执首条）；否则
  `booked-route-collision` 拦截，证据含基线榜首（原译名）与候选榜首（被引向的另一片）。
- 晚到停用记录（`changes` 的 `withdraw`、窗口失效或生效中的停用窗口）已生效、所约
  试片不可领，而新译名在当前可领档案中召不回建议且规范词指向该停用试片时，
  `recalls-only-deactivated` 拦截；停用记录可从历史版本文档中回溯定位。
- 规则非法（`invalid-translation`）、裁定时刻不在规则窗口内
  （`translation-window-inactive`）、约片在档案与历史中均不存在
  （`booked-tile-unresolved`）等同样逐单拒绝，不影响同批其他单。

响应含 `cursor`（本批放行译名合并产生的新发布游标；整批拒绝时不产生新版本，
`cursor` 为裁定所依据的当前游标）、`decisions`（逐单裁定与证据）、`released`、
`rejected` 与 `summary`。放行单的规则在同一个 SQLite 立即事务里写入唯一一个
`translation-review` 版本并登记全部裁定；拒绝单的规则绝不写入档案。重试命中
登记表时响应 `status="replayed"`、`idempotent_replay=true`，`decisions` 为原结果。
CLI 对应 `python3 -m glazebench.cli review-translations FILE` 与内置端到端演示
`review-demo --sample sample_data/translation_reviews.json`。

## 发布与回滚

`POST /publications` 需要 `expected_cursor`、`effective` 和 `patch`。
`records` 用于全量档案，`changes` 接收包含 `action`、`id`、`at` 的记录级事件。`upsert` 另带 `record`。
档案记录需要 `id`、`label`，可带 `begin`、`until`、`updated`、`text`、`tags`、`roles` 与 `meta`。
发布游标单调递增。SQLite 事务并发比较当前游标。冲突返回 409，运营员可查看 `GET /versions` 后重提。
回滚请求提供 `expected_cursor`、`generation`、`effective`。回滚产生新游标，保留中间发布历史。
回执包含游标、来源摘要、原因码、匹配证据和实际业务行动。需要转人工时 `status` 为 `manual-review`。

## 身份与部署

`OPERATOR_KEY` 提供运营密钥。`READER_KEYS` 为 JSON 对象，键是读取密钥，值形如 `{"id":"reader-01","roles":["membership"]}`。
`--sample` 会加载演示角色和固定时钟，供本机操作。服务接收最大 512 KB 的请求体。持久化文件启用 SQLite WAL。
具体的档案字段、查询、变更与业务状态可以查看本工程自带的数据文件。
