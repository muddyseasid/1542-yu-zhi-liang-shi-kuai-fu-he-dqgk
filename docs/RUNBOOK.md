# CURE / QA运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/beam_register_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/beamcure/overview` | 默认额度和样例处置 |
| `POST /api/beamcure/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/beamcure/recompute` | 下载本班复算包（不含训练、校准、回放实绩） |
| `POST /api/beamcure/accept` | 提交 `package` 与收件方 `records`，逐批复算并列出签收依据 |
| `GET /api/beamcure/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m beamcure.entry evaluate --input sample_data/beam_register_sample.json --capacity 9
```

## 复算包交班

出证后只交复算包，不交工作台整份快照；训练、校准和回放实绩不得外发。

```sh
# 出证方：导出复算包
docker compose exec -T app python -m beamcure.entry package --input sample_data/beam_register_sample.json --output /tmp/package.json
# 收件方：用自存量测逐批验收，只签已核批次
docker compose exec -T app python -m beamcure.entry accept --package /tmp/package.json --records sample_data/beam_register_sample.json --sign
```

验收报告逐批给出 `status`、版次、缺失字段、原/复算分值与阈值侧、依据和签收戳。样例中 `BC-1270` 缺 `binder_kg`，会停在 `MEASUREMENTS_INCOMPLETE`（待补件），因此整单不能签收；`sign_handover` 只交出 21 个已核批次并列出 `pending`，`sign_receipt` 直接拒绝。补件到站后补齐字段并重跑，新凭证中该批才可签收，此前已签批次的签收戳保持不变。

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。拆模凭证环节列出逐批签收依据；`下载复算包` 按钮导出的 JSON 只含冻结口径、分类器、试块校准与当班批次结果，可对照原始资料摘要和模型特征版本。
