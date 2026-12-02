"""Compact inspection and command results for a research session."""

import argparse
import json
from itertools import islice
from pathlib import Path
import subprocess
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


def list_files(path, pattern, offset, limit):
    # Sorting makes successive pages stable without printing the whole listing.
    entries = sorted(path.glob(pattern))
    return dict(directory=str(path), total=len(entries), offset=offset,
                files=[entry.relative_to(path).as_posix()
                       for entry in islice(entries, offset, offset + limit)])


def process_status(pid):
    proc = subprocess.run(['ps', '-p', str(pid), '-o', 'pid=,stat=,etime=,rss=,comm='],
                          capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):
        raise ValueError(proc.stderr.strip()[:500])
    summary = proc.stdout.strip().split(maxsplit=4)
    if not summary:
        return dict(pid=pid, running=False)
    _, state, elapsed, rss, name = summary
    return dict(pid=pid, running=not state.startswith('Z'), state=state,
                elapsed=elapsed, rss_kib=int(rss), name=name)


def run_logged(args, path, cwd, tail_bytes=1600):
    path = (cwd / path).resolve()
    if not path.is_relative_to(cwd.resolve()):
        raise ValueError('命令日志须保存在当前研究目录')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as stream:
        try:
            result = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stream,
                                    stderr=subprocess.STDOUT, check=False)
            code = result.returncode
        except OSError as exc:
            stream.write((str(exc) + '\n').encode('utf-8'))
            code = 127
    size = path.stat().st_size
    preview = ''
    if tail_bytes:
        with path.open('rb') as stream:
            stream.seek(max(0, size - tail_bytes))
            preview = stream.read(tail_bytes).decode('utf-8', errors='replace')
    return dict(exit_code=code, log=path.relative_to(cwd.resolve()).as_posix(),
                bytes=size, truncated=size>tail_bytes, tail=preview)


def text_section(path, start, column, limit, max_chars=4000):
    lines, next_position = [], None
    remaining = max_chars
    with path.open(encoding='utf-8-sig', errors='replace') as stream:
        for number, raw in enumerate(islice(stream, start-1, start+limit), start):
            offset = column-1 if number == start else 0
            if len(lines) == limit or remaining == 0:
                next_position = dict(start=number, column=offset+1)
                break
            line = raw.rstrip('\r\n')
            if offset > len(line):
                raise ValueError('字符位置超出该行')
            fragment = line[offset:offset+remaining]
            lines.append(dict(line=number, column=offset+1, text=fragment))
            remaining -= len(fragment)
            if offset+len(fragment) < len(line):
                next_position = dict(start=number, column=offset+len(fragment)+1)
                break
    return dict(file=str(path), lines=lines, next=next_position)


def account_summary(directory):
    from account_checks import AccountMismatch, ValuationEvidenceGap, reconcile_account
    from v1_handoff import check_research_freeze, inside, ledger_rows, read_json

    result = dict(directory=str(directory), evidence='account_evidence.json')
    try:
        version = read_json(inside(directory, 'protocol.json'))
        protocol = check_research_freeze(directory, version['strategy_id'])
        plan = protocol['v1_preflight']
        market = plan.get('ledger_market', protocol.get('ledger_market'))
        currency = plan.get('currency', protocol.get('currency'))
        if market != 'CN' or str(currency).strip().upper() not in ('CNY', 'RMB', '人民币', '元'):
            return dict(result, status='unsupported', detail='核账预检需要声明沪深市场和人民币账户')
        ledger = inside(directory, plan['ledger_path'])
        result['ledger'] = ledger.relative_to(directory.resolve()).as_posix()
        daily, dates = ledger_rows(ledger, plan)
        checked = reconcile_account(directory, protocol, daily, dates, ledger)
    except ValuationEvidenceGap as exc:
        return dict(result, status='evidence_pending', detail=str(exc), impact=exc.impact)
    except AccountMismatch as exc:
        return dict(result, status='mismatch', detail=str(exc)[:500])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return dict(result, status='evidence_pending', detail=str(exc)[:500])
    keys = ('sessions', 'fills', 'events', 'max_daily_volume_fraction',
            'carried_suspended_marks', 'cash_actions_verified', 'ledger_sha256')
    return dict(result, status='checked', summary={key:checked[key] for key in keys})


def pdf_section(directory, page, offset, limit):
    index = json.loads((directory/'source_extract.json').read_text(encoding='utf-8-sig'))['pages']
    if page is None:
        entries = [dict(page=row['page'], lines=[row['first_line'],row['last_line']],
                        chars=row['text_characters'], has_image=row['has_image']) for row in index]
        return dict(total=len(entries),offset=offset,entries=entries[offset:offset+limit])
    entry = next((row for row in index if row['page']==page),None)
    if entry is None:
        raise ValueError(f'找不到第 {page} 页')
    if not entry['text_characters']:
        return dict(page=page, needs_page_image=True)
    start,end = entry['first_line'],entry['last_line']
    lower = min(start+offset,end+1)
    upper = min(lower+limit,end+1)
    with (directory/'source.txt').open(encoding='utf-8-sig') as stream:
        lines = [line.rstrip('\r\n') for line in islice(stream,lower-1,upper-1)]
    return dict(page=page,first_line=lower,lines=lines,more=upper<=end,has_image=entry['has_image'])


def docx_section(path, offset, limit):
    from word_evidence import M, math_text

    ns = {'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    prefix = '{'+ns['w']+'}'
    with ZipFile(path) as archive:
        body = ElementTree.fromstring(archive.read('word/document.xml')).find('w:body',ns)
    if body is None:
        raise ValueError('Word 文档缺少正文')
    selected = []
    for index,block in enumerate(islice(body,offset,offset+limit),offset+1):
        role = block.tag.removeprefix(prefix)
        paragraphs = ''.join(t.text or '' for t in block.iter(prefix+'t')) if role=='p' else None
        if role=='tbl':
            paragraphs = [[''.join(t.text or '' for t in cell.iter(prefix+'t'))
                           for cell in row.findall('w:tc',ns)] for row in block.findall('w:tr',ns)]
        equations = list(block.iter(M+'oMath'))
        formulas = []
        for equation in equations[:5]:
            text = math_text(equation)
            formulas.append(dict(preview=text[:400] if text else None,
                                 needs_source=not text or len(text)>400))
        selected.append(dict(block=index,type=role,content=paragraphs,
                             contains_image=any(e.tag in (prefix+'drawing',prefix+'pict') for e in block.iter()),
                             contains_formula=bool(equations),formula_count=len(equations),
                             formula_previews=formulas))
    return dict(document=str(path),total_blocks=len(body),offset=offset,blocks=selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    files = actions.add_parser('files')
    files.add_argument('directory', type=Path, nargs='?', default=Path('.'))
    files.add_argument('--glob', default='*')
    files.add_argument('--offset', type=int, default=0)
    files.add_argument('--limit', type=int, choices=range(1, 31), default=15)
    process = actions.add_parser('process')
    process.add_argument('pid', type=int)
    run = actions.add_parser('run')
    run.add_argument('--log', type=Path, required=True)
    run.add_argument('--tail-bytes', type=int, default=1600)
    run.add_argument('command', nargs=argparse.REMAINDER)
    read = actions.add_parser('text')
    read.add_argument('file', type=Path)
    read.add_argument('--start', type=int, default=1)
    read.add_argument('--column', type=int, default=1)
    read.add_argument('--limit', type=int, choices=range(1, 51), default=20)
    table = actions.add_parser('table')
    table.add_argument('file', type=Path)
    table.add_argument('--field', action='append', default=[])
    table.add_argument('--date', dest='date_field')
    table.add_argument('--where', action='append', nargs=2, metavar=('FIELD', 'VALUE'), default=[])
    table.add_argument('--sample', type=int, choices=range(0, 6), default=0)
    table.add_argument('--offset', type=int, default=0)
    account = actions.add_parser('account')
    account.add_argument('--directory', type=Path, default=Path('.'))
    pdf = actions.add_parser('pdf')
    pdf.add_argument('--directory',type=Path,default=Path('.'))
    pdf.add_argument('--page',type=int)
    docx = actions.add_parser('docx')
    docx.add_argument('document',type=Path)
    for section in (pdf,docx):
        section.add_argument('--offset',type=int,default=0)
        section.add_argument('--limit',type=int,choices=range(1,101),default=20)
    opts = parser.parse_args()
    code = 0
    try:
        if opts.action == 'files':
            if opts.offset < 0 or not opts.directory.is_dir():
                raise ValueError('目录须存在，起始偏移须为非负数')
            result = list_files(opts.directory, opts.glob, opts.offset, opts.limit)
        elif opts.action == 'process':
            if opts.pid <= 0:
                raise ValueError('PID 须为正整数')
            result = process_status(opts.pid)
        elif opts.action == 'text':
            if min(opts.start, opts.column) < 1:
                raise ValueError('行号和字符位置从 1 开始')
            result = text_section(opts.file, opts.start, opts.column, opts.limit)
        elif opts.action == 'table':
            from research_tables import summarize_table

            result = summarize_table(opts.file, opts.field, opts.date_field,
                                     opts.where, opts.sample, opts.offset)
        elif opts.action == 'account':
            result = account_summary(opts.directory)
        elif opts.action in ('pdf','docx'):
            if opts.offset<0:
                raise ValueError('起始偏移须为非负数')
            if opts.action=='pdf':
                result = pdf_section(opts.directory,opts.page,opts.offset,opts.limit)
            else:
                result = docx_section(opts.document,opts.offset,opts.limit)
        else:
            args = opts.command[1:] if opts.command[:1] == ['--'] else opts.command
            if not args:
                raise ValueError('请在 -- 后提供命令及其参数')
            if not 0 <= opts.tail_bytes <= 4000:
                raise ValueError('日志回显须在 0 到 4000 字节之间')
            result = run_logged(args, opts.log, Path.cwd(), opts.tail_bytes)
            code = result['exit_code']
    except (OSError, ValueError, KeyError, BadZipFile, ElementTree.ParseError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
