"""Public presentation excludes server accounting and provider billing details."""
import re

FINANCIAL = re.compile(r'\b(?:USD|EUR|billing|pricing|costs?|paid|credits?|spending|funds|payment|charged)\b|(?:provider|API|reported|recorded|unknown|another)\s+charges?\b|\$\s*\d', re.I)
PUBLIC_ERROR = 'The analysis needs attention. Completed work is saved. Retry or contact the administrator.'


def public_text(value):
    if isinstance(value, str) and value.startswith('Google quota or rate limit reached;'):
        # Preserve an actionable service error without exposing account details.
        return 'Google quota or rate limit reached (HTTP 429). Completed work is saved. Wait before retrying; if this persists, contact the administrator to check the Google project quota.'
    if isinstance(value, str) and FINANCIAL.search(value):
        return PUBLIC_ERROR
    return value


def public_review(review):
    result = {k: v for k, v in review.items() if k not in
              ('attempts', 'spent', 'unknown_costs', 'token_usage')}
    result['estimate'] = {'available': bool(review.get('estimate', {}).get('available'))}
    result['error'] = public_text(review.get('error'))
    result['parts'] = [{**p, 'note': ('Datasheet will be selected automatically when analysis continues.' if p['status']=='unresolved' else public_text(p['note']))} for p in review.get('parts', [])]
    return result


def public_report(text):
    # Historical reports remain intact on disk; strip their accounting section on delivery.
    text = re.sub(r'^## Usage\s*\n.*?(?=^## |\Z)', '', text, flags=re.M | re.S)
    return '\n'.join(public_text(line) for line in text.split('\n'))
