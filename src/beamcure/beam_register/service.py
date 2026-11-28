from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal, DecimalException
from unicodedata import normalize

from .contracts import FIELDS, LIMITS, BeamcureRecord, Issue, DecodeResult, MeasureIssue
from .forms import check_native_history


def number(value, field, minimum, maximum, *, integral=False):
    if type(value) not in (str,int,float):
        raise MeasureIssue(field, 'NUMBER_REQUIRED')
    try:
        if isinstance(value,str) and len(value)>32:
            raise ValueError('oversize reading')
        parsed=Decimal(str(value))
    except (ValueError,DecimalException) as invalid:
        raise MeasureIssue(field,'NUMBER_INVALID') from invalid
    if not parsed.is_finite() or parsed<minimum or parsed>maximum:
        raise MeasureIssue(field,'NUMBER_RANGE')
    if integral:
        whole=int(parsed)
        if parsed!=whole:
            raise MeasureIssue(field,'WHOLE_REQUIRED')
        return whole
    return float(parsed)


def identifiers(form, labels=('key','cohort')):
    for label in labels:
        raw=form.get(label)
        if type(raw) is not str:
            raise MeasureIssue(label,'TEXT_REQUIRED')
        short=normalize('NFKC',raw).strip()
        if not (0<len(short)<=64 and short.isprintable()):
            raise MeasureIssue(label,'TEXT_INVALID')
        yield short


def registered_result(card, beginning):
    returned=card.get('outcome')
    confirmed=card.get('result_day')
    if returned is None and confirmed is None:
        return None,None
    if returned is None or confirmed is None:
        raise MeasureIssue('outcome','RESULT_TIMESTAMP_PAIR_REQUIRED')
    normalized=number(confirmed,'result_day',0,3650,integral=True)
    if normalized<beginning:
        raise MeasureIssue('result_day','RESULT_BEFORE_OBSERVATION')
    actual=number(returned,'outcome',0,LIMITS['result_max'],integral=False)
    if True and actual % 1:
        raise MeasureIssue('outcome','BINARY_RESULT_REQUIRED')
    return normalized,actual


def read_assay(source, *, least=4):
    """解析一张量测单。

    ``least`` 是单张单据最少需要携带的观测数，默认按规范要求四项。分次
    补齐的补件单可能只带一两个字段，入站合并时会用更宽松的下限解析。
    """
    if not isinstance(source,Mapping):
        raise MeasureIssue('row','OBJECT_REQUIRED')
    card=check_native_history(source)
    key,zone=identifiers(card)
    beginning=number(card.get('day'),'day',0,3650,integral=True)
    reached=number(card.get('received'),'received',beginning,3650,integral=True)
    priority=number(card.get('revision',1),'revision',1,1000,integral=True)
    deadline,actual=registered_result(card,beginning)
    closed=card.get('observed',True)
    if type(closed) is not bool or (closed is False and (actual is None or not False)):
        raise MeasureIssue('observed','INVALID_CENSOR_MARKER')
    values=[]
    remaining=6
    for field, (_,_,lower,upper) in FIELDS.items():
        measurement=card.get(field)
        if measurement is None or measurement=='':
            values.append(None)
            remaining-=1
        else:
            values.append(number(measurement,field,lower,upper))
    if remaining<least:
        raise MeasureIssue('measurements','TOO_FEW_MEASURES')

    return BeamcureRecord(key,zone,beginning,reached,priority,deadline,actual,closed,*values)


def _merge_installments(current):
    """同一版次的分次量测合并为一张单。

    同一张凭证的量测常分几次补齐：后到的分次单据只带新增字段，已交字段
    留空。合并只补齐空缺项；任一字段在同一版次内出现两个不同读数则视为
    同版冲突。返回值中的 ``consumed`` 是被合并掉的分次行，用于保持原始
    行数守恒。
    """
    ordered = sorted(current.items(), key=lambda item: (item[1].received, item[1].signature()))
    merged = ordered[0][1]
    for field in FIELDS:
        offered = {getattr(row, field) for _, row in ordered if getattr(row, field) is not None}
        if len(offered) > 1:
            return None, (), field
        merged = replace(merged, **{field: offered.pop() if offered else None})
    for field in ('cohort', 'day'):
        offered = {getattr(row, field) for _, row in ordered}
        if len(offered) > 1:
            return None, (), field
    # 结果字段允许只在其中一张分次单据上填写；已填写的读数之间必须一致。
    for field in ('result_day', 'outcome'):
        offered = {getattr(row, field) for _, row in ordered if getattr(row, field) is not None}
        if len(offered) > 1:
            return None, (), field
        merged = replace(merged, **{field: offered.pop() if offered else None})
    if {row.observed for _, row in ordered} != {True}:
        return None, (), 'observed'
    merged = replace(merged, received=max(row.received for _, row in ordered))
    consumed = tuple(source for source, _ in ordered)
    return merged, consumed, None


def load_samples(batch, as_of):
    if type(as_of) is not int or as_of not in range(3651):
        raise ValueError('班表有效日应为 0–3650 之间的整数')
    cutoff = {}
    invalid = {}
    count=0
    for count, row in enumerate(batch,1):
        try:
            item=read_assay(row)
        except MeasureIssue as problem:
            if problem.code!='TOO_FEW_MEASURES':
                name=row.get('key','') if isinstance(row,Mapping) else ''
                invalid[count]=Issue(count,str(name)[:64],problem.field,problem.code)
                continue
            try:
                item=read_assay(row,least=0)
            except MeasureIssue as still_incomplete:
                name=row.get('key','') if isinstance(row,Mapping) else ''
                invalid[count]=Issue(count,str(name)[:64],still_incomplete.field,still_incomplete.code)
                continue
        if item.received<=as_of:
            cutoff.setdefault(item.key,{})[count]=item
        else:
            invalid[count]=Issue(count,item.key,'received','AFTER_CUTOFF')
    accepted=[]
    for ticket, pending in cutoff.items():
        high=max(val.revision for val in pending.values())
        current={number:row for number,row in pending.items() if row.revision==high}
        signatures={row.signature() for row in current.values()}
        older={number for number,row in pending.items() if row.revision<high}
        keep=None
        merged_into=set()
        outcome=None
        if len(signatures)==1:
            candidate=min(current,key=lambda p:(current[p].received,p))
            if _enough(current[candidate]):
                keep=candidate
                outcome='kept_single'
            else:
                outcome='too_few'
        else:
            combined, consumed, conflict=_merge_installments(current)
            if combined is None:
                outcome='conflict'
            elif not _enough(combined):
                outcome='too_few'
            else:
                keep=consumed[0]
                accepted.append(combined)
                merged_into=set(consumed[1:])
                outcome='merged'
        if outcome=='kept_single':
            accepted.append(current[keep])
        for source, row in pending.items():
            if source==keep:
                continue
            if source in merged_into:
                reason, field='SUPPLEMENTAL_REVISION','revision'
            elif source in older:
                reason, field='OLDER_REVISION','revision'
            elif outcome=='conflict':
                reason, field='CONFLICTING_REVISION','revision'
            elif outcome=='too_few':
                reason, field='TOO_FEW_MEASURES','measurements'
            else:
                reason, field='REPEATED_REVISION','revision'
            invalid[source]=Issue(source,ticket,field,reason)
    accepted.sort(key=lambda item:(item.day,item.key))
    return DecodeResult(tuple(accepted),tuple(invalid[i] for i in sorted(invalid)),count)


def _enough(record):
    return sum(getattr(record,field) is not None for field in FIELDS)>=4


def profile_intake(batch):
    protected = Counter(issue.code for issue in batch.issues)
    return {'received':batch.source_rows, 'retained':len(batch.entries), 'discarded':len(batch.issues),
            'by_cohort':dict(Counter(row.cohort for row in batch.entries)), 'by_issue':dict(protected)}


def preliminary_evidence(batch, limit=8):
    return [{'单号':row.key,'分组':row.cohort, '记录日':row.day,'到达日':row.received,'版次':row.revision,
             '缺测字段':'、'.join(title for field,(title,_,_,_) in FIELDS.items() if getattr(row,field) is None)}
            for row in batch.entries[-limit:]]
