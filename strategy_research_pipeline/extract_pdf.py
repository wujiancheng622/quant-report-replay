from pathlib import Path
import json
import sys

def raw_pages(source, fallback):
    if fallback:
        import pymupdf
        with pymupdf.open(source) as pdf:
            if pdf.needs_pass:
                raise ValueError('PDF 需要密码')
            for page in pdf:
                yield page.get_text(sort=True), bool(page.get_image_info())
    else:
        import pdfplumber
        with pdfplumber.open(source) as pdf:
            for page in pdf.pages:
                yield page.extract_text(), bool(page.images)


def main():
    source,destination = map(Path,sys.argv[1:3])
    pages = []
    coverage = []
    first_line = 3
    fallback = '--pymupdf' in sys.argv[4:]
    for i, (text,has_image) in enumerate(raw_pages(source,fallback),1):
        body = (text or '').strip()
        text_characters = len(body)
        if not body:
            body = '[本页没有可抽取文字，请查看原页图像。]'
        last_line = first_line + body.count('\n')
        coverage.append(dict(page=i,text_characters=text_characters,has_image=has_image,
                             first_line=first_line,last_line=last_line))
        pages.append(f'\n--- PDF 第 {i} 页 ---\n{body}')
        first_line = last_line + 3
    if not pages:
        raise ValueError('PDF 没有可读页面')
    destination.write_text('\n'.join(pages), encoding='utf-8')
    if len(sys.argv)>3:
        Path(sys.argv[3]).write_text(json.dumps(dict(pages=coverage,engine='pymupdf' if fallback else 'pdfplumber'),
                                               ensure_ascii=False)+'\n',encoding='utf-8')


if __name__ == '__main__':
    main()
