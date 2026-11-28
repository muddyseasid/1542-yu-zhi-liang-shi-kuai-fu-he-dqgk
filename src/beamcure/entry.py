from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
import re

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .casting_release import recompute as recompute_service

app = Flask(__name__, static_folder='web/static', template_folder='web/templates')
app.config['MAX_CONTENT_LENGTH'] = 1_500_000
app.json.sort_keys = False


def validate_parameters(capacity, strategy):
    if type(capacity) is not int or not 1 <= capacity <= 60:
        raise ValueError('额度应是 1 到 60 的整数')
    if not isinstance(strategy, str) or strategy not in {'balanced', 'focus'}:
        raise ValueError('策略应是 balanced 或 focus')
    return capacity, strategy


@lru_cache(maxsize=8)
def sample(capacity=12, strategy='balanced'):
    return preview(capacity, strategy)


@app.get('/')
def home():
    return render_template('desk.html', modules=MODULES, display=DISPLAY)


@app.get('/health')
def health():
    return {'status': 'ok', 'service': 'beamcure'}


@app.get('/api/beamcure/overview')
def overview():
    return jsonify(sample())


@app.post('/api/beamcure/run')
def run_case():
    try:
        posted = request.get_json()
        if not isinstance(posted, dict) or posted.keys() - {'capacity', 'strategy', 'records', 'as_of'}:
            raise ValueError('请求字段无效')
        mode = posted.get('strategy', 'balanced')
        capacity, strategy = validate_parameters(posted.get('capacity', 12), mode)
        if 'records' not in posted:
            if 'as_of' in posted:
                raise ValueError('导入截止日需要同时提交 records')
            return jsonify(sample(capacity, strategy))
        as_of = posted.get('as_of', 96)
        if type(as_of) is not int or not 91 <= as_of <= 3650:
            raise ValueError('截止日须在第 91 日后')
        return jsonify(execute(posted['records'], capacity, strategy, as_of=as_of))
    except (BadRequest, UnsupportedMediaType):
        return jsonify(code='INVALID_JSON', message='请提交 JSON 对象'), 400
    except ValueError as issue:
        return jsonify(code='INVALID_BATCH', message=str(issue)), 422


@app.get('/api/beamcure/recompute')
def recompute_package():
    """从拆模凭证下载复算包；不含训练、校准或回放实绩。"""
    raw_capacity = request.args.get('capacity', '12')
    try:
        if not re.fullmatch(r'[0-9]{1,2}', raw_capacity):
            raise ValueError('额度应是 1 到 60 的整数')
        capacity, strategy = validate_parameters(int(raw_capacity), request.args.get('strategy', 'balanced'))
    except ValueError as issue:
        return jsonify(code='INVALID_BATCH', message=str(issue)), 422
    result = sample(capacity, strategy)
    package = result['recompute_package']
    response = jsonify(package)
    response.headers['Content-Disposition'] = f'attachment; filename="beamcure-{package["run_id"]}.json"'
    response.headers['X-Recompute-Digest'] = package['package_hash']
    return response


@app.post('/api/beamcure/accept')
def accept_case():
    """收件方用自存量测验收复算包，返回逐批签收依据。"""
    try:
        posted = request.get_json()
        if not isinstance(posted, dict) or posted.keys() - {'package', 'records', 'as_of'}:
            raise ValueError('请求字段无效')
        if 'package' not in posted:
            raise ValueError('请提交复算包')
        if 'records' not in posted:
            raise ValueError('请提交收件方自存量测')
        as_of = posted.get('as_of')
        if as_of is not None and (type(as_of) is not int or not 1 <= as_of <= 3650):
            raise ValueError('验收截止日须为整数工日')
        report = recompute_service.verify_recompute_package(
            posted['package'], posted['records'], as_of=as_of, strict=True, report_unexpected=True)
        return jsonify(report)
    except (BadRequest, UnsupportedMediaType):
        return jsonify(code='INVALID_JSON', message='请提交 JSON 对象'), 400
    except ValueError as issue:
        return jsonify(code='INVALID_PACKAGE', message=str(issue)), 422


@app.get('/api/beamcure/stages/<stage>')
def stage_detail(stage):
    mapping = {slug: index for index, (slug, _) in enumerate(MODULES)}
    if stage not in mapping:
        return jsonify(code='UNKNOWN_STAGE', message='未找到业务环节'), 404
    try:
        raw = request.args.get('capacity', '12')
        if not re.fullmatch(r'[0-9]{1,2}', raw):
            raise ValueError('额度应是 1 到 60 的整数')
        capacity, strategy = validate_parameters(int(raw), request.args.get('strategy', 'balanced'))
    except ValueError as issue:
        return jsonify(code='INVALID_BATCH', message=str(issue)), 422
    result = sample(capacity, strategy)
    return jsonify(run_id=result['run_id'], **result['sections'][mapping[stage]])


@app.errorhandler(RequestEntityTooLarge)
def rejected_size(_issue):
    return jsonify(code='PAYLOAD_TOO_LARGE', message='单据批次超过 1.5 MB'), 413


def main():
    parser = ArgumentParser(description=DISPLAY['title'])
    commands = parser.add_subparsers(dest='command', required=True)
    runner = commands.add_parser('evaluate', help='复算一个班次，并输出处置单与审计证据')
    runner.add_argument('--capacity', type=int, default=12)
    runner.add_argument('--strategy', choices=('balanced', 'focus'), default='balanced')
    runner.add_argument('--input', type=Path)
    runner.add_argument('--output', type=Path)
    sender = commands.add_parser('package', help='下载不含训练与校准实绩的复算包')
    sender.add_argument('--capacity', type=int, default=12)
    sender.add_argument('--strategy', choices=('balanced', 'focus'), default='balanced')
    sender.add_argument('--input', type=Path)
    sender.add_argument('--output', type=Path)
    receiver = commands.add_parser('accept', help='用收件方自存量测逐批验收复算包')
    receiver.add_argument('--package', type=Path, required=True)
    receiver.add_argument('--records', type=Path, required=True)
    receiver.add_argument('--as-of', type=int)
    receiver.add_argument('--output', type=Path)
    receiver.add_argument('--sign', nargs='*', metavar='单号')
    server = commands.add_parser('serve', help='打开本地工作台')
    server.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if args.command == 'serve':
        from waitress import serve
        sample()
        serve(app, host='0.0.0.0', port=args.port, threads=4)
        return
    if args.command == 'accept':
        try:
            package = json.loads(args.package.read_text(encoding='utf-8'))
            incoming = open_fixture(args.records)['records']
            report = recompute_service.verify_recompute_package(package, incoming, as_of=args.as_of)
            if args.sign is not None:
                report['signature'] = recompute_service.sign_handover(report, args.sign or None)
        except (ValueError, OSError, ArithmeticError) as issue:
            parser.error(str(issue))
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
        _emit(output, args.output)
        return
    try:
        capacity, strategy = validate_parameters(args.capacity, args.strategy)
        if args.input:
            custom = open_fixture(args.input)
            result = execute(custom['records'], capacity, strategy, as_of=custom.get('as_of', 96))
        else:
            result = sample(capacity, strategy)
    except (ValueError, OSError) as issue:
        parser.error(str(issue))
    if args.command == 'package':
        document = result['recompute_package']
    else:
        document = result
    output = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    _emit(output, args.output)


def _emit(output, destination):
    if destination:
        destination.write_text(output, encoding='utf-8')
    else:
        print(output, end='')


if __name__ == '__main__':
    main()
