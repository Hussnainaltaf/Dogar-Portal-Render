"""Per-tenant TTL cache for CompanySettings singleton (SCAN avoidance).

Key = tenant DB bind URL (each tenant has isolated DB, so key isolation is
structural; no cross-tenant sharing). Invalidated on settings update.
Stores plain dict snapshot, never ORM object/session.
"""
import hashlib, threading, time
_TTL = 60.0
_cache = {}
_lock = threading.Lock()

def _key(db):
    try:
        url = str(db.get_bind().url)
    except Exception:
        url = "default"
    return hashlib.sha256(url.encode()).hexdigest()

def get_company_settings_dict(db, model):
    k = _key(db); now = time.monotonic()
    with _lock:
        hit = _cache.get(k)
        if hit and hit[0] > now:
            return dict(hit[1]) if hit[1] else None
    row = db.query(model).first()
    snap = {c.name: getattr(row, c.name) for c in model.__table__.columns} if row else None
    with _lock:
        _cache[k] = (now + _TTL, snap)
    return dict(snap) if snap else None

def invalidate_company_settings(db):
    with _lock:
        _cache.pop(_key(db), None)
