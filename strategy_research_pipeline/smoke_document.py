"""Document evidence regression on small local fixtures."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pymupdf

from document_extract import build, crop, fingerprint, verify_original, write_json
from research_tools import docx_section
from word_evidence import M, W


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def expect_rejected(action, reason):
    try:
        action()
    except ValueError as exc:
        assert reason in str(exc), exc
    else:
        raise AssertionError(f'Integrity fault accepted: {reason}')


def pdf_fixture(path):
    with pymupdf.open() as document:
        p = document.new_page()
        p.insert_text((45,40), 'Report formula: weight(t-1) = (a-b)/c')
        for x in (40, 150, 250):
            p.draw_line((x, 62), (x, 122))
        for y in (62, 92, 122):
            p.draw_line((40, y), (250, y))
        for x, y, v in ((55,80,'Factor'), (160,80,'Return %'), (55,110,'Growth'), (160,110,'-12.50')):
            p.insert_text((x,y),v)
        p.insert_text((45,790),'Footnote: percent per year; negative sign is meaningful.')
        p.add_text_annot((45, 755),'Annotation evidence')
        p.set_rotation(90)
        with pymupdf.open() as raster_source:
            page = raster_source.new_page(width=320,height=160)
            page.insert_text((32,80),'READY 2026',fontsize=26)
            raster = page.get_pixmap(matrix=pymupdf.Matrix(2,2))
        scan = document.new_page(width=320,height=160)
        scan.insert_image(scan.rect,pixmap=raster)
        document.save(path)


def word_fixture(path):
    ooxml = {
        '[Content_Types].xml': '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
        <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
        <Default Extension="xml" ContentType="application/xml"/>
        <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        <Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>
        </Types>''',
        '_rels/.rels': '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
          Target="word/document.xml"/></Relationships>''',
        'word/_rels/document.xml.rels': '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
          Target="footnotes.xml"/></Relationships>''',
        'word/document.xml': f'''<w:document xmlns:w="{W[1:-1]}" xmlns:m="{M[1:-1]}"><w:body>
        <w:p><w:r><w:t>Rule</w:t></w:r><m:oMath><m:f>
        <m:num><m:sSub><m:e><m:r><m:t>IC</m:t></m:r></m:e>
        <m:sub><m:r><m:t>t-1</m:t></m:r></m:sub></m:sSub></m:num>
        <m:den><m:r><m:t>N</m:t></m:r></m:den></m:f></m:oMath>
        <w:r><w:footnoteReference w:id="1"/></w:r></w:p>
        <w:tbl><w:tblGrid><w:gridCol w:w="1000"/><w:gridCol w:w="1000"/></w:tblGrid>
        <w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>Merged heading</w:t></w:r></w:p></w:tc></w:tr>
        <w:tr><w:tc><w:p><w:r><w:t>Drawdown</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>-12.50%</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>''',
        'word/footnotes.xml': f'''<w:footnotes xmlns:w="{W[1:-1]}"><w:footnote w:id="1">
        <w:p><w:r><w:t>Unknown parameters must be checked.</w:t></w:r></w:p>
        </w:footnote></w:footnotes>''',
    }
    with ZipFile(path, 'w') as archive:
        for name, value in ooxml.items():
            archive.writestr(name, value)


def smoke():
    with TemporaryDirectory(prefix='extract-evidence-test-') as temp:
        root = Path(temp)
        source = root/'fixture.pdf'
        pdf_fixture(source)
        dest = root/'pdf'
        report = build(source,dest)
        assert report['page_count']==2 and report['sha256']==fingerprint(source)
        assert verify_original(dest,source)==report
        assert all(fingerprint(dest/name)==digest for name,digest in report['artifacts'].items())
        first, second = report['pages']
        assert first['rotation']==90 and second['native_characters']==0
        data = read(dest/first['layout'])
        assert data['tables'][0]['rows'][1]==['Growth','-12.50']
        assert data['annotations'][0]['text']=='Annotation evidence'
        assert any('Footnote: percent' in line for line in data['lines'])
        assert all((dest/page['image']).is_file() for page in (first,second))
        sc = read(dest/second['ocr_evidence'])
        if sc['status']=='ok':
            assert any('2026' in line['text'] for line in sc['lines'])
        print('PDF: multi-page, rotated, vector table, footnote, annotations and scanned page',sc['status'])
        clipped = crop(source,1,(40,62,250,122),root/'crop.png',300)
        assert clipped['height']>clipped['width'] and (root/'crop.png').stat().st_size>0
        image = dest/second['image']
        original = image.read_bytes()
        image.write_bytes(b'changed')
        expect_rejected(lambda:verify_original(dest,source),'证据指纹已变化')
        image.unlink()
        expect_rejected(lambda:verify_original(dest,source),'文档证据缺失')
        image.write_bytes(original)
        write_json(dest/'manifest.json',{**report, 'pages':[first], 'page_count':1})
        expect_rejected(lambda:verify_original(dest,source),'物理页数')
        write_json(dest/'manifest.json',report)
        expect_rejected(lambda:verify_original(dest,root/'crop.png'),'原件指纹不符')
        print('Integrity: modified and missing page image, omitted physical page and wrong source rejected')
        docx = root/'fixture.docx'
        word_fixture(docx)
        word = root/'word'
        report = build(docx,word,ocr='off')
        assert verify_original(word,docx)==report
        body = read(word/report['word_content'])
        assert body['formulas'][0]['preview']=='fraction(subscript(IC, t-1), N)'
        assert docx_section(docx,0,1)['blocks'][0]['formula_previews']==[
            dict(preview='fraction(subscript(IC, t-1), N)', needs_source=False)]
        table = body['parts'][0]['blocks'][0]['blocks'][1]
        assert table['rows'][0][0]['span']=='2'
        assert 'Unknown parameters must be checked.' in (word/'document.md').read_text(encoding='utf-8')
        if report['page_count']:
            assert (word/'word-rendered.pdf').is_file()
        print('Word: formula, merged cells, footnote and rendered page count',report['page_count'])


if __name__ == '__main__':
    smoke()
