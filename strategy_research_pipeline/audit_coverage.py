"""Prove that required audit material reached the exact submitted evidence packet."""
from hashlib import sha256
import json
import re

from v1_handoff import RULE_FIELDS, digest, inside, read_json


PAGE_MARKER = re.compile(
    r'^[ \t]*---[ \t]*(?:PDF[ \t]+第[ \t]*([0-9]+)[ \t]*页|PAGE[ \t]+([0-9]+))[ \t]*---[ \t]*\r?$',
    re.MULTILINE | re.IGNORECASE,
)


class MissingCoverage(ValueError):
    """Material required by local policy is missing or not verifiably complete."""


def page_sections(text):
    markers = list(PAGE_MARKER.finditer(text))
    ends = [marker.start() for marker in markers[1:]] + [len(text)]
    return {int(marker[1] or marker[2]): text[marker.start():end]
            for marker, end in zip(markers, ends)}


def readable_pages(text):
    return {page:section for page,section in page_sections(text).items()
            if section.partition('\n')[2].strip() and '本页没有可抽取文字' not in section}


def references(job, protocol, source):
    contract = protocol.get('rule_contract') or {}
    needs_pages = [key for key in RULE_FIELDS if contract.get(key,{}).get('kind') in ('paper','mixed')]
    approved = job/'dual-design/approved.json'
    if approved.is_file():
        record = read_json(approved)
        path = inside(job,'dual-design/design_spec.json')
        design = read_json(path)
        if (digest(path)!=record['design_sha256'] or digest(inside(job,'source.pdf'))!=record['source_sha256']
                or design['rule_contract']!=contract or design['source_kind']!=protocol.get('source_kind')):
            raise MissingCoverage('批准规格与本轮冻结协议的来源要求不一致')
        handoff = design.get('handoff')
        if handoff is not None:
            citations = handoff['original_pages']
            if any(not citations.get(key) for key in needs_pages):
                raise MissingCoverage('冻结的原文规则缺少所需原页映射')
            return sorted({page for key in RULE_FIELDS for page in citations.get(key,[])})
    if not needs_pages and all(contract.get(key,{}).get('kind')=='assumption' for key in RULE_FIELDS):
        return []
    # Legacy plans lack a trustworthy page map. Require the complete readable original.
    if not source.is_file():
        raise MissingCoverage('缺少原文文本，无法形成独审必需页清单')
    pages = sorted(readable_pages(source.read_text(encoding='utf-8-sig')))
    if not pages:
        raise MissingCoverage('旧规格没有原页映射，原文也无可核验页')
    return pages


def requirements(job, book, ledger, dependencies, account):
    protocol = book/'protocol.json'
    source = job/'source.txt'
    pages = references(job,read_json(protocol),source)
    paths = [(protocol,'full'),(ledger,'ledger')]
    if pages:
        paths.append((source,'pages'))
    if not dependencies:
        raise MissingCoverage('缺少封存回放入口或必要代码清单')
    paths.extend((path,'full') for path in dependencies)
    paths.extend([(book/'replay_seal.json','full'),(book/'replay_inputs.json','full'),(account,'full')])
    seal = read_json(book/'replay_seal.json')
    if 'sample_check_sha256' in seal:
        paths.extend((book/name,'full') for name in ('replay_sample_result.json','replay_sample_plan.json'))
    result = {}
    for path,mode in paths:
        relative = path.resolve().relative_to(job).as_posix()
        result[relative] = {'mode':mode,'sha256':digest(path) if path.is_file() else None}
        if mode=='pages':
            result[relative]['pages'] = pages
    return result


def packet_bodies(packet, receipt):
    """Read each actual body by generated header and recorded character extent."""
    start = 0
    found = {}
    for item in receipt:
        name = item['artifact']
        header = f"\n--- {item['name']} （文件 {name}） ---\n"
        if name in found or not packet.startswith(header,start) and (
                start!=0 or header not in packet):
            raise MissingCoverage('独审材料正文与交接清单的段落顺序不符')
        if start==0:
            start = packet.index(header)+len(header)
        else:
            start += len(header)
        end = start+item['chars']
        suffix = '\n--- 结束 ---\n'
        if not packet.startswith(suffix,end):
            raise MissingCoverage('独审材料实际范围与清单不符')
        body = packet[start:end]
        if 'delivered_sha256' in item and item['delivered_sha256']!=sha256(body.encode('utf-8')).hexdigest():
            raise MissingCoverage(f'独审材料实际交付指纹不符：{name}')
        found[name] = (item,body)
        start = end+len(suffix)
    return found


def verify(job, packet, receipt, required, ledger_projection):
    delivered = packet_bodies(packet,receipt)
    scope = {item['artifact']:item['coverage'] for item in receipt}
    if not packet.endswith('\n实际交接范围（文件身份及引用位置）：\n'+json.dumps(scope,ensure_ascii=False)):
        raise MissingCoverage('独审可引用范围与投递正文末尾的清单不符')
    gaps = []
    for name, spec in required.items():
        item, body = delivered.get(name,({},''))
        if not spec['sha256'] or item.get('sha256')!=spec['sha256'] or not body:
            gaps.append(f'{name} 缺完整对应材料')
            continue
        kind = spec['mode']
        if kind=='ledger':
            if body!=ledger_projection:
                gaps.append(f'{name} 缺已绑定逐日账本的完整核算投影')
        elif kind=='full':
            if body!=inside(job,name).read_text(encoding='utf-8-sig'):
                gaps.append(f'{name} 必需内容未完整交付')
        elif kind=='pages':
            actual = readable_pages(body)
            originals = readable_pages(inside(job,name).read_text(encoding='utf-8-sig'))
            missing = [page for page in spec['pages'] if page not in originals or actual.get(page)!=originals[page]]
            if missing:
                gaps.append(f'{name} 缺完整原页 {missing}')
    if gaps:
        raise MissingCoverage('独审必要证据待核：'+'；'.join(gaps))
