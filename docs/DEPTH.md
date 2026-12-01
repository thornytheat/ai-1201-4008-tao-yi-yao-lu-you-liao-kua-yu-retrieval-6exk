# 业务模块与运行边界

## 功能模块

| 模块 | 业务模块 | 功能 | 核心代码 | 单元测试 |
|---|---|---|---|---|
| M1 | glaze_notation | 解析请求、约束与可检索词 | `src/glazebench/glaze_notation/interpretation.py` | `tests/test_glaze_notation.py` |
| M2 | kiln_readings | 按发布时钟选择当前版本 | `src/glazebench/kiln_readings/selection.py` | `tests/test_kiln_readings.py` |
| M3 | pigment_channels | 编制候选与来源证据 | `src/glazebench/pigment_channels/ranking_signals.py` | `tests/test_pigment_channels.py` |
| M4 | firing_match | 过滤不符合执行约束的记录 | `src/glazebench/firing_match/restrictions.py` | `tests/test_firing_match.py` |
| M5 | glaze_order | 择优与明确降级 | `src/glazebench/glaze_order/ordering.py` | `tests/test_glaze_order.py` |
| M6 | tile_trial | 产出操作回执并汇总 | `src/glazebench/tile_trial/outcome.py` | `tests/test_tile_trial.py` |
| M7 | translation_review | 改译单批次裁定、部分放行与单号幂等 | `src/glazebench/translation_review/guard.py` | `tests/test_translation_review.py` |

## 退化边界

| 边界 | 输入 | 风险 | 处理 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 组合字符、全角符号与 Emoji 混排 | 重写前后无法定位原文 | 保留原文 Unicode 区间 | `src/glazebench/glaze_notation/service.py` | `tests/test_glaze_notation.py::TestRequest::test_unicode_offsets` |
| TRAP-42 | 未来记录已到达但还未生效 | 提前参与结果 | 在读视图和候选来源按事件时间裁剪 | `src/glazebench/kiln_readings/selection.py` | `tests/test_kiln_readings.py::TestEdition::test_future_record_is_absent_at_query_time` |
| TRAP-26 | 旧游标与新游标竞争发布 | 覆盖当班变更 | 事务内对比游标并拒绝旧写入 | `src/glazebench/kiln_readings/service.py` | `tests/test_kiln_readings.py::TestEdition::test_stale_publication_is_rejected` |
| TRAP-54 | 规则或档案切换后复用旧检索结果 | 用旧来源生成新回执 | 当前来源摘要与可见列表共同标识，发布和回滚重算 | `src/glazebench/kiln_readings/selection.py` | `tests/test_kiln_readings.py::TestEdition::test_version_replay_restores_old_index` |
| TRAP-43 | 召回源空集 | 除零或误发一个兜底条目 | 明确零覆盖与空召回 | `src/glazebench/pigment_channels/service.py` | `tests/test_pigment_channels.py::TestCandidate::test_empty_corpus_remains_defined` |
| TRAP-23 | 临时限制结束时刻 | 相邻窗口被重复禁用 | 使用半开窗口 | `src/glazebench/firing_match/contracts.py` | `tests/test_firing_match.py::TestGate::test_half_open_control_window` |
| TRAP-19 | 全局和单记录限制同时命中 | 规则顺序改变处理结果 | 统一按阶段过滤并对结果归因 | `src/glazebench/firing_match/service.py` | `tests/test_firing_match.py::TestGate::test_overlapping_rules_are_order_independent` |
| TRAP-53 | 长短和空查询混合批请求 | 候选统计相互影响 | 独立计算候选和排序证据 | `src/glazebench/tile_trial/service.py` | `tests/test_tile_trial.py::TestWorkflow::test_online_and_separate_batch_agree` |
| TRAP-61 | 改译上线后原词首推撞向另一片 | 工坊按旧约词被引到别的试片 | 候选译名在同一链路模拟，约片仍可领时首个可领建议必须仍是它，否则逐单拦截 | `src/glazebench/translation_review/guard.py` | `tests/test_translation_review.py::TranslationReviewCase::test_collision_revision_is_blocked_with_other_tile_evidence` |
| TRAP-62 | 晚到停用记录已生效，译名只召回停用片 | 新译名把流量引向已停用试片 | 按事件时间裁剪当前视图并回溯历史版本，只命中停用目标且无可领召回时拒绝 | `src/glazebench/translation_review/guard.py` | `tests/test_translation_review.py::TranslationReviewCase::test_late_deactivation_only_recalling_dead_tile_is_blocked` |
| TRAP-63 | 同一改译单重试 | 重复提交新增生效版本或放行结果漂移 | 单号+载荷指纹登记，事务内随版本落库；重试直接回原裁定，不写 notice | `src/glazebench/ledger.py`、`src/glazebench/translation_review/service.py` | `tests/test_translation_review.py::TranslationReviewCase::test_batch_retry_returns_original_result_without_new_version` |
| TRAP-64 | 整批中混有坏单或撞名单 | 整批退回耽误无撞名窑区，或坏单拖垮批次 | 逐单裁定、部分放行，仅放行单合并为一个版本；坏单只出拒绝裁定 | `src/glazebench/translation_review/service.py` | `tests/test_translation_review.py::TranslationReviewCase::test_batch_adjudicates_partial_release` |

运营员可使用 inspect 查看切换前后的诊断。人工处理、禁售和权限缺失由服务使用同一套查询链路产生。
