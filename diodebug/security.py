"""Individual accounts, opaque sessions, and request forgery tokens."""
import hashlib
import hmac
import re
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError

from . import analytics
from .db import identifier, now

HASHER = PasswordHasher()
DUMMY_HASH = HASHER.hash(secrets.token_urlsafe(32))
COOKIE = "diodebug_session"
CSRF_COOKIE = "diodebug_csrf"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_token(secret, nonce):
    return nonce + "." + hmac.new(secret.encode(), nonce.encode(), hashlib.sha256).hexdigest()


def valid_csrf(secret, value):
    if not isinstance(value, str) or len(value) > 200 or "." not in value:
        return False
    return hmac.compare_digest(value, csrf_token(secret, value.split(".", 1)[0]))


def validate_password(password):
    if not 12 <= len(password) <= 256:
        raise ValueError("Passwords must contain 12–256 characters.")


def create_user(store, email, password, admin=False):
    email = email.strip().lower()
    if "@" not in email or len(email) > 254:
        raise ValueError("Supply a valid email address.")
    validate_password(password)
    user_id = identifier()
    store.execute("INSERT INTO users (id,email,password_hash,is_admin,enabled,created) VALUES (?,?,?,?,1,?)",
                  (user_id, email, HASHER.hash(password), int(admin), now()))
    return user_id


def reset_password(store, email, password):
    validate_password(password)
    with store.connect() as db:
        row = db.execute("SELECT id FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
        if not row:
            raise ValueError("Account not found.")
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (HASHER.hash(password), row['id']))
        db.execute('DELETE FROM password_links WHERE user_id=?', (row['id'],))
        db.execute("DELETE FROM sessions WHERE user_id=?", (row['id'],))


def revoke(store, email, disable=False):
    with store.connect() as db:
        row = db.execute("SELECT id FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
        if not row:
            raise ValueError("Account not found.")
        db.execute("DELETE FROM sessions WHERE user_id=?", (row['id'],))
        if disable:
            db.execute('DELETE FROM password_links WHERE user_id=?', (row['id'],))
            db.execute("UPDATE users SET enabled=0 WHERE id=?", (row['id'],))
            db.execute("UPDATE reviews SET stop_requested=1 WHERE user_id=? AND status IN ('queued','running')", (row['id'],))


def allow_attempt(store, keys, limit, current):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM login_attempts WHERE created<?", (current - 900,))
        for key in keys:
            count = db.execute("SELECT COUNT(*) FROM login_attempts WHERE key=?", (key,)).fetchone()[0]
            if count >= limit:
                return False
        db.executemany("INSERT INTO login_attempts VALUES (?,?)", [(key, current) for key in keys])
        return True


def issue_password_link(store, email, purpose, public_url, *, admin=False):
    email = email.strip().lower()
    if len(email) > 254 or not re.fullmatch(r'[^@\s]+@[^@\s]+', email):
        raise ValueError('Supply a valid email address.')
    lifetime = {'invite': 48 * 3600, 'reset': 3600, 'signup': 3600}[purpose]
    token = secrets.token_urlsafe(32)
    current = time.time()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        user = db.execute('SELECT id,enabled,password_hash,is_admin FROM users WHERE email=?', (email,)).fetchone()
        if purpose in ('invite', 'signup') and user is None:
            user_id = identifier()
            db.execute('INSERT INTO users (id,email,password_hash,is_admin,enabled,created) VALUES (?,?,?,?,1,?)',
                       (user_id, email, '!', int(admin), now()))
        else:
            if not user or not user['enabled']:
                raise ValueError('Enabled account not found.')
            if purpose == 'signup' and (user['password_hash'] != '!' or user['is_admin']):
                raise ValueError('Account already exists.')
            if purpose == 'invite' and (user['password_hash'] != '!' or (admin and not user['is_admin'])):
                raise ValueError('Account already exists. Use issue-reset-link for an existing account.')
            user_id = user['id']
        db.execute('DELETE FROM password_links WHERE expires<=? OR user_id=?', (current, user_id))
        db.execute('INSERT INTO password_links VALUES (?,?,?,?)',
                   (digest(token), user_id, purpose, current + lifetime))
    return public_url.rstrip('/') + '/password/setup#' + token


def redeem_password_link(store, token, password, peer):
    current = time.time()
    if not allow_attempt(store, [digest('password-setup:' + peer)], 20, current):
        return False
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return False
    validate_password(password)
    key = digest(token)
    if not store.rows('SELECT digest FROM password_links WHERE digest=? AND expires>?', (key, current)):
        return False
    password_hash = HASHER.hash(password)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        link = db.execute('''SELECT l.user_id,l.purpose FROM password_links l JOIN users u ON u.id=l.user_id
                             WHERE l.digest=? AND l.expires>? AND u.enabled=1''', (key, time.time())).fetchone()
        if not link:
            return False
        user_id = link['user_id']
        db.execute('UPDATE users SET password_hash=?,password_enrolled=1 WHERE id=?', (password_hash, user_id))
        db.execute('DELETE FROM password_links WHERE user_id=?', (user_id,))
        db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
        if link['purpose'] == 'signup':
            analytics.record(db, 'registration_verified', user_id)
        return True


def require_password_enrollment(store):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM users WHERE enabled=1 AND is_admin=1 AND password_enrolled=1').fetchone():
            raise ValueError('Complete password setup for an enabled administrator first.')
        db.execute('UPDATE access_policy SET require_enrollment=1 WHERE singleton=1')
        db.execute('DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE password_enrolled=0)')


def authenticate(store, email, password, peer, settings):
    email = email.strip().lower()[:254]
    keys = [digest('account:' + email), digest('peer:' + peer)]
    current = time.time()
    if not allow_attempt(store, keys, 10, current):
        return None
    rows = store.rows("SELECT * FROM users WHERE email=?", (email,))
    user = rows[0] if rows else None
    try:
        password_hash = user['password_hash'] if user and user['password_hash'] != '!' else DUMMY_HASH
        verified = HASHER.verify(password_hash, password[:257])
    except (VerificationError, InvalidHashError):
        verified = False
    if not user or not user['enabled'] or user['password_hash'] == '!' or not verified:
        return None
    token = secrets.token_urlsafe(32)
    with store.connect() as db:
        # Recheck enabled/password to avoid a concurrent reset reviving a session.
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT enabled,password_hash,password_enrolled FROM users WHERE id=?', (user['id'],)).fetchone()
        if not row or not row['enabled'] or row['password_hash'] != user['password_hash']:
            return None
        required = db.execute('SELECT require_enrollment FROM access_policy').fetchone()[0]
        if required and not row['password_enrolled']:
            return None
        db.execute("DELETE FROM sessions WHERE expires<?", (current,))
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), user['id'], current + settings.session_hours*3600))
        analytics.record(db, 'user_logged_in', user['id'])
    return token


def session_user(store, token):
    if not token or len(token) > 200:
        return None
    rows = store.rows("SELECT u.id,u.email,u.is_admin FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.id=? AND s.expires>? AND u.enabled=1",
                      (digest(token), time.time()))
    return rows[0] if rows else None
