import json
import re
from html import escape
from datetime import datetime, timezone
from pathlib import Path
import unicodedata
from urllib.parse import quote
import bleach
import markdown
from .confidence import CONFIDENCE_LEVELS

def literal(text):
    text = str(text).replace('\n', ' ').replace('\r', ' ')
    return re.sub('([\\\\`*_{}\\[\\]()<>#+.!|~-])', '\\\\\\1', text)


def report_metadata(review):
    return '\n'.join(['# DiodeBug circuit review', '',
        '**Owner email:** '+literal(review.get('owner_email') or 'Unknown (legacy review)'),
        '**File:** '+literal(review['filename']),
        '**Created (UTC):** '+literal(review['created']),
        '**Model:** '+literal(review['model']), '**Review:** '+review['id'], ''])


def report_download_name(review):
    stem = Path(review['filename'].replace('\\','/')).stem
    stem = unicodedata.normalize('NFKD',stem).encode('ascii','ignore').decode()
    stem = re.sub(r'[^a-zA-Z0-9]+','-',stem).strip('-').lower()[:60].rstrip('-') or 'netlist'
    created = datetime.fromisoformat(review['created'].replace('Z','+00:00'))
    stamp = created.replace(tzinfo=created.tzinfo or timezone.utc).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return f"diodebug-{stem}-{stamp}-{review['id']}.md"


def downloadable_report(text, review):
    from .presentation import public_report
    # Refresh export metadata for historical reports without rewriting saved work.
    if text.startswith('# DiodeBug circuit review\n'):
        sections = re.split(r'(?=^## )',text,maxsplit=1,flags=re.M)
        if len(sections)==2:
            text=sections[1]
    return report_metadata(review)+'\n'+public_report(text)

def write_report(store, review_id):
    review = store.details(review_id)
    final = review['final']
    priority = {'Critical': 0, 'Major': 1, 'Minor': 2, 'Info': 3}
    lines = [report_metadata(review), '', '## Summary', '', literal(final['summary']), '', '## Confidence levels', '', 'Confidence describes evidence for the diagnosis; severity describes its consequence if true. These labels are not calibrated probabilities.', '']
    lines += [f'- **{level}:** {meaning}' for (level, meaning) in CONFIDENCE_LEVELS.items()]
    lines += ['', '## Findings', '']
    findings = sorted(final['findings'], key=lambda f: priority[f['severity']])
    for (index, finding) in enumerate(findings, 1):
        lines += [f"### {index}. {literal(finding['title'])}", '', f"**Severity:** {finding['severity']} · **Confidence:** {finding['confidence']}", '', literal(finding['evidence']), '', '**Connections:** ' + ', '.join((literal(f"{c['ref']}.{c['pin']} → [{c['net_id']}] {review['graph']['nets'][c['net_id']]['name']}") for c in finding['connections'])), '', '**Recommendation:** ' + literal(finding['recommendation']), '']
        if finding.get('absent_pins'):
            lines += ['**Pins absent from the export:** ' + ', '.join((literal(p['ref'] + '.' + p['pin']) for p in finding['absent_pins'])), '']
        for citation in finding['datasheet_citations']:
            part = next((p for p in review['parts'] if p['document_id'] == citation['document_id']))
            link = f"/reviews/{review_id}/parts/{quote(part['ref'], safe='')}/pdf#page={citation['page']}"
            lines += [f"- [{literal(part['part_number'])} datasheet, PDF page {citation['page']}]({link}): {literal(citation['evidence'])}"]
        for citation in finding.get('web_datasheet_citations', []):
            link = quote(citation['url'].split('#', 1)[0], safe=':/?&=%+@')
            if citation['page'] is not None:
                link += '#page=' + str(citation['page'])
            label = 'Web datasheet' + (f", PDF page {citation['page']}" if citation['page'] is not None else '; page unavailable')
            lines += [f"- [{label}]({link}): {literal(citation['evidence'])}"]
        lines += ['', '**Source finding IDs:** ' + ', '.join(finding['source_ids']), '']
    if not findings:
        lines += ['No supported issues were retained. This does not certify the circuit as error-free.', '']
    lines += ['## Datasheet coverage', '']
    for part in review['parts']:
        document = store.rows('SELECT * FROM documents WHERE id=?', (part['document_id'],)) if part['document_id'] else []
        source = document[0]['source_url'] if document else 'No PDF retrieved'
        if part['status'] == 'delegated':
            source = 'See per-task web retrieval coverage below'
        lines += [f"- {literal(part['ref'])}: {literal(part['part_number'])} — {part['status']}; {literal(source)}. {literal(part['note'])}"]
    lines += ['', '## Review limitations', '']
    limitations = ['Model-generated claims require engineering review. Netlist evidence cannot verify PCB layout or unprovided operating conditions.']
    limitations += review['graph'].get('warnings', []) + review['decomposition'].get('limitations', []) + final['limitations']
    for task in review['tasks']:
        if task['result']:
            limitations += [task['name'] + ': ' + item for item in json.loads(task['result'])['limitations']]
    limitations += [f"{p['ref']}: datasheet explicitly skipped. {p['note']}" for p in review['parts'] if p['status'] == 'skipped']
    limitations += [f"{p['ref']}: {p['note']}" for p in review['parts'] if p['status'] in ('selected', 'missing')]
    lines += ['- ' + literal(item) for item in dict.fromkeys(limitations)]
    verification = store.folder(review_id)/'verification.json'
    if review['settings'].get('engine_version') == 'specialist-v2' and verification.exists():
        audit = json.loads(verification.read_text())
        lines += ['', '## Verification decisions', '',
                  'Each source claim has a recorded verification decision. An incomplete check keeps the finding at low confidence. Read the reasons alongside the original claim; a retained record is not independent engineering certification.', '']
        for decision in audit['decisions']:
            lines += [f"- **{literal(decision['source_id'])}: {literal(decision['decision'])}** — {literal(decision['reason'])} Exception check: {literal(decision['exception_check'])}"]
        checks = [(t['name'],c) for t in review['tasks'] if t['result'] for c in json.loads(t['result']).get('checks',[])]
        lines += ['', '## Scope checks', '']
        lines += [f"- **{literal(name)} — {literal(c['status'])}:** {literal(c['check'])}. {literal(c['evidence'])}" for name,c in checks]
    if final['dismissed']:
        lines += ['', '## Dismissed source findings', '']
        lines += [f"- {item['source_id']}: {literal(item['reason'])}" for item in final['dismissed']]
    text = '\n'.join(lines)
    folder = store.folder(review_id)
    temp = folder / 'report.md.tmp'
    temp.write_text(text, encoding='utf-8')
    temp.replace(folder / 'report.md')
    return text

def safe_markdown(text):
    rendered = markdown.markdown(text, extensions=['tables'])
    return bleach.clean(rendered, tags={'p', 'h1', 'h2', 'h3', 'h4', 'ul', 'ol', 'li', 'strong', 'em', 'code', 'pre', 'blockquote', 'a', 'hr', 'br', 'table', 'thead', 'tbody', 'tr', 'td', 'th'}, attributes={'a': ['href', 'title']}, protocols={'https', 'http'}, strip=True)


def web_report(text):
    """Keep one report source; fold reference material only in the web view."""
    folded = {'Confidence levels', 'Datasheet coverage', 'Verification decisions',
              'Scope checks', 'Dismissed source findings'}
    sections = re.split(r'(?=^## )', text, flags=re.M)
    output = []
    for section in sections:
        if section.startswith('# DiodeBug circuit review\n'):
            # Filename/model already appear above the web report. Keep the
            # complete metadata in the downloadable Markdown.
            continue
        title = section.split('\n',1)[0].removeprefix('## ').strip()
        html = safe_markdown(section)
        if title in folded:
            html = f'<details><summary>{escape(title)}</summary>{html}</details>'
        output.append(html)
    # Add only application-generated attributes after sanitization, to local PDFs.
    html = '\n'.join(output)
    html = re.sub(r'<p><strong>Severity:</strong> (Critical|Major|Minor|Info) · <strong>Confidence:</strong> (high|medium|low)</p>',
                  lambda m: f'<p class="finding-meta"><span class="badge severity-{m[1].lower()}">Severity: {m[1]}</span> <span class="badge">Confidence: {m[2]}</span></p>', html)
    return re.sub(r'<a href="(/reviews/[^"<>]+/parts/[^"<>]+/pdf(?:#[^"<>]*)?)"',
                  r'<a target="_blank" rel="noopener" href="\1"', html)
