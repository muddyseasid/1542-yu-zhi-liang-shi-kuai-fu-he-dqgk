"""复算包：从拆模凭证导出、由收件方用自存量测验收。

出证后训练集、校准集和回放实绩都不得离开工作台。复算包只携带
出证时冻结的量测处理口径（补值、中心与尺度）、分类器系数、试块
校准参数和当班批次应得结果；不携带任何训练、校准或回放的标签。

验收时收件方提交自己的量测（原始行业单据或平铺字段均可），本模块
用包内冻结的口径复算风险和处置建议，再逐批核对：

* 量测版次必须与出证时一致，分值相同也不能替代版次；
* 六项量测必须齐全，缺测单据只能待补件，不能整单早签；
* 出证时已有的量测读数必须与凭证一致，补件只能补空缺项；
* 复压线按未舍入的分值判断，避免四舍五入把线两侧算成同侧；
* 复算分值、阈值侧、规则命中和处置建议都必须一致。

已核批次各自带签收戳，补件重跑时同一批次的签收戳保持不变；整张
凭证只有在所有批次都已核后才能整单签收。
"""

from hashlib import sha256
import json
from math import isclose, isfinite

from ..beam_register.service import load_samples
from ..cube_validation.contracts import Assessment, Verification
from ..cube_validation.service import calibrated_press_scale, clip_risk
from ..maturity_signals.contracts import FeatureState
from ..maturity_signals.service import transform
from ..retest_press.contracts import Policy
from ..retest_press.service import expected_load, recommend
from ..strength_classifier.contracts import Fit
from ..strength_classifier.service import predict_one
from .contracts import POLICY_VERSION

PACKAGE_KIND = 'beamcure-recompute-package'
PACKAGE_VERSION = 'beamcure.recompute.v1'
SCORE_TOLERANCE = 1e-12
RAW_FIELDS = ('cure_min', 'chamber_c', 'binder_kg', 'water_pct', 'probe_gap', 'age_hours')
FIELD_TITLES = {
    'cure_min': '有效保温',
    'chamber_c': '蒸养峰温',
    'binder_kg': '胶凝料用量',
    'water_pct': '水胶质量比',
    'probe_gap': '两探头温差',
    'age_hours': '脱模前龄期',
}
STATUS_TEXT = {
    'ACCEPTED': '已核收',
    'REVISION_MISMATCH': '版次不符',
    'MEASUREMENTS_INCOMPLETE': '量测未齐',
    'REISSUE_REQUIRED': '待补件重出证',
    'MEASUREMENT_CONFLICT': '量测与凭证不符',
    'MISSING_RECORD': '未收到量测',
    'THRESHOLD_SIDE_MISMATCH': '复压线两侧不符',
    'SCORE_MISMATCH': '复算分值不符',
    'DECISION_MISMATCH': '处置依据不符',
    'INVALID_RECORD': '单据无效',
}
# 训练、校准和回放实绩只留在工作台内。复算包中一旦出现这些键即拒绝导出。
FORBIDDEN_KEYS = frozenset({'outcome', 'observed', 'result_day', '实绩', '实绩数', '阳性',
                            '阳性数', '真值', '标签', '训练正例', '校准正例'})
FORBIDDEN_FRAGMENTS = ('outcome', '实绩', '阳性', '训练标签', '校准标签')


def canonical_json(content):
    return json.dumps(content, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _digest(content):
    return sha256(canonical_json(content).encode()).hexdigest()


def threshold_side(estimate, trigger):
    """按未舍入分值判断复压线两侧。

    先把分值四舍五入到展示精度再比较，会把 0.48996 当成 0.49，使复压线
    两侧被错误地算成同侧。这里始终使用原始分值。
    """
    if not (isfinite(estimate) and isfinite(trigger)):
        raise ValueError('复压线比较需要有限的分值和阈值')
    return bool(estimate >= trigger)


def _values(record):
    return tuple(getattr(record, field) for field in RAW_FIELDS)


def _measurement_map(record):
    return {field: (None if getattr(record, field) is None else float(getattr(record, field)))
            for field in RAW_FIELDS}


def measurement_digest(record):
    """量测内容摘要；缺测保留 null，版次单独核对。"""
    return _digest([_measurement_map(record)[field] for field in RAW_FIELDS])


def _complete(record):
    return all(value is not None for value in _values(record))


def _assert_no_actuals(content):
    """拒绝任何训练、校准或回放实绩进入外发复算包。"""

    def inspect(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in FORBIDDEN_KEYS or any(fragment in str(key) for fragment in FORBIDDEN_FRAGMENTS):
                    raise ValueError(f'复算包不得携带训练或校准实绩：{path}.{key}')
                inspect(item, f'{path}.{key}')
        elif isinstance(value, (list, tuple)):
            for position, item in enumerate(value):
                inspect(item, f'{path}[{position}]')

    inspect(content, 'package')


def _feature_payload(state):
    return {'fingerprint': state.fingerprint,
            'fill': list(state.fill),
            'offsets': list(state.offsets),
            'scales': list(state.scales),
            'floor': list(state.floor),
            'ceil': list(state.ceil)}


def _model_payload(fit):
    return {'name': fit.name,
            'feature_stamp': fit.feature,
            'fingerprint': fit.fingerprint,
            'coefficients': list(fit.parameters)}


def _calibration_payload(verification):
    parameters = list(verification.parameters)
    return {'method': verification.method,
            'parameters': parameters,
            'slope': parameters[0] if len(parameters) == 2 else None,
            'offset': parameters[1] if len(parameters) == 2 else None}


def build_recompute_package(run_id, as_of, feature_state, model, calibration, policy, mode,
                            attention, assessments, records, plan):
    """冻结出证时的口径与结果，生成可外发的复算包。"""
    if not run_id:
        raise ValueError('复算包缺少出证凭证号')
    if mode not in {'balanced', 'focus'}:
        raise ValueError('复算包策略无效')
    jobs = {job.key: job for job in plan.jobs}
    entries = {record.key: record for record in records}
    graded = {assessment.raw.key: assessment for assessment in assessments}
    frozen_attention = frozenset(attention)
    batches = []
    for key in sorted(graded):
        assessment = graded[key]
        if key not in jobs or key not in entries:
            raise ValueError(f'复算包单据 {key} 缺少处置或原始量测')
        job = jobs[key]
        record = entries[key]
        suggestion = recommend(assessment, frozen_attention, policy)
        batches.append({
            'key': key,
            'cohort': record.cohort,
            'day': record.day,
            'received': record.received,
            'revision': record.revision,
            'measurements': _measurement_map(record),
            'missing': list(assessment.raw.missing),
            'complete': _complete(record),
            'measurement_digest': measurement_digest(record),
            # 保留未舍入分值；复压线判断和签收核对都以它为准。
            'raw_score': float(assessment.raw.score),
            'estimate': float(assessment.estimate),
            'threshold': float(policy.trigger),
            'above_threshold': threshold_side(assessment.estimate, policy.trigger),
            'recommended_state': suggestion.state,
            'recommended_reason': suggestion.reason,
            'state': job.state,
            'reason': job.reason,
            'cost': job.cost,
            'rule_hits': list(job.rule_hits),
        })
    content = {
        'kind': PACKAGE_KIND,
        'package_version': PACKAGE_VERSION,
        'run_id': run_id,
        'policy_version': POLICY_VERSION,
        'as_of': as_of,
        'policy': {'capacity': policy.capacity, 'group_quota': policy.group_quota,
                   'trigger': policy.trigger, 'mode': mode},
        'feature_stamp': _feature_payload(feature_state),
        'model': _model_payload(model),
        'calibration': _calibration_payload(calibration),
        'attention': sorted(frozen_attention),
        'batches': batches,
    }
    _assert_no_actuals(content)
    content['package_hash'] = _digest(content)
    return content


def _load_feature(payload):
    if not isinstance(payload, dict):
        raise ValueError('复算包缺少量测处理口径')
    try:
        state = FeatureState(tuple(float(value) for value in payload['fill']),
                             tuple(float(value) for value in payload['offsets']),
                             tuple(float(value) for value in payload['scales']),
                             tuple(float(value) for value in payload['floor']),
                             tuple(float(value) for value in payload['ceil']),
                             str(payload['fingerprint']))
    except (KeyError, TypeError, ValueError) as issue:
        raise ValueError(f'复算包量测处理口径无效：{issue}') from issue
    if len(state.fill) != len(RAW_FIELDS):
        raise ValueError('复算包补值向量维数不匹配')
    return state


def _load_model(payload):
    if not isinstance(payload, dict):
        raise ValueError('复算包缺少分类器')
    coefficients = tuple(float(value) for value in payload.get('coefficients') or ())
    if not coefficients:
        raise ValueError('复算包缺少分类器系数')
    return Fit(str(payload.get('name', '')), str(payload.get('feature_stamp', '')),
               str(payload.get('fingerprint', '')), coefficients, (('复算包', 1),))


def _load_calibration(payload):
    if not isinstance(payload, dict):
        raise ValueError('复算包缺少试块校准')
    parameters = tuple(float(value) for value in payload.get('parameters') or ())
    if len(parameters) not in (0, 2):
        raise ValueError('复算包校准参数维数不匹配')
    return Verification(str(payload.get('method', 'sparse-risk')), parameters, 0, None)


def _package_body(package, strict):
    if not isinstance(package, dict):
        raise ValueError('复算包应为 JSON 对象')
    if package.get('kind') != PACKAGE_KIND:
        raise ValueError('不是可识别的复算包')
    if package.get('package_version') != PACKAGE_VERSION:
        raise ValueError('复算包版本不受支持')
    body = {key: value for key, value in package.items() if key != 'package_hash'}
    recorded = package.get('package_hash')
    if recorded is None:
        if strict:
            raise ValueError('复算包缺少校验和')
    elif recorded != _digest(body):
        raise ValueError('复算包校验和不符，内容可能已被改动')
    body['package_hash'] = recorded if recorded is not None else _digest(body)
    _assert_no_actuals(body)
    return body


def _record_rows(records):
    rows = records.get('records') if isinstance(records, dict) else records
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError('验收需要收件方自存量测的 records 数组')
    return list(rows)


def _same_score(left, right):
    if not (isfinite(left) and isfinite(right)):
        return False
    # 只容忍浮点实现的最低位差异；阈值侧另行用未舍入值判断。
    return left == right or isclose(left, right, rel_tol=0.0, abs_tol=SCORE_TOLERANCE)


def _final_state_mismatch(recommended, final):
    if recommended == '候选':
        return final not in {'已分派', '候补'}
    return final != recommended


def _measurement_conflict(frozen, record):
    """出证时已有的读数不得被补件改写；只允许补齐空缺项。

    来料未交某字段（``None``）算量测未齐，不算冲突；只有拿到与凭证不同的
    读数才判冲突。
    """
    for field in RAW_FIELDS:
        expected = frozen.get(field)
        actual = getattr(record, field)
        if expected is None or actual is None:
            continue
        if float(actual) != float(expected):
            return field
    return None


def _missing_fields(frozen, record):
    """仍缺的量测字段：凭证和来料都还没有读数。"""
    return tuple(field for field in RAW_FIELDS
                 if frozen.get(field) is None and getattr(record, field) is None)


def _undelivered_fields(frozen, record):
    """凭证已有读数、但本次来料尚未补齐的字段。"""
    return tuple(field for field in RAW_FIELDS
                 if frozen.get(field) is not None and getattr(record, field) is None)


def _signature(batch):
    """单批签收戳只依赖该批自身的冻结事实。

    补件重跑会产生新的凭证号和新的整包校验和；只要该批次的量测版次、
    读数、复算分值和批次自身建议没有变化，签收戳就保持不变。派单额度
    是整班资源结果，可能随其他批次补件而变，不进入单批签收戳。
    """
    return _digest([batch['key'], batch.get('revision'), batch.get('measurement_digest'),
                    batch.get('raw_score'), batch.get('estimate'),
                    batch.get('recommended_state'), list(batch.get('rule_hits') or ()),
                    batch.get('cost')])[:16]


def _evidence_row(batch, status, detail, *, revision=None, missing=(), estimate=None, raw_score=None,
                  above=None, suggestion=None, signature=None):
    return {
        'key': batch['key'],
        'status': status,
        'status_text': STATUS_TEXT[status],
        '单号': batch['key'],
        '作业区': batch.get('cohort'),
        '凭证版次': batch.get('revision'),
        '版次': revision,
        '原估计': batch.get('estimate'),
        '复算估计': estimate,
        '原分值': batch.get('raw_score'),
        '复算分值': raw_score,
        '阈值': batch.get('threshold'),
        '原阈值侧': '线上' if batch.get('above_threshold') else '线下',
        '复算阈值侧': None if above is None else ('线上' if above else '线下'),
        '原判定': batch.get('state'),
        '复算建议': None if suggestion is None else suggestion.state,
        '缺失量测': '、'.join(FIELD_TITLES.get(name, name) for name in missing) or '—',
        '依据': detail,
        '签收戳': signature,
    }


def verify_recompute_package(package, records, *, as_of=None, require_complete=True, strict=True,
                             report_unexpected=False):
    """用收件方自存量测逐批复算并验收复算包。

    返回的 ``accepted`` 只包含全部核对通过的批次，``pending`` 列出待补件或
    待回查的批次；``handover`` 与 ``accepted`` 相同，永远不把未核批次混入。
    """
    body = _package_body(package, strict)
    state = _load_feature(body['feature_stamp'])
    model = _load_model(body['model'])
    calibration = _load_calibration(body['calibration'])
    if model.feature != state.fingerprint:
        raise ValueError('复算包分类器与量测处理口径版本不匹配，需重新出证')
    policy = body.get('policy') or {}
    try:
        frozen_policy = Policy(int(policy['capacity']), int(policy['group_quota']), float(policy['trigger']))
    except (KeyError, TypeError, ValueError) as issue:
        raise ValueError(f'复算包策略无效：{issue}') from issue
    mode = policy.get('mode')
    if mode not in {'balanced', 'focus'}:
        raise ValueError('复算包策略无效')
    attention = frozenset(body.get('attention') or ())
    cutoff = body.get('as_of') if as_of is None else as_of
    if type(cutoff) is not int or cutoff not in range(1, 3651):
        raise ValueError('复算包截止日无效')
    if as_of is not None and type(as_of) is int and as_of < body.get('as_of', 0):
        raise ValueError('验收截止日不能早于出证截止日')
    batches = body.get('batches')
    if not isinstance(batches, list) or not batches:
        raise ValueError('复算包没有可验收的批次')
    # 沿用出证时的入站口径（分窗截止、版次选择、分次补齐合并）处理收件方量测。
    intake = load_samples(_record_rows(records), cutoff)
    available = {record.key: record for record in intake.entries}
    issue_by_key = {}
    for issue in intake.issues:
        issue_by_key.setdefault(issue.key, issue)
    expected = {batch['key'] for batch in batches}
    rows = []
    accepted = []
    pending = []
    for batch in sorted(batches, key=lambda item: str(item['key'])):
        key = batch['key']
        frozen = batch.get('measurements') or {}
        record = available.get(key)
        if record is None:
            issue = issue_by_key.get(key)
            if issue is not None:
                status = 'INVALID_RECORD'
                detail = f'来料单据被隔离：{issue.code}'
            else:
                status = 'MISSING_RECORD'
                detail = '来料中没有该单在截止日前的可用量测，需等待补件'
            row = _evidence_row(batch, status, detail)
        elif batch.get('revision') is not None and record.revision != batch['revision']:
            status = 'REVISION_MISMATCH'
            detail = f"量测版次 {record.revision} 与凭证版次 {batch['revision']} 不符，同分也不能签收"
            row = _evidence_row(batch, status, detail, revision=record.revision)
        elif _measurement_conflict(frozen, record) is not None:
            field = _measurement_conflict(frozen, record)
            status = 'MEASUREMENT_CONFLICT'
            detail = f"{FIELD_TITLES.get(field, field)} 与出证读数不一致，需回查原始单据"
            row = _evidence_row(batch, status, detail, revision=record.revision)
        else:
            missing = _missing_fields(frozen, record)
            undelivered = _undelivered_fields(frozen, record)
            if missing or (require_complete and not _complete(record)):
                status = 'MEASUREMENTS_INCOMPLETE'
                if not missing:
                    missing = tuple(field for field in RAW_FIELDS if getattr(record, field) is None)
                detail = '量测分次补齐，尚有字段未核，整单不能早签'
                row = _evidence_row(batch, status, detail, revision=record.revision,
                                    missing=missing + undelivered)
            else:
                try:
                    vector = transform(record, state)
                    forecast = predict_one(model, vector)
                    raw_score = float(forecast.score)
                    estimate = (calibrated_press_scale(calibration.parameters, clip_risk(raw_score))
                                if calibration.parameters else clip_risk(raw_score))
                    above = threshold_side(estimate, frozen_policy.trigger)
                    suggestion = recommend(Assessment(forecast, estimate, None, None,
                                                      not bool(calibration.parameters)),
                                           attention, frozen_policy)
                    cost = expected_load(vector.input_values)
                except (ValueError, ArithmeticError, ZeroDivisionError) as problem:
                    status = 'INVALID_RECORD'
                    detail = f'复算失败：{problem}'
                    row = _evidence_row(batch, status, detail, revision=record.revision)
                else:
                    if not batch.get('complete'):
                        # 出证时该批缺测，凭证分值是补值口径下的估计；补件齐全后
                        # 必须重出证才能得到对应分值与处置，不能拿旧凭证签收。
                        status = 'REISSUE_REQUIRED'
                        detail = '凭证出证时缺测，补件后分值口径已变，需重出证再核'
                    elif above != bool(batch.get('above_threshold')):
                        status = 'THRESHOLD_SIDE_MISMATCH'
                        detail = '复算分值与凭证落在复压线不同侧，按未舍入值判定不一致'
                    elif not (_same_score(estimate, float(batch['estimate']))
                              and _same_score(raw_score, float(batch['raw_score']))):
                        status = 'SCORE_MISMATCH'
                        detail = '复算分值与凭证分值不一致'
                    elif (suggestion.state != batch.get('recommended_state')
                          or list(suggestion.rule_hits) != list(batch.get('rule_hits') or ())
                          or cost != batch.get('cost')
                          or _final_state_mismatch(batch.get('recommended_state'), batch.get('state'))):
                        status = 'DECISION_MISMATCH'
                        detail = '复算规则命中或处置建议与凭证不一致'
                    else:
                        status = 'ACCEPTED'
                        detail = '量测版次、分值、阈值侧和处置依据一致'
                    signature = _signature(batch) if status == 'ACCEPTED' else None
                    row = _evidence_row(batch, status, detail, revision=record.revision,
                                        missing=_missing_fields(frozen, record), estimate=estimate,
                                        raw_score=raw_score, above=above, suggestion=suggestion,
                                        signature=signature)
        rows.append(row)
        (accepted if row['status'] == 'ACCEPTED' else pending).append(row)
    unexpected = sorted(set(available) - expected) if report_unexpected else []
    signatures = sorted(row['签收戳'] for row in accepted)
    package_hash = body['package_hash']
    counts = {'expected': len(expected), 'accepted': len(accepted), 'pending': len(pending)}
    for row in rows:
        counts[row['status']] = counts.get(row['status'], 0) + 1
    handover_stamp = _digest(signatures)[:16] if accepted and not pending else None
    return {
        'package_id': body.get('run_id'),
        'package_hash': package_hash,
        'as_of': cutoff,
        'rows': rows,
        'accepted': accepted,
        'pending': pending,
        'unexpected': unexpected,
        'counts': counts,
        'fully_verified': not pending,
        'complete': not pending,
        '已核收': len(accepted),
        '待核': len(pending),
        'handover': accepted,
        'handover_stamp': handover_stamp,
        'pending_keys': [row['key'] for row in pending],
    }


def sign_batches(report, keys):
    """只签收指定的已核批次；任一指定批次未核即拒绝。"""
    wanted = tuple(dict.fromkeys(keys))
    if not wanted:
        raise ValueError('请指定要签收的单号')
    if not isinstance(report, dict) or 'accepted' not in report:
        raise ValueError('签收需要先执行复算验收')
    by_key = {row['key']: row for row in report.get('accepted', ())}
    missing = [key for key in wanted if key not in by_key]
    if missing:
        raise ArithmeticError('存在未核批次，不能签收：' + '、'.join(missing))
    rows = [by_key[key] for key in wanted]
    return {'stamp': _digest(sorted(row['签收戳'] for row in rows))[:16],
            'count': len(rows), 'rows': rows, 'keys': list(wanted)}


def sign_receipt(report):
    """整单签收。只有全部批次都已核才允许，防止整单早签放行未核批次。"""
    if not isinstance(report, dict) or 'pending' not in report:
        raise ValueError('签收需要先执行复算验收')
    if report.get('pending'):
        keys = '、'.join(row['key'] for row in report['pending'])
        raise ArithmeticError(f'存在未核批次，不能整单签收：{keys}')
    if not report.get('accepted'):
        raise ArithmeticError('没有可签收的已核批次')
    return {'stamp': report['handover_stamp'], 'count': len(report['accepted']),
            'rows': report['accepted'], 'keys': [row['key'] for row in report['accepted']]}


def sign_handover(report, keys=None):
    """交班签收：只交出已核结果，并明确列出待补件批次。

    指定 ``keys`` 时只签这些批次，任一未核即拒绝。未指定时签全部已核
    批次；只要还有未核批次，``complete`` 为假且不会生成整单签收戳。
    """
    if keys is not None:
        return sign_batches(report, keys)
    if not isinstance(report, dict) or 'accepted' not in report:
        raise ValueError('签收需要先执行复算验收')
    if not report.get('accepted'):
        raise ArithmeticError('没有可签收的已核批次')
    return {'stamp': _digest(sorted(row['签收戳'] for row in report['accepted']))[:16],
            'count': len(report['accepted']), 'rows': report['accepted'],
            'keys': [row['key'] for row in report['accepted']],
            'pending': [row['key'] for row in report.get('pending', ())],
            'complete': not report.get('pending')}


def acceptance_evidence(report):
    """工作台逐批签收依据。"""
    counts = report.get('counts', {})
    rows = [
        {'核对项': '应核批次', '数量': counts.get('expected')},
        {'核对项': '已核收', '数量': counts.get('accepted')},
        {'核对项': '待补件', '数量': counts.get('pending')},
        {'核对项': '复算包校验', '数量': report.get('package_hash')},
    ]
    for row in report.get('rows', ()):
        rows.append({'单号': row['key'], '作业区': row.get('作业区'), '版次': row.get('版次'),
                     '凭证版次': row.get('凭证版次'), '签收状态': row['status_text'],
                     '原估计': row.get('原估计'), '复算估计': row.get('复算估计'),
                     '阈值侧': row.get('复算阈值侧'), '依据': row.get('依据'),
                     '签收戳': row.get('签收戳')})
    return rows


# 兼容常用命名，便于脚本和外部验收工具引用。
build_package = build_recompute_package
recompute_package = build_recompute_package
verify_package = verify_recompute_package
accept_package = verify_recompute_package
handover = sign_handover
