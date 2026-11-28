# 预制梁试块复核验证目录

AI/ML · 传统ML · 中型

修改业务链路时先检查受影响模块的测试，再运行整套 `pytest`。回归记录须能够定位到具体单据或计算值。

## 功能模块

| 编号 | 功能 | 核对内容 | 核心文件 | 独立测试 |
|---|---|---|---|---|
| M1 | 梁批登记 | 单据版次与隔离 | `src/beamcure/beam_register/service.py` | `tests/test_beam_register.py` |
| M2 | 养护分窗 | 截止日和成熟标签 | `src/beamcure/curing_windows/service.py` | `tests/test_curing_windows.py` |
| M3 | 成熟度特征 | 原始数据到特征 | `src/beamcure/maturity_signals/service.py` | `tests/test_maturity_signals.py` |
| M4 | 强度分类 | 训练及可重复推断 | `src/beamcure/strength_classifier/service.py` | `tests/test_strength_classifier.py` |
| M5 | 试块核验 | 回放误差及可信区间 | `src/beamcure/cube_validation/service.py` | `tests/test_cube_validation.py` |
| M6 | 配比变化 | 差异定位和外推审查 | `src/beamcure/recipe_shift/service.py` | `tests/test_recipe_shift.py` |
| M7 | 压机复检 | 硬规则与额度分配 | `src/beamcure/retest_press/service.py` | `tests/test_retest_press.py` |
| M8 | 拆模凭证 | 单据及额度证据，复算包与逐批验收 | `src/beamcure/casting_release/service.py`、`recompute.py` | `tests/test_casting_release.py`、`tests/test_recompute_package.py` |

## 深度登记

| 编号 | 边界 | 判断 | 处理位置 | 测试定位 |
|---|---|---|---|---|
| TRAP-14 | 同版不同读数 | 两条都隔离，换序结论一致 | `src/beamcure/beam_register/service.py` | `tests/test_beam_register.py::test_conflicting_same_version_is_order_independent` |
| TRAP-19 | 多个规则或外推标记重叠 | 硬约束优先，保留全部命中码 | `src/beamcure/retest_press/service.py` | `tests/test_retest_press.py::test_hard_rule_precedes_outside_reference` |
| TRAP-23 | 标签落在窗口的终点 | 终点进入隔离段，窗口为半开区间 | `src/beamcure/curing_windows/service.py` | `tests/test_curing_windows.py::test_half_open_days` |
| TRAP-32 | 大偏移细方差与常数列 | 中心化后累加，常数列尺度为一 | `src/beamcure/maturity_signals/service.py` | `tests/test_maturity_signals.py::test_cancellation_safe_scaling` |
| TRAP-42 | 拟合窗口后才回传结果 | 依标签成熟时间屏蔽，未来数据不参与拟合 | `src/beamcure/curing_windows/service.py` | `tests/test_curing_windows.py::test_mature_label_cannot_cross_partition` |
| TRAP-43 | 回放没有成熟记录 | 记录未定义状态，避免以零误差替代 | `src/beamcure/cube_validation/service.py` | `tests/test_cube_validation.py::test_no_outcome_gets_undefined_metrics` |
| TRAP-44 | 校准样本不足 | 分派前转人工判读并保留原因 | `src/beamcure/cube_validation/service.py` | `tests/test_cube_validation.py::test_empty_calibration_requires_review` |
| TRAP-53 | 单条推断与混批 | 复用冻结参数，各条估计完全一致 | `src/beamcure/strength_classifier/service.py` | `tests/test_strength_classifier.py::test_input_batch_invariance` |
| TRAP-54 | 特征版本与模型不配对 | 拒绝继续推断并要求重拟合 | `src/beamcure/strength_classifier/service.py` | `tests/test_strength_classifier.py::test_mismatched_model_input_version_fails` |
| TRAP-61 | 同一版次分次补齐 | 字段互补则合并为一张单，读数矛盾则整单隔离 | `src/beamcure/beam_register/service.py` | `tests/test_recompute_package.py::test_same_version_conflicting_installments_stay_isolated` |
| TRAP-62 | 拆模凭证外发范围 | 只导复算包，训练、校准、回放实绩不得外发 | `src/beamcure/casting_release/recompute.py` | `tests/test_recompute_package.py::test_package_carries_no_training_or_calibration_actuals` |
| TRAP-63 | 整单早签 | 未核批次只能待补件，整单签收必须拒绝 | `src/beamcure/casting_release/recompute.py` | `tests/test_recompute_package.py::test_early_signing_is_rejected_while_a_batch_is_unverified` |
| TRAP-64 | 版次不符但同分 | 版次先于分值核对，同分也不能签收 | `src/beamcure/casting_release/recompute.py` | `tests/test_recompute_package.py::test_revision_mismatch_rejects_even_with_identical_score` |
| TRAP-65 | 舍入把复压线两侧并列 | 阈值侧用未舍入分值判断 | `src/beamcure/casting_release/recompute.py` | `tests/test_recompute_package.py::test_rounding_cannot_level_the_two_sides_of_the_press_line` |
| TRAP-66 | 补件重跑丢失已签结果 | 单批签收戳只依赖该批冻结事实，重跑可复现 | `src/beamcure/casting_release/recompute.py` | `tests/test_recompute_package.py::test_resigned_stamps_reproduce_after_supplement_rerun` |
