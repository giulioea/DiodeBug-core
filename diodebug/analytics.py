"""First-party event collection. Callers provide only typed, allowlisted metadata."""
import csv
import json
import math
import time

DAYS = 90
AUDIT_DAYS = 180
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cached_input_tokens')
COLUMNS = ('event', 'created', 'user_id', 'review_id', 'attempt_id', 'properties')
EVENT_FIELDS = {
    'user_logged_in': (),
    'registration_verified': (),
    'first_review_submitted': (),
    'additional_reviews_requested': (),
    'netlist_uploaded': ('source_format',),
    'model_selected': ('backend', 'model'),
    'review_started': (),
    'review_completed': (),
    'review_failed': (),
    'review_viewed': (),
    'review_downloaded': (),
    'review_feedback_submitted': ('category',),
    'analysis_token_used': TOKEN_FIELDS,
    'analysis_cost': ('basis', 'usd'),
}
FEEDBACK = {'helpful': 'Helpful findings', 'incorrect': 'Incorrect findings', 'missed': 'Missing findings'}


def record(db, event, user_id, review_id=None, attempt_id=None, **properties):
    if not user_id:  # Legacy ownerless reviews have no analytics identity.
        return
    if not properties.keys() <= set(EVENT_FIELDS[event]):
        raise ValueError('Unexpected analytics properties.')
    db.execute('''INSERT INTO product_events (event,created,user_id,review_id,attempt_id,properties)
                  VALUES (?,?,?,?,?,?) ON CONFLICT(event,attempt_id) DO NOTHING''',
               (event, time.time(), user_id, review_id, attempt_id, json.dumps(properties, allow_nan=False)))


def audit(db, actor_id, action, review_id=None):
    db.execute('INSERT INTO operator_audit (created,actor_id,review_id,action) VALUES (?,?,?,?)',
               (time.time(), actor_id, review_id, action))


def prune(db, current=None):
    current = time.time() if current is None else current
    db.execute('DELETE FROM product_events WHERE created<?', (current - DAYS * 86400,))
    db.execute('DELETE FROM operator_audit WHERE created<?', (current - AUDIT_DAYS * 86400,))


def export(db, stream):
    prune(db)
    writer = csv.writer(stream)
    writer.writerow(COLUMNS)
    writer.writerows(db.execute('SELECT ' + ','.join(COLUMNS) + ' FROM product_events ORDER BY id'))


def usage_counts(usage):
    aliases = {'input_tokens': 'prompt_tokens', 'output_tokens': 'completion_tokens'}
    counts = {}
    for field in TOKEN_FIELDS:
        value = usage.get(field, usage.get(aliases.get(field)))
        if value is None and field in ('reasoning_tokens', 'cached_input_tokens'):
            section = 'completion_tokens_details' if field == 'reasoning_tokens' else 'prompt_tokens_details'
            key = 'reasoning_tokens' if field == 'reasoning_tokens' else 'cached_tokens'
            details = usage.get(section)
            value = details.get(key) if isinstance(details, dict) else None
        if type(value) is int and value >= 0:
            counts[field] = value
    return counts


def valid_cost(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def gemini_estimate(settings, model, usage, *, search_queries=0):
    from .gemini_config import model_pricing
    rates = model_pricing(settings, model)
    counts = usage_counts(usage)
    if rates is None or not {'input_tokens', 'output_tokens'} <= counts.keys() or search_queries is None:
        return None
    # Standard list-price estimate before any free quotas or caching discounts.
    return ((counts['input_tokens'] * rates[0] +
             (counts['output_tokens'] + counts.get('reasoning_tokens', 0)) * rates[1]) / 1_000_000
            + search_queries * rates[2])


def record_attempt(db, attempt_id):
    row = db.execute('''SELECT a.usage,a.cost,a.estimated_cost,a.review_id,r.user_id
                        FROM attempts a JOIN reviews r ON a.review_id=r.id WHERE a.id=?''', (attempt_id,)).fetchone()
    counts = usage_counts(json.loads(row['usage'] or '{}'))
    if counts:
        record(db, 'analysis_token_used', row['user_id'], row['review_id'], attempt_id, **counts)
    if valid_cost(row['cost']):
        basis, usd = 'reported', row['cost']
    elif valid_cost(row['estimated_cost']):
        basis, usd = 'estimated', row['estimated_cost']
    else:
        basis, usd = 'unknown', None
    record(db, 'analysis_cost', row['user_id'], row['review_id'], attempt_id, basis=basis, usd=usd)
