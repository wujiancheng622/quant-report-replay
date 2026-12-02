"""Build page-by-page evidence from a research PDF or Word file."""

import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import BadZipFile


FORMAT = 'research-document-v1'
MATH = re.compile(r'[∑∏∫√≠≤≥∈∞±−⋅×÷λ𝑎-𝒛₀-₉]|[\u0300-\u036f]')
CAPTION = re.compile(r'^\s*(?:(?:图|表|附表)\s*[A-Z]?\d|(?:Figure|Table)\s+\d)', re.I)


def fingerprint(path):
    result = sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024), b''):
            result.update(chunk)
    return result.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def bundle_file(directory, name):
    path = (directory/Path(name)).resolve()
    if not path.is_relative_to(directory) or not path.is_file():
        raise ValueError(f'文档证据缺失或越出提取目录：{name}')
    return path


def verify_bundle(directory, expected_sha=None):
    """Check identity, page sequence and every retained artifact without writing."""
    directory = directory.resolve()
    manifest = json.loads(bundle_file(directory, 'manifest.json').read_text(encoding='utf-8'))
    if (manifest.get('format') != FORMAT or not isinstance(manifest.get('sha256'), str)
            or re.fullmatch('[0-9a-f]{64}', manifest['sha256']) is None
            or expected_sha is not None and manifest['sha256'] != expected_sha):
        raise ValueError('文档提取格式或原件指纹不符')
    kind, count, pages = manifest['kind'], manifest['page_count'], manifest['pages']
    if (kind not in ('.pdf', '.doc', '.docx') or type(count) is not int or count < 0
            or count == 0 and kind != '.docx' or [page['page'] for page in pages] != list(range(1,count+1))):
        raise ValueError('文档提取页数或页序不完整')
    required = {'index.md', 'document.md'}
    if kind == '.docx':
        required.update(('word-content.json', 'word_package/word/document.xml'))
        data = json.loads(bundle_file(directory, 'word-content.json').read_text(encoding='utf-8'))
        required.update(data['original_parts'])
    if kind != '.pdf' and count:
        required.add('word-rendered.pdf')
    for page in pages:
        stem = f"pages/page-{page['page']:04d}"
        for field, suffix in (('image','.png'),('layout','.json'),('markdown','.md'),('text','.txt')):
            name = stem+suffix
            if page[field] != name:
                raise ValueError(f'第 {page["page"]} 页的证据路径不对应原页')
            required.add(name)
        if page.get('ocr_evidence'):
            name = stem+'.ocr.json'
            if page['ocr_evidence'] != name:
                raise ValueError(f'第 {page["page"]} 页的 OCR 路径不对应原页')
            required.add(name)
        elif page['ocr'] != 'not_requested':
            raise ValueError(f'第 {page["page"]} 页缺少 OCR 结果文件')
    checksums = manifest['artifacts']
    if not isinstance(checksums, dict) or required.difference(checksums):
        raise ValueError('文档提取清单缺少必需的证据文件')
    for name, checksum in checksums.items():
        if fingerprint(bundle_file(directory, name)) != checksum:
            raise ValueError(f'文档证据指纹已变化：{name}')
    return manifest


def verify_original(directory, source):
    manifest = verify_bundle(directory, fingerprint(source))
    if manifest['kind'] != source.suffix.lower():
        raise ValueError('原文文件类型与提取清单不一致')
    if manifest['kind'] == '.pdf':
        import pymupdf

        with pymupdf.open(source) as original:
            if original.needs_pass or len(original) != manifest['page_count']:
                raise ValueError('提取的物理页数与原 PDF 不符')
    return manifest


def render(page, destination, dpi, clip=None):
    import pymupdf

    box = clip if clip is not None else page.rect
    scale = min(dpi/72, 3500/max(box.width, box.height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False, annots=True)
    pixmap.save(destination)
    return dict(width=pixmap.width, height=pixmap.height, dpi=round(scale*72, 2))


def coordinates(values):
    return [round(float(number), 3) for number in values]


def inspect_page(page, analyze_tables):
    import pymupdf

    blocks, lines, formula_candidates, captions = [], [], [], []
    for block in page.get_text('dict', flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES,
                               sort=True)['blocks']:
        if 'lines' not in block:
            continue
        ordered = []
        for line in block['lines']:
            spans = [dict(text=s['text'], bbox=coordinates(s['bbox']), origin=coordinates(s['origin']),
                          font=s['font'], size=round(s['size'], 3), flags=s['flags']) for s in line['spans']]
            text = ''.join(s['text'] for s in spans)
            number = len(lines)+1
            lines.append(text)
            ordered.append(dict(line=number, text=text, bbox=coordinates(line['bbox']),
                                direction=list(line['dir']), spans=spans))
            if MATH.search(text):
                formula_candidates.append(number)
            if CAPTION.search(text):
                captions.append(number)
        blocks.append(dict(bbox=coordinates(block['bbox']), lines=ordered))
    drawings = page.get_drawings()
    vectors = [dict(bbox=coordinates(item['rect']), kind=item['type'], sequence=item.get('seqno'))
               for item in drawings]
    images = [dict(bbox=coordinates(img['bbox']), width=img['width'], height=img['height'])
              for img in page.get_image_info()]
    tables, issues = [], []
    if analyze_tables and drawings:
        try:
            for table in page.find_tables(strategy='lines_strict', paths=drawings).tables:
                header = table.header
                tables.append(dict(bbox=coordinates(table.bbox), rows=table.extract(),
                                   cells=[[coordinates(cell) if cell else None for cell in row.cells]
                                          for row in table.rows],
                                   header=dict(names=header.names, external=header.external,
                                               bbox=coordinates(header.bbox))))
        except (ValueError, TypeError, IndexError, RuntimeError) as exc:
            issues.append(f'表格提取异常，请核对原页：{type(exc).__name__}')
    links = [dict(kind=link['kind'], bbox=coordinates(link['from']), uri=link.get('uri'),
                  page=link.get('page')) for link in page.get_links()]
    annotations = [dict(type=annot.type[1], bbox=coordinates(annot.rect),
                        text=annot.info.get('content'), title=annot.info.get('title'))
                   for annot in page.annots() or ()]
    return dict(blocks=blocks, lines=lines, formula_candidates=formula_candidates, captions=captions,
                images=images, vector_count=len(drawings), vectors=vectors, tables=tables, links=links,
                annotations=annotations, issues=issues)


def read_pdf(source, output, dpi, analyze_tables):
    import pymupdf

    (output/'pages').mkdir()
    entries = []
    with pymupdf.open(source) as pdf:
        if pdf.needs_pass or not len(pdf):
            raise ValueError('PDF 无页或需要密码')
        for number, page in enumerate(pdf, 1):
            stem = f'pages/page-{number:04d}'
            image = stem+'.png'
            figure = render(page, output/image, dpi)
            rotation = page.rotation
            if rotation:
                page.set_rotation(0)
            try:
                layout = inspect_page(page, analyze_tables)
            finally:
                if rotation:
                    page.set_rotation(rotation)
            text = '\n'.join(layout['lines'])
            entry = dict(page=number, label=page.get_label(), image=image, layout=stem+'.json',
                         markdown=stem+'.md', text=stem+'.txt', pixels=figure,
                         rotation=page.rotation, clip_box=coordinates(page.rect * page.derotation_matrix),
                         coordinate_system='PyMuPDF unrotated page points; page image uses displayed rotation',
                         native_characters=len(text.strip()), replacement_characters=text.count('\ufffd'),
                         image_count=len(layout['images']), vector_count=layout['vector_count'],
                         table_candidates=len(layout['tables']), formula_line_candidates=layout['formula_candidates'],
                         caption_candidates=layout['captions'], issues=layout['issues'], ocr='not_requested')
            if entry['native_characters'] < 40 or entry['replacement_characters']:
                entry['issues'].append('原生文字稀少或含替代字符，须核对页图')
            write_json(output/entry['layout'], layout)
            (output/entry['text']).write_text(text, encoding='utf-8')
            entries.append(entry)
        return entries, pdf.get_toc()


def apply_ocr(entries, output, mode, forced, language):
    selected = [entry for entry in entries if entry['page'] in forced or
                mode == 'auto' and (entry['native_characters'] < 40 or entry['replacement_characters'])]
    if not selected:
        return
    results = {}
    error = '本机 OCR 引擎不可用'
    shell = shutil.which('powershell.exe') if os.name == 'nt' else None
    if shell:
        request = output/'.ocr-request.json'
        write_json(request, [str(output/entry['image']) for entry in selected])
        try:
            process = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-File',
                                      str(Path(__file__).with_name('document_ocr.ps1')),
                                      '-Images', str(request), '-Language', language],
                                     capture_output=True, check=False, timeout=max(60, 15*len(selected)))
            error = 'Windows OCR 未返回该页结果'
            for line in process.stdout.decode('utf-8-sig', errors='replace').splitlines():
                try:
                    result = json.loads(line)
                    results[result['file']] = result
                except (ValueError, KeyError, TypeError):
                    continue
            if process.returncode and not results:
                error = 'Windows OCR 初始化失败或未安装该语言'
        except (OSError, subprocess.TimeoutExpired):
            error = '本地 OCR 启动失败或超时'
        finally:
            request.unlink(missing_ok=True)
    for entry in selected:
        image = Path(entry['image'])
        result = results.get(image.name, dict(status='unavailable', error=error, lines=[]))
        path = image.with_suffix('.ocr.json')
        write_json(output/path, result)
        entry.update(ocr=result['status'], ocr_evidence=path.as_posix())
        if result['status'] != 'ok':
            entry['issues'].append(result.get('error') or 'OCR 未识别出文字，须读原页')


def render_word(source, stage):
    paths = (shutil.which('soffice'), shutil.which('soffice.com'),
             'C:/Program Files/LibreOffice/program/soffice.com' if os.name == 'nt' else None)
    converter = next((str(Path(path).resolve()) for path in paths if path and Path(path).is_file()), None)
    if not converter:
        return None
    out, profile = stage/'render', stage/'office-profile'
    out.mkdir()
    user_profile = profile/'user'
    user_profile.mkdir(parents=True)
    (user_profile/'registrymodifications.xcu').write_text(
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Writer/Content/Update">'
        '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item></oor:items>', encoding='utf-8')
    with (stage/'office.log').open('wb') as log:
        subprocess.run([converter, f'-env:UserInstallation={profile.as_uri()}', '--headless', '--norestore',
                        '--convert-to', 'pdf:writer_pdf_Export', '--outdir', str(out), str(source)],
                       stdout=log, stderr=subprocess.STDOUT, timeout=180, check=True)
    converted = out/(source.stem+'.pdf')
    return converted if converted.is_file() else None


def markdown_page(output, entry, prefix):
    layout = json.loads((output/entry['layout']).read_text(encoding='utf-8'))
    link = lambda key: entry[key] if prefix else Path(entry[key]).name
    result = [f"## 第 {entry['page']} 页",
              f'[原页图像]({link("image")}) · [文字坐标和表格单元格]({link("layout")})']
    result.extend(f'- {issue}' for issue in entry['issues'])
    result.extend(f'{line:04d} | {text}' for line, text in enumerate(layout['lines'], 1))
    for number, table in enumerate(layout['tables'], 1):
        result.append(f'表格候选 {number}，坐标 {table["bbox"]}，列名 {table["header"]["names"]}')
        result.extend(' | '.join(str(cell).replace('\n', ' / ') if cell is not None else '[合并或空缺]'
                                 for cell in row) for row in table['rows'])
    if entry.get('ocr_evidence'):
        result.append(f'本地 OCR 候选 · [{entry["ocr"]}]({link("ocr_evidence")})')
        ocr = json.loads((output/entry['ocr_evidence']).read_text(encoding='utf-8'))
        result.extend(row['text'] for row in ocr['lines'])
    return '\n\n'.join(result) + '\n'


def build(source, destination, dpi=165, ocr='auto', ocr_pages=(), language='zh-Hans', tables=True):
    source, destination = source.resolve(), destination.resolve()
    if destination.exists():
        raise FileExistsError(f'输出目录已经存在：{destination}')
    if source.suffix.lower() not in ('.pdf', '.docx', '.doc'):
        raise ValueError('支持 PDF、DOCX 或可由 LibreOffice 渲染的 DOC')
    destination.parent.mkdir(parents=True, exist_ok=True)
    original_hash = fingerprint(source)
    with TemporaryDirectory(prefix='.document-', dir=destination.parent) as staging:
        stage = Path(staging)
        output = stage/'bundle'
        output.mkdir()
        notes, word, entries, outline = [], None, [], []
        view = source
        if source.suffix.lower() == '.docx':
            from word_evidence import extract_word

            word = extract_word(source, output)
            write_json(output/'word-content.json', word)
        if source.suffix.lower() != '.pdf':
            try:
                view = render_word(source, stage)
            except (OSError, subprocess.SubprocessError):
                view = None
            if view is None:
                notes.append('Word 渲染不可用，请用原件核对图形与版式')
                if word is None:
                    raise ValueError('DOC 需要可用的 LibreOffice 转换')
            else:
                shutil.copyfile(view, output/'word-rendered.pdf')
                notes.append('Word 页码来自 LibreOffice 本次渲染；DOCX 同时保留原生 XML')
        if view:
            entries, outline = read_pdf(view, output, dpi, tables)
        if set(ocr_pages)-{entry['page'] for entry in entries}:
            raise ValueError('请求 OCR 的页码超出文档范围')
        apply_ocr(entries, output, ocr, set(ocr_pages), language)
        index = [f'# {source.stem}', f'原件指纹 SHA-256 {original_hash}', *notes,
                 '[正文汇编](document.md) · [覆盖清单](manifest.json)',
                 '页图是视觉证据；栏目顺序、公式和表格定位为程序候选。关键内容请回看原页。']
        complete = [f'# {source.stem}', '逐页正文和原始结构。图形、公式与表格的视觉细节请查相应原页。']
        if word:
            from word_evidence import markdown_blocks

            index.append('[Word 结构数据及公式](word-content.json)')
            complete.append('## Word 原生内容')
            for part in word['parts']:
                complete.extend((f"### {part['source']}", *markdown_blocks(part['blocks'])))
        for entry in entries:
            (output/entry['markdown']).write_text(markdown_page(output, entry, False), encoding='utf-8')
            links = f'[{entry["page"]} 页]({entry["markdown"]}) · [原页]({entry["image"]})'
            flags = [f'文字 {entry["native_characters"]} 字符', f'式 {len(entry["formula_line_candidates"])} 行候选',
                     f'表 {entry["table_candidates"]} 候选', f'OCR {entry["ocr"]}', *entry['issues']]
            index.append('- '+links+' · '+' · '.join(flags))
            complete.append(markdown_page(output, entry, True))
        (output/'index.md').write_text('\n\n'.join(index)+'\n', encoding='utf-8')
        (output/'document.md').write_text('\n\n'.join(complete)+'\n', encoding='utf-8')
        if fingerprint(source) != original_hash:
            raise ValueError('原文在提取期间发生变化')
        manifest = dict(format=FORMAT, source=source.name, sha256=original_hash, kind=source.suffix.lower(),
                        page_count=len(entries), pages=entries, outline=outline, notes=notes,
                        markdown='document.md', index='index.md',
                        word_content='word-content.json' if word else None)
        manifest['artifacts'] = {path.relative_to(output).as_posix(): fingerprint(path)
                                 for path in sorted(output.rglob('*')) if path.is_file()}
        write_json(output/'manifest.json', manifest)
        output.rename(destination)
    return manifest


def crop(source, page_number, rect, output, dpi):
    import pymupdf

    with pymupdf.open(source) as pdf:
        if not 1 <= page_number <= len(pdf):
            raise ValueError('页码超出文档范围')
        page = pdf[page_number-1]
        box = (pymupdf.Rect(*rect) * page.rotation_matrix) & page.rect
        if box.is_empty or not all(math.isfinite(x) for x in box):
            raise ValueError('裁图区域为空或坐标无效')
        if output.exists():
            raise FileExistsError('裁图已存在，请换新路径')
        return render(page, output, dpi, clip=box)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_subparsers(dest='command', required=True)
    extract = action.add_parser('extract')
    extract.add_argument('source', type=Path)
    extract.add_argument('output', type=Path)
    extract.add_argument('--dpi', type=int, default=165)
    extract.add_argument('--ocr', choices=('auto', 'off'), default='auto')
    extract.add_argument('--ocr-page', type=int, action='append', default=[])
    extract.add_argument('--ocr-language', default='zh-Hans')
    extract.add_argument('--skip-tables', action='store_true')
    verify = action.add_parser('verify')
    verify.add_argument('directory', type=Path)
    verify.add_argument('--source', required=True, type=Path)
    detail = action.add_parser('crop')
    detail.add_argument('source', type=Path)
    detail.add_argument('page', type=int)
    detail.add_argument('output', type=Path)
    detail.add_argument('--rect', nargs=4, required=True, type=float)
    detail.add_argument('--dpi', type=int, default=300)
    args = parser.parse_args()
    try:
        if args.command != 'verify' and not 72 <= args.dpi <= 600:
            raise ValueError('DPI 需介于 72 到 600')
        if args.command == 'extract':
            result = build(args.source, args.output, args.dpi, args.ocr, args.ocr_page,
                           args.ocr_language, not args.skip_tables)
            result = dict(output=str(args.output), pages=result['page_count'], sha256=result['sha256'],
                          review_pages=[page['page'] for page in result['pages'] if page['issues']],
                          visual_candidates=sum(bool(page['formula_line_candidates'] or page['caption_candidates']
                                                     or page['table_candidates']) for page in result['pages']),
                          notes=result['notes'])
        elif args.command == 'verify':
            manifest = verify_original(args.directory,args.source)
            result = dict(status='integrity_verified',kind=manifest['kind'],sha256=manifest['sha256'],
                          pages=manifest['page_count'],files=len(manifest['artifacts']),
                          pages_with_issues=[page['page'] for page in manifest['pages'] if page['issues']],
                          notes=manifest['notes'])
        else:
            result = crop(args.source, args.page, args.rect, args.output, args.dpi)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, ImportError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
