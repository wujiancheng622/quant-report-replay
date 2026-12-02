"""Read DOCX content and source relationships without activating embedded objects."""

import posixpath
import re
import shutil
from pathlib import PurePosixPath, PureWindowsPath
from xml.etree import ElementTree as ET
from zipfile import ZipFile


W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
M = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'
PART = re.compile(r'word/(document|footnotes|endnotes|header\d+|footer\d+|comments)\.xml')


def math_text(node):
    role = node.tag.removeprefix(M)
    if role == 't':
        return node.text or ''
    if role.endswith('Pr'):
        return ''
    if role in ('oMath', 'r', 'num', 'den', 'e', 'sub', 'sup', 'deg'):
        members = [math_text(child) for child in node]
        return None if None in members else ''.join(members)
    parts = {
        'f': ('fraction', ('num', 'den')), 'sSub': ('subscript', ('e', 'sub')),
        'sSup': ('superscript', ('e', 'sup')), 'sSubSup': ('subsup', ('e', 'sub', 'sup')),
        'rad': ('radical', ('deg', 'e')), 'nary': ('nary', ('sub', 'sup', 'e')),
    }
    if role not in parts:
        return None
    name, fields = parts[role]
    values = []
    if role == 'nary':
        operator = node.find(f'{M}naryPr/{M}chr')
        # oMath uses summation as the default n-ary operator.
        values.append(operator.get(M+'val', '∑') if operator is not None else '∑')
    for field in fields:
        child = node.find(M+field)
        values.append(math_text(child) if child is not None else '')
    return None if None in values else f'{name}({", ".join(values)})'


def inline_text(node, formulas):
    if node.tag == M+'oMath':
        preview = math_text(node)
        formulas.append(dict(preview=preview, xml=ET.tostring(node, encoding='unicode')))
        return f'[公式 {len(formulas)}' + (f' | 结构预览 {preview}]' if preview is not None else ' | 查原件]')
    if node.tag in (W+'t', W+'delText'):
        return (node.text or '') if node.tag == W+'t' else f'[修订删除：{node.text or ""}]'
    if node.tag in (W+'br', W+'cr', W+'tab'):
        return '\t' if node.tag == W+'tab' else '\n'
    if node.tag in (W+'footnoteReference', W+'endnoteReference', W+'commentReference'):
        return f'[{node.tag.removeprefix(W)} {node.get(W+"id", "?")}]'
    if node.tag in (W+'drawing', W+'pict', W+'object'):
        # The package snapshot keeps every drawing relationship and actual asset.
        return '[图形或嵌入对象，查对应渲染页与原始部件]' + ''.join(
            inline_text(child, formulas) for child in node)
    return ''.join(inline_text(child, formulas) for child in node)


def blocks(element, formulas):
    result = []
    for child in element:
        if child.tag == W+'p':
            result.append(dict(type='paragraph', text=inline_text(child, formulas)))
        elif child.tag == W+'tbl':
            rows = []
            for row in child.findall(W+'tr'):
                cells = []
                for cell in row.findall(W+'tc'):
                    grid = cell.find(f'{W}tcPr/{W}gridSpan')
                    merge = cell.find(f'{W}tcPr/{W}vMerge')
                    cells.append(dict(span=grid.get(W+'val', '1') if grid is not None else '1',
                                      vertical_merge=merge.get(W+'val', 'continue') if merge is not None else None,
                                      blocks=blocks(cell, formulas)))
                rows.append(cells)
            result.append(dict(type='table', rows=rows))
        elif child.tag in (W+'tcPr', W+'sectPr', W+'pPr'):
            continue
        else:
            nested = blocks(child, formulas)
            if nested:
                result.append(dict(type=child.tag.removeprefix(W), id=child.get(W+'id'), blocks=nested))
    return result


def markdown_blocks(nodes):
    for node in nodes:
        if node['type'] == 'paragraph':
            yield node['text']
        elif node['type'] == 'table':
            for row, cells in enumerate(node['rows'], 1):
                cell_text = [' / '.join(markdown_blocks(cell['blocks'])) for cell in cells]
                yield f'表格第 {row} 行 | ' + ' | '.join(cell_text)
        else:
            if node.get('id') is not None:
                yield f"{node['type']} {node['id']}"
            yield from markdown_blocks(node['blocks'])


def extract_word(source, output):
    formulas, parts, original_parts = [], [], []
    with ZipFile(source) as archive:
        members = archive.namelist()
        if len(members) != len({name.casefold() for name in members}) or 'word/document.xml' not in members:
            raise ValueError('Word 包缺少主文档或部件同名')
        for name in members:
            path = PurePosixPath(name)
            if (not name.startswith('word/') or name.endswith('/') or '..' in path.parts
                    or '\\' in name or ':' in name or name != posixpath.normpath(name)
                    or any(PureWindowsPath(part).is_reserved() for part in path.parts)):
                continue
            if not (path.suffix in ('.xml', '.rels') or
                    len(path.parts)>2 and path.parts[1] in ('media', 'embeddings', 'charts', 'diagrams')):
                continue
            if name.lower().endswith(('.exe', '.dll', '.vbs', '.ps1', '.bat')):
                continue
            target = output/'word_package'/name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as original, target.open('xb') as copy:
                shutil.copyfileobj(original, copy)
            original_parts.append(target.relative_to(output).as_posix())
            if PART.fullmatch(name):
                xml = ET.parse(target).getroot()
                parts.append(dict(source=name, blocks=blocks(xml, formulas)))
    return dict(parts=parts, formulas=formulas, original_parts=original_parts)
