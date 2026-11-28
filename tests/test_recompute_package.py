import copy
import json

import pytest

from beamcure.casting_release import recompute as recompute_service
from beamcure.casting_release.recompute import (
    PACKAGE_KIND,
    build_recompute_package,
    sign_batches,
    sign_handover,
    sign_receipt,
    threshold_side,
    verify_recompute_package,
)
from beamcure.entry import app
from beamcure.pipeline import execute, open_fixture, preview


def _package():
    return preview()['recompute_package']


def _records():
    return copy.deepcopy(open_fixture()['records'])


def _find(rows, key):
    return next(row for row in rows if row['key'] == key)


def _supplement_records(binder=350, arrival=97):
    """把缺测的 BC-1270 拆成两张同日分次单据：第二张只补胶材用量。"""
    records = []
    for row in _records():
        if row['key'] == 'BC-1270':
            first = copy.deepcopy(row)
            first['binder_kg'] = ''
            second = copy.deepcopy(row)
            second['binder_kg'] = binder
            second['received'] = arrival
            records.extend([first, second])
        else:
            records.append(row)
    return records


def test_package_carries_no_training_or_calibration_actuals():
    package = _package()
    text = json.dumps(package, ensure_ascii=False)
    for banned in ('"outcome"', '"observed"', '"result_day"', '实绩', '阳性', '训练正例'):
        assert banned not in text
    assert package['kind'] == PACKAGE_KIND
    assert package['feature_stamp']['fill'] and package['model']['coefficients']


def test_export_refuses_actuals_smuggled_into_batch():
    package = _package()
    package['batches'][0]['outcome'] = 1.0
    with pytest.raises(ValueError, match='实绩'):
        recompute_service._assert_no_actuals(package)


def test_export_refuses_nested_calibration_actuals():
    package = _package()
    package['calibration']['校准正例'] = 7
    with pytest.raises(ValueError, match='实绩'):
        recompute_service._assert_no_actuals(package)


def test_verify_accepts_matching_measurements_but_holds_partial_batch():
    report = verify_recompute_package(_package(), _records())
    assert report['counts']['expected'] == len(_package()['batches'])
    assert _find(report['rows'], 'BC-1270')['status'] == 'MEASUREMENTS_INCOMPLETE'
    assert _find(report['rows'], 'BC-1270')['key'] not in {row['key'] for row in report['accepted']}
    assert all(row['status'] == 'ACCEPTED' for row in report['accepted'])
    # 缺测批次不得混进交班结果。
    assert 'BC-1270' not in {row['key'] for row in report['handover']}


def test_early_signing_is_rejected_while_a_batch_is_unverified():
    report = verify_recompute_package(_package(), _records())
    assert report['pending']
    with pytest.raises(ArithmeticError, match='未核批次'):
        sign_receipt(report)
    with pytest.raises(ArithmeticError, match='未核批次'):
        sign_batches(report, ['BC-1270'])
    partial = sign_handover(report)
    assert partial['complete'] is False
    assert 'BC-1270' in partial['pending']
    assert len(partial['keys']) == len(report['accepted'])


def test_revision_mismatch_rejects_even_with_identical_score():
    records = _records()
    target = next(row for row in records if row['key'] == 'BC-1253')
    target['revision'] = 2
    report = verify_recompute_package(_package(), records)
    row = _find(report['rows'], 'BC-1253')
    assert row['status'] == 'REVISION_MISMATCH'
    assert row['版次'] == 2 and row['凭证版次'] == 1
    assert row['签收戳'] is None


def test_rewriting_an_existing_reading_is_a_measurement_conflict():
    records = _records()
    target = next(row for row in records if row['key'] == 'BC-1253')
    target['cure_min'] = target['cure_min'] + 0.001
    report = verify_recompute_package(_package(), records)
    assert _find(report['rows'], 'BC-1253')['status'] == 'MEASUREMENT_CONFLICT'


def test_supplement_requires_reissue_before_it_can_be_signed():
    # 出证时缺测，旧凭证分值是补值口径；补件补齐后口径变了，需重出证。
    old = verify_recompute_package(_package(), _supplement_records(), as_of=97)
    assert _find(old['rows'], 'BC-1270')['status'] == 'REISSUE_REQUIRED'
    assert 'BC-1270' in old['pending_keys']
    # 补件重跑后重新出证，新凭证可签收，且已签批次戳不变。
    rerun = execute(_supplement_records(), 12, 'balanced', as_of=97)
    report = verify_recompute_package(rerun['recompute_package'], _supplement_records(), as_of=97)
    assert _find(report['rows'], 'BC-1270')['status'] == 'ACCEPTED'
    assert report['fully_verified'] and not report['pending']


def test_supplement_only_fills_blanks_not_existing_readings():
    # 补件把所有分次单据里的峰温都改写，应作为量测冲突而不是悄悄覆盖。
    records = _supplement_records()
    for row in records:
        if row['key'] == 'BC-1270':
            row['chamber_c'] = 40
    report = verify_recompute_package(_package(), records, as_of=97)
    assert _find(report['rows'], 'BC-1270')['status'] == 'MEASUREMENT_CONFLICT'


def test_same_version_conflicting_installments_stay_isolated():
    records = _supplement_records()
    # 两张同版分次单据对峰温给出不同读数：整单隔离，不能挑一张签收。
    next(row for row in records
         if row['key'] == 'BC-1270' and row['received'] == 97)['chamber_c'] = 40
    report = verify_recompute_package(_package(), records, as_of=97)
    row = _find(report['rows'], 'BC-1270')
    assert row['status'] == 'INVALID_RECORD'
    assert 'CONFLICTING_REVISION' in row['依据']


def test_resigned_stamps_reproduce_after_supplement_rerun():
    first = verify_recompute_package(_package(), _records(), as_of=96)
    rerun = execute(_supplement_records(), 12, 'balanced', as_of=97)
    second = verify_recompute_package(rerun['recompute_package'], _supplement_records(), as_of=97)
    before = {row['key']: row['签收戳'] for row in first['accepted']}
    after = {row['key']: row['签收戳'] for row in second['accepted']}
    # 已签批次在补件重跑后签收戳不变。
    assert {key: after[key] for key in before} == before
    assert second['accepted'] and all(row['签收戳'] for row in second['accepted'])


def test_rounding_cannot_level_the_two_sides_of_the_press_line():
    assert threshold_side(0.48996, 0.49) is False
    assert threshold_side(0.49004, 0.49) is True
    # 四舍五入到两位会让线两侧看起来一样；阈值侧必须用未舍入分值。
    assert round(0.48996, 2) == round(0.49004, 2) == 0.49
    package = _package()
    target = next(b for b in package['batches'] if b['above_threshold'])
    # 模拟按舍入值把该批判成线下：实际未舍入分值在线上，验收必须判两侧不符。
    target['above_threshold'] = False
    package['package_hash'] = recompute_service._digest(
        {key: value for key, value in package.items() if key != 'package_hash'})
    report = verify_recompute_package(package, _records())
    assert _find(report['rows'], target['key'])['status'] == 'THRESHOLD_SIDE_MISMATCH'
    assert _find(report['rows'], target['key'])['复算阈值侧'] == '线上'


def test_tampered_package_is_rejected():
    package = _package()
    package['policy']['trigger'] = 0.2
    with pytest.raises(ValueError, match='校验和'):
        verify_recompute_package(package, _records())


def test_workbench_lists_per_batch_acceptance_basis():
    result = preview()
    basis = [row for row in result['sections'][7]['records'] if '签收状态' in row]
    assert {row['单号'] for row in basis} == {row['key'] for row in result['rows']}
    for row in basis:
        assert row['依据'] and row['凭证版次'] == row['版次']
    assert result['acceptance']['pending_keys'] == ['BC-1270']
    assert result['recompute_package']['run_id'] == result['run_id']


def test_package_download_and_accept_routes():
    client = app.test_client()
    download = client.get('/api/beamcure/recompute')
    assert download.status_code == 200
    package = download.get_json()
    assert package['kind'] == PACKAGE_KIND
    assert 'attachment' in download.headers['Content-Disposition']
    accepted = client.post('/api/beamcure/accept', json={'package': package, 'records': _records()})
    assert accepted.status_code == 200
    report = accepted.get_json()
    assert report['counts']['pending'] == 1
    assert _find(report['rows'], 'BC-1270')['status'] == 'MEASUREMENTS_INCOMPLETE'


def test_accept_route_rejects_non_package_payload():
    response = app.test_client().post('/api/beamcure/accept',
                                      json={'package': {}, 'records': _records()})
    assert response.status_code == 422
    assert response.get_json()['code'] == 'INVALID_PACKAGE'
