import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import smtplib
import ssl
import threading
from email.message import EmailMessage
import time
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse, urlencode
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session

app = Flask(__name__, static_folder='static', static_url_path='/static')
app.config['MAX_CONTENT_LENGTH'] = 65536
DATA = Path(os.environ.get('BNI_EVENT_DATA_DIR', '/data'))
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / 'registrations.sqlite3'
ADMIN_PASSWORD = os.environ.get('BNI_EVENT_ADMIN_PASSWORD', '')
RATE_SECRET = os.environ.get('BNI_EVENT_RATE_SECRET', ADMIN_PASSWORD)
app.config.update(
    SECRET_KEY=hashlib.sha256(('organizer-session:' + RATE_SECRET).encode()).hexdigest(),
    SESSION_COOKIE_NAME='bim_event_organizer',
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
)

NOTIFICATIONS_ENABLED = os.environ.get('BNI_EVENT_NOTIFICATIONS_ENABLED', 'false').lower() == 'true'
NOTIFY_TO = os.environ.get('BNI_EVENT_NOTIFY_TO', 'event@bim-soignies.be')
mail_wake = threading.Event()
UNIT_PRICE = 10


def database():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    return db


with database() as db:
    db.executescript('''
    CREATE TABLE IF NOT EXISTS registrations (
      id INTEGER PRIMARY KEY, reference TEXT NOT NULL UNIQUE,
      fingerprint TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
      count INTEGER NOT NULL, total INTEGER NOT NULL,
      created_at TEXT NOT NULL, is_test INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS email_outbox (
      reference TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
      attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
      claimed_at REAL, sent_at TEXT, last_error TEXT
    );
    CREATE TABLE IF NOT EXISTS email_deliveries (
      reference TEXT NOT NULL, kind TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
      next_attempt REAL NOT NULL DEFAULT 0, claimed_at REAL, sent_at TEXT, last_error TEXT,
      PRIMARY KEY(reference,kind)
    );
    INSERT OR IGNORE INTO email_deliveries(reference,kind,status,attempts,next_attempt,claimed_at,sent_at,last_error)
      SELECT reference,'organizer',status,attempts,next_attempt,claimed_at,sent_at,last_error FROM email_outbox;
    INSERT OR IGNORE INTO email_deliveries(reference,kind)
      SELECT reference,'organizer' FROM registrations WHERE is_test=0;
    CREATE TABLE IF NOT EXISTS organizer_resends (
      request_id TEXT PRIMARY KEY, result TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS rate_limits (
      address_hash TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL,
      PRIMARY KEY(address_hash, window)
    );
    ''')


def notification_message(row):
    payload = json.loads(row['payload'])
    participant = row['kind'] == 'participant'
    message = EmailMessage()
    marker = '[TEST] ' if row['is_test'] else ''
    title = 'Confirmation de votre inscription' if participant else f"Nouvelle inscription — {payload['firstName']} {payload['lastName']}"
    message['Subject'] = f"{marker}Inter BNI — {title} — {row['count']} place(s) — {row['reference']}"
    message['From'] = os.environ.get('SMTP_FROM', '').strip()
    message['To'] = payload['email'] if participant else NOTIFY_TO
    message['Reply-To'] = NOTIFY_TO
    attempt = row['attempts'] if 'attempts' in row.keys() else 0
    message['Message-ID'] = f"<{row['reference']}.{row['kind']}.{attempt}@event.bim-soignies.be>"
    guests = '\n'.join(f"  {i}. {g['firstName']} {g['lastName']}" for i, g in enumerate(payload['guests'], 1)) or '  Aucun'
    greeting = f"Bonjour {payload['firstName']},\nVotre inscription est enregistrée.\n" if participant else 'NOUVELLE INSCRIPTION\n'
    invoice = ('Facture / note de frais demandée — TVA : ' + payload.get('vatNumber', '')) if payload.get('invoiceRequested') else 'Facture / note de frais : non demandée'
    body = (
        ('ESSAI TECHNIQUE — NE PAS COMPTER\n\n' if row['is_test'] else '') + greeting + '\n'
        f"Inter BNI Soignies — jeudi 26 novembre 2026, de 7 h à 10 h 30\n"
        f"Garage Ford Steveny Soignies, chaussée de Mons 71, 7060 Soignies\n\n"
        f"Référence : {row['reference']}\nDate : {row['created_at']}\n"
        f"Personne qui paie : {payload['firstName']} {payload['lastName']}\n"
        f"Groupe : {payload['group']}\nEmail : {payload.get('email', 'Non renseigné')}\n"
        f"Téléphone : {payload.get('phone', 'Non renseigné')}\n{invoice}\n"
        f"Nombre total de places : {row['count']}\nMontant à payer : {row['total']} EUR\n\n"
        f"Accompagnants :\n{guests}\n\n"
        f"Paiement obligatoire par virement. Le montant reste dû même en cas d’absence.\n"
        f"Bénéficiaire : BNI SOIGNIES\nCompte : BE16 1431 1380 7474\n"
        f"Communication : {payload['lastName']} {payload['firstName']} {payload['group']}\n\n"
        f"Cette confirmation d’inscription ne confirme pas la réception du paiement.\n"
    )
    if payload.get('paymentAcceptedAt'):
        body += f"Engagement de paiement accepté le {payload['paymentAcceptedAt']} — {payload.get('paymentTerms', '')}\n"
    body += '\nSite : https://event.bim-soignies.be/\nContact : ' + NOTIFY_TO + '\n'
    message.set_content(body)
    return message


def send_notification(row):
    host = os.environ.get('SMTP_HOST', '').strip()
    sender = os.environ.get('SMTP_FROM', '').strip()
    if not host or not sender:
        raise RuntimeError('SMTP configuration missing')
    use_ssl = os.environ.get('SMTP_SSL', 'false').lower() in {'true', '1', 'yes'}
    use_tls = os.environ.get('SMTP_STARTTLS', 'true').lower() in {'true', '1', 'yes'}
    port = int(os.environ.get('SMTP_PORT', '465' if use_ssl else '587'))
    context = ssl.create_default_context()
    client = smtplib.SMTP_SSL(host, port, timeout=20, context=context) if use_ssl else smtplib.SMTP(host, port, timeout=20)
    with client:
        if not use_ssl and use_tls:
            client.starttls(context=context)
        username = os.environ.get('SMTP_USER', '').strip()
        if username:
            client.login(username, os.environ.get('SMTP_PASSWORD', ''))
        refused = client.send_message(row if isinstance(row, EmailMessage) else notification_message(row))
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)


def deliver_pending():
    now = time.time()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE email_deliveries SET status='pending' WHERE status='sending' AND claimed_at < ?", (now - 300,))
        row = db.execute("SELECT r.*, o.attempts, o.kind FROM email_deliveries o JOIN registrations r USING(reference) WHERE o.status='pending' AND o.next_attempt <= ? ORDER BY r.id LIMIT 1", (now,)).fetchone()
        if not row:
            return False
        db.execute("UPDATE email_deliveries SET status='sending', claimed_at=?, attempts=attempts+1 WHERE reference=? AND kind=?", (now, row['reference'], row['kind']))
    try:
        send_notification(row)
    except Exception as error:
        # Keep private SMTP replies and addresses out of logs and status responses.
        error_kind = type(error).__name__
        with database() as db:
            db.execute("UPDATE email_deliveries SET status='pending', next_attempt=?, last_error=? WHERE reference=? AND kind=?", (time.time() + min(3600, 30 * 2 ** min(row['attempts'], 7)), error_kind, row['reference'], row['kind']))
        app.logger.warning('Event notification pending %s (%s)', row['reference'], error_kind)
    else:
        with database() as db:
            db.execute("UPDATE email_deliveries SET status='sent', sent_at=?, last_error=NULL WHERE reference=? AND kind=?", (datetime.now(ZoneInfo('Europe/Brussels')).isoformat(), row['reference'], row['kind']))
        app.logger.info('Event notification accepted by SMTP: %s', row['reference'])
    return True


def notification_worker():
    while True:
        try:
            if deliver_pending():
                continue
            if globals().get("deliver_campaign") and deliver_campaign():
                mail_wake.wait(2)
                mail_wake.clear()
                continue
        except Exception:
            app.logger.error('Event notification worker temporarily unavailable')
        mail_wake.wait(15)
        mail_wake.clear()


if NOTIFICATIONS_ENABLED:
    threading.Thread(target=notification_worker, daemon=True, name='event-mail').start()


@app.after_request
def security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    if request.path in {'/static/mailing-inter-bni.html', '/static/mailing-inter-bni-rappel-20261112.html'}:
        # Presentation-only email preview: inline styles, no scripts or forms.
        response.headers['Content-Security-Policy'] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    if request.path.startswith(('/api', '/admin', '/register.php', '/event/register.php')):
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.errorhandler(413)
def too_large(error):
    return jsonify(error='Requête trop volumineuse.'), 413



REGISTRATION_CLOSE_AT = datetime(2026,11,24,12,0,tzinfo=ZoneInfo('Europe/Brussels')).timestamp()
REGISTRATION_CLOSED_MESSAGE = 'Les inscriptions en ligne sont clôturées. Pour toute demande, merci d’écrire à event@bim-soignies.be.'
REGISTRATION_CLOSED_HTML = '<div><div class="eyebrow">INSCRIPTIONS CLÔTURÉES</div><h2>Les inscriptions en ligne sont clôturées.</h2><p>Pour toute demande concernant votre participation à la rencontre Inter-BNI du 26 novembre, merci d’écrire à <a href="mailto:event@bim-soignies.be">event@bim-soignies.be</a>.</p><a class="button" href="mailto:event@bim-soignies.be?subject=Inter-BNI%2026%20novembre%20-%20Demande">Envoyer une demande par email</a></div>'

def registration_closed():
    return time.time() >= REGISTRATION_CLOSE_AT

@app.get('/api/registration-status')
def registration_status():
    response=jsonify(closed=registration_closed(),closesAt='2026-11-24T12:00:00+01:00',
        remainingMs=max(0,int((REGISTRATION_CLOSE_AT-time.time())*1000)),
        contact='event@bim-soignies.be',message=REGISTRATION_CLOSED_MESSAGE)
    response.headers['Cache-Control']='no-store'
    return response

@app.get('/')
@app.get('/event/')
def index():
    html=(Path(app.static_folder)/'index.html').read_text()
    if registration_closed():
        html=re.sub(r'(<section class="registration" id="inscription">).*?(</section>)',
                    lambda m:m.group(1)+REGISTRATION_CLOSED_HTML+m.group(2),html,flags=re.S)
        html=re.sub(r'<a class="button" href="#inscription">.*?</a>',
                    '<a class="button" href="mailto:event@bim-soignies.be">Contacter l’organisation</a>',html)
    else:
        html=html.replace('<h2>Prenez place.</h2>','<h2>Prenez place.</h2><p><strong>Les inscriptions en ligne clôturent le mardi 24 novembre à 12h00.</strong></p>')
    return Response(html,mimetype='text/html',headers={'Cache-Control':'no-store'})


@app.get('/event')
def event_redirect():
    return redirect('/event/', code=308)


@app.get('/style.css')
@app.get('/event/style.css')
def stylesheet():
    return send_from_directory(app.static_folder, 'style.css')


@app.get('/app.js')
@app.get('/event/app.js')
def javascript():
    return send_from_directory(app.static_folder, 'app.js')


@app.get('/images/<path:filename>')
@app.get('/event/images/<path:filename>')
def images(filename):
    return send_from_directory(Path(app.static_folder) / 'images', filename, max_age=3600)


@app.get('/health')
def health():
    with database() as db:
        db.execute('SELECT 1 FROM registrations LIMIT 1').fetchone()
    return jsonify(status='ok', storage='persistent')


def valid_name(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 100 and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def organizer_session_version():
    return hmac.new(RATE_SECRET.encode(), ('organizer:' + ADMIN_PASSWORD).encode(), hashlib.sha256).hexdigest()


def is_admin():
    auth = request.authorization
    basic = bool(ADMIN_PASSWORD and auth and auth.username == 'bni' and hmac.compare_digest(auth.password or '', ADMIN_PASSWORD))
    saved = session.get('organizer_version', '')
    cookie = bool(ADMIN_PASSWORD and isinstance(saved, str) and saved and hmac.compare_digest(saved, organizer_session_version()))
    return basic or cookie


def admin_required(fn):
    @wraps(fn)
    def decorated(*args, **kwargs):
        if not is_admin():
            if request.method == 'GET' and request.accept_mimetypes.best == 'text/html':
                return redirect('/admin/connexion', code=303)
            # Retain authenticated API access without triggering the browser's cached Basic dialog.
            return Response('Connectez-vous sur /admin/connexion.', 401)
        return fn(*args, **kwargs)
    return decorated


@app.route('/admin/connexion', methods=['GET', 'POST'])
def organizer_login():
    from html import escape
    error = ''
    status = 200
    if request.method == 'GET' and session.get('organizer_version') == organizer_session_version() and ADMIN_PASSWORD:
        return redirect('/admin/inscriptions', code=303)
    if not session.get('login_csrf'):
        session['login_csrf'] = secrets.token_urlsafe(32)
    if request.method == 'POST':
        supplied = request.form.get('csrf', '')
        expected = session.get('login_csrf', '')
        if not same_origin() or not supplied or not hmac.compare_digest(supplied, expected):
            error = 'La page de connexion a expiré. Réessayez avec ce formulaire.'
            status = 403
        else:
            address = request.headers.get('X-Real-IP', request.remote_addr or '')
            address_hash = hmac.new(RATE_SECRET.encode(), ('login:' + address).encode(), hashlib.sha256).hexdigest()
            window = int(time.time()) // 900
            with database() as db:
                db.execute('CREATE TABLE IF NOT EXISTS organizer_login_attempts (address_hash TEXT, window INTEGER, attempts INTEGER NOT NULL, PRIMARY KEY(address_hash,window))')
                db.execute('BEGIN IMMEDIATE') if not db.in_transaction else None
                db.execute('DELETE FROM organizer_login_attempts WHERE window < ?', (window,))
                previous = db.execute('SELECT attempts FROM organizer_login_attempts WHERE address_hash=? AND window=?', (address_hash,window)).fetchone()
                limited = bool(previous and previous['attempts'] >= 15)
                if not limited:
                    db.execute('INSERT INTO organizer_login_attempts VALUES(?,?,1) ON CONFLICT(address_hash,window) DO UPDATE SET attempts=attempts+1', (address_hash,window))
            if limited:
                error = 'Trop de tentatives. Réessayez dans 15 minutes.'
                status = 429
            elif (ADMIN_PASSWORD and request.form.get('username','').strip().lower() == 'bni' and
                  hmac.compare_digest(request.form.get('password','').strip(), ADMIN_PASSWORD)):
                with database() as db:
                    db.execute('DELETE FROM organizer_login_attempts WHERE address_hash=?', (address_hash,))
                session.clear()
                session['organizer_version'] = organizer_session_version()
                session.permanent = request.form.get('remember') == 'yes'
                return redirect('/admin/inscriptions', code=303)
            else:
                error = 'Identifiant ou mot de passe incorrect. Vérifiez la majuscule et le point d’interrogation final.'
                status = 401
    csrf = escape(session['login_csrf'], quote=True)
    body = '<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>Connexion organisateur · BNI Soignies</title><link rel="stylesheet" href="/admin/connexion.css"></head><body><main><p class="brand">BNI SOIGNIES · INTER BNI</p><h1>Espace organisateur</h1><p>Connectez-vous pour consulter les inscrits et gérer les paiements et les notes de frais.</p>'
    if error:
        body += '<p class="error" role="alert">' + escape(error) + '</p>'
    body += '<form method="post" action="/admin/connexion"><input type="hidden" name="csrf" value="' + csrf + '"><label>Identifiant<input name="username" value="bni" autocomplete="username" autocapitalize="none" spellcheck="false" required></label><label>Mot de passe<input name="password" type="password" autocomplete="current-password" required></label><label class="remember"><input type="checkbox" name="remember" value="yes" checked> Rester connecté sur cet appareil pendant 90 jours</label><button type="submit">Se connecter</button></form></main></body></html>'
    return Response(body, status=status, mimetype='text/html')


@app.get('/admin/connexion.css')
def organizer_login_css():
    return Response('''*{box-sizing:border-box}body{margin:0;background:#101722;color:#eef1f6;font:16px/1.6 Arial,sans-serif;min-height:100vh;padding:40px 18px}main{max-width:480px;margin:30px auto;background:#1b2738;padding:34px;border-top:4px solid #cf2030}.brand{font-size:12px;letter-spacing:2px;font-weight:bold;color:#ffa4b3}h1{font-size:30px;line-height:1.25}label{display:block;margin-top:24px}input{display:block;width:100%;padding:14px;margin-top:7px;font:inherit;border:1px solid #8390a2;border-radius:4px;background:white;color:#142033}input:focus{outline:3px solid #ff9fb2}.remember{display:flex;align-items:flex-start;gap:10px;font-size:14px}.remember input{width:20px;height:20px;flex-shrink:0;margin:3px 0 0}button{width:100%;margin-top:26px;padding:15px;border:0;border-radius:4px;background:#cf2030;color:white;font:inherit;font-weight:bold;cursor:pointer}.error{padding:12px;background:#5b1528;color:white;border-left:3px solid #ff9fb2}@media(max-width:500px){body{padding:18px 12px}main{padding:24px 20px;margin:12px auto}}''', mimetype='text/css')


def same_origin():
    if request.headers.get('Sec-Fetch-Site') == 'cross-site':
        return False
    origin = request.headers.get('Origin')
    return not origin or urlparse(origin).netloc.lower() == request.host.lower()


@app.post('/register.php')
@app.post('/event/register.php')
def register():
    if registration_closed():
        return jsonify(error=REGISTRATION_CLOSED_MESSAGE,closed=True,contact='event@bim-soignies.be'),410
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('website'):
        return jsonify(error='Données invalides.'), 400
    count, guests = data.get('count'), data.get('guests')
    if (type(count) is not int or not 1 <= count <= 100 or
        not all(valid_name(data.get(k)) for k in ('firstName', 'lastName', 'group')) or
        not isinstance(guests, list) or len(guests) != count - 1 or
        not all(isinstance(g, dict) and valid_name(g.get('firstName')) and valid_name(g.get('lastName')) for g in guests)):
        return jsonify(error='Vérifiez le groupe et les noms de tous les participants.'), 422
    email = data.get('email')
    phone = data.get('phone')
    invoice = data.get('invoiceRequested', False)
    vat = data.get('vatNumber', '')
    if (not isinstance(email, str) or len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email.strip()) or
        not isinstance(phone, str) or not re.fullmatch(r'[+0-9() .-]{6,35}', phone.strip()) or
        sum(c.isdigit() for c in phone) < 6 or type(invoice) is not bool or data.get('paymentAccepted') is not True):
        return jsonify(error='Renseignez un email, un téléphone valides et acceptez l’obligation de paiement.'), 422
    if invoice and (not isinstance(vat, str) or not re.fullmatch(r'[A-Za-z0-9 .-]{4,32}', vat.strip())):
        return jsonify(error='Renseignez le numéro de TVA pour la facture / note de frais.'), 422
    payload = {k: data[k].strip() for k in ('firstName', 'lastName', 'group')}
    payload.update(count=count, guests=[{k: g[k].strip() for k in ('firstName', 'lastName')} for g in guests])
    payload.update(email=email.strip().lower(), phone=phone.strip(), invoiceRequested=invoice, vatNumber=vat.strip().upper() if invoice else '', paymentAccepted=True, unitPrice=UNIT_PRICE, paymentTermsVersion='2026-11-06-v2', paymentTerms='Inscription avec obligation de paiement. Le montant total reste dû même en cas d’absence.')
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    is_test = bool(data.get('isTest') is True and is_admin())
    if is_test:
        fingerprint = 'test:' + fingerprint
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        # Idempotent retries return the same booking.
        existing = db.execute('SELECT reference,count,total FROM registrations WHERE fingerprint=?', (fingerprint,)).fetchone()
        if existing:
            return jsonify(dict(existing)), 200
        # Railway supplies X-Real-IP. No raw IP addresses are retained.
        address = request.headers.get('X-Real-IP', request.remote_addr or '')
        address_hash = hmac.new(RATE_SECRET.encode(), address.encode(), hashlib.sha256).hexdigest()
        window = int(time.time()) // 3600
        db.execute('DELETE FROM rate_limits WHERE window < ?', (window - 1,))
        previous = db.execute('SELECT count FROM rate_limits WHERE address_hash=? AND window=?', (address_hash, window)).fetchone()
        if previous and previous['count'] >= 30:
            return jsonify(error='Trop de tentatives. Veuillez réessayer plus tard.'), 429
        db.execute('INSERT INTO rate_limits VALUES (?,?,1) ON CONFLICT(address_hash,window) DO UPDATE SET count=count+1', (address_hash, window))
        reference = 'BNI-' + secrets.token_hex(5).upper()
        created_at = datetime.now(ZoneInfo('Europe/Brussels')).isoformat()
        payload['paymentAcceptedAt'] = created_at
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if registration_closed():
            db.rollback()
            return jsonify(error=REGISTRATION_CLOSED_MESSAGE,closed=True,contact='event@bim-soignies.be'),410
        db.execute('INSERT INTO registrations(reference,fingerprint,payload,count,total,created_at,is_test) VALUES(?,?,?,?,?,?,?)',
                   (reference, fingerprint, encoded, count, count * UNIT_PRICE, created_at, int(is_test)))
        if not is_test or (data.get('notifyTest') is True and is_admin()):
            db.executemany('INSERT INTO email_deliveries(reference,kind) VALUES(?,?)', [(reference, 'organizer'), (reference, 'participant')])
    mail_wake.set()
    return jsonify(reference=reference, count=count, total=count * UNIT_PRICE), 201


@app.get('/admin/inscriptions.csv')
@admin_required
def export():
    output = io.StringIO()
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['Référence', 'Date', 'Prénom payeur', 'Nom payeur', 'Groupe', 'Email', 'Téléphone', 'Facture / note de frais', 'TVA', 'Places', 'Total EUR', 'Accompagnants', 'Engagement accepté le', 'Conditions acceptées', 'Paiement'])
    # Avoid spreadsheet formula execution from user-controlled CSV fields.
    def cell(value):
        text = str(value)
        return "'" + text if text.startswith(('=', '+', '-', '@', '\t', '\r', '\n')) else text
    rows = organizer_view_rows(organizer_rows())
    for row in rows:
        p = json.loads(row['payload'])
        writer.writerow([cell(x) for x in [row['reference'], row['created_at'], p['firstName'], p['lastName'], p['group'], p.get('email', ''), p.get('phone', ''), 'Oui' if p.get('invoiceRequested') else 'Non', p.get('vatNumber', ''), row['count'], row['total'], ', '.join(g['firstName']+' '+g['lastName'] for g in p['guests']), p.get('paymentAcceptedAt', ''), p.get('paymentTerms', ''), expense_payment_label(row['reference'])]])
    return Response('\ufeff' + output.getvalue(), mimetype='text/csv; charset=utf-8', headers={'Content-Disposition': 'attachment; filename=BNI_Soignies_inscriptions.csv'})


@app.post('/api/admin/test-registrations/cleanup')
@admin_required
def clean_tests():
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    with database() as db:
        db.execute('DELETE FROM email_outbox WHERE reference IN (SELECT reference FROM registrations WHERE is_test=1)')
        db.execute('DELETE FROM email_deliveries WHERE reference IN (SELECT reference FROM registrations WHERE is_test=1)')
        result = db.execute('DELETE FROM registrations WHERE is_test=1')
    return jsonify(removed=result.rowcount)


@app.get('/api/admin/notifications/status')
@admin_required
def notification_status():
    with database() as db:
        counts = {r['status']: r['n'] for r in db.execute('SELECT status, COUNT(*) n FROM email_deliveries GROUP BY status')}
        latest = [dict(r) for r in db.execute('SELECT reference,kind,status,attempts,sent_at,last_error FROM email_deliveries ORDER BY rowid DESC LIMIT 10')]
    return jsonify(enabled=NOTIFICATIONS_ENABLED, recipient=NOTIFY_TO, counts=counts, latest=latest)


@app.post('/api/admin/notifications/resend-organizer')
@admin_required
def resend_organizer():
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error='Données invalides.'), 422
    refs = data.get('references')
    request_id = data.get('requestId')
    if (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{12,80}', request_id) or
        not isinstance(refs, list) or not 1 <= len(refs) <= 50 or
        not all(isinstance(ref, str) and re.fullmatch(r'BNI-[A-F0-9]{10}', ref) for ref in refs)):
        return jsonify(error='Références ou identifiant de demande invalides.'), 422
    refs = list(dict.fromkeys(refs))
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT result FROM organizer_resends WHERE request_id=?', (request_id,)).fetchone()
        if existing:
            return jsonify(json.loads(existing['result']))
        eligible = []
        for ref in refs:
            row = db.execute("SELECT o.status FROM email_deliveries o JOIN registrations r USING(reference) WHERE o.reference=? AND o.kind='organizer' AND r.is_test=0", (ref,)).fetchone()
            if row and row['status'] == 'sent':
                db.execute("UPDATE email_deliveries SET status='pending',next_attempt=0,sent_at=NULL,last_error=NULL WHERE reference=? AND kind='organizer'", (ref,))
                eligible.append(ref)
        result = dict(queued=eligible, recipient=NOTIFY_TO)
        db.execute('INSERT INTO organizer_resends VALUES(?,?)', (request_id, json.dumps(result)))
    mail_wake.set()
    return jsonify(result)

# Organizer dashboard: live database on every request, refresh every 15 minutes.
def organizer_rows():
    with database() as db:
        return db.execute('SELECT r.*,n.paid_at AS payment_received_at,n.mail_status AS expense_mail_status FROM registrations r LEFT JOIN expense_notes n USING(reference) WHERE r.is_test=0 ORDER BY r.id DESC').fetchall()


def organizer_table_state():
    columns = {'reference', 'date', 'payer', 'group', 'email', 'phone', 'places', 'amount', 'guests', 'invoice', 'payment'}
    column = request.args.get('sort', 'payment')
    direction = request.args.get('direction', 'asc')
    payment = request.args.get('payment', 'all')
    return (column if column in columns else 'payment',
            direction if direction in {'asc', 'desc'} else 'asc',
            payment if payment in {'all', 'paid', 'unpaid'} else 'all')


def organizer_view_rows(rows):
    import unicodedata
    column, direction, payment = organizer_table_state()
    def text_key(value):
        value = ''.join(c for c in unicodedata.normalize('NFKD', str(value or '').casefold()) if not unicodedata.combining(c))
        return tuple((1, int(part)) if part.isdigit() else (0, part) for part in re.split(r'(\d+)', value))
    def date_key(value):
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=ZoneInfo('Europe/Brussels'))
            return date.timestamp()
        except (TypeError, ValueError):
            return float('-inf')
    def sort_key(row):
        p = json.loads(row['payload'])
        keys = {
            'reference': lambda: text_key(row['reference']),
            'date': lambda: date_key(row['created_at']),
            'payer': lambda: (text_key(p.get('lastName')), text_key(p.get('firstName'))),
            'group': lambda: text_key(p.get('group')),
            'email': lambda: text_key(p.get('email')),
            'phone': lambda: re.sub(r'\D', '', p.get('phone', '')),
            'places': lambda: int(row['count']),
            'amount': lambda: float(row['total']),
            'guests': lambda: text_key(', '.join(g['lastName'] + ' ' + g['firstName'] for g in p.get('guests', []))),
            'invoice': lambda: (bool(p.get('invoiceRequested')), text_key(p.get('vatNumber'))),
            'payment': lambda: (bool(row['payment_received_at']), date_key(row['payment_received_at'])),
        }
        return (keys[column](), text_key(p.get('lastName')), text_key(p.get('firstName')), text_key(row['reference']))
    selected = [r for r in rows if payment == 'all' or bool(r['payment_received_at']) == (payment == 'paid')]
    return sorted(selected, key=sort_key, reverse=direction == 'desc')


def organizer_table_url(path='/admin/inscriptions', **overrides):
    column, direction, payment = organizer_table_state()
    values = dict(sort=column, direction=direction, payment=payment)
    values.update(overrides)
    return path + '?' + urlencode(values)


@app.get('/admin/inscriptions')
@admin_required
def organizer_dashboard():
    from html import escape
    all_rows = organizer_rows()
    rows = organizer_view_rows(all_rows)
    column, direction, payment = organizer_table_state()
    paid_count = sum(bool(r['payment_received_at']) for r in all_rows)
    entries = []
    for row in rows:
        p = json.loads(row['payload'])
        guests = ', '.join(g['firstName'] + ' ' + g['lastName'] for g in p['guests']) or '—'
        values = [row['reference'], datetime.fromisoformat(row['created_at']).strftime('%d/%m/%Y %H:%M'), p['firstName'] + ' ' + p['lastName'], p['group'], p.get('email', ''), p.get('phone', ''), row['count'], str(row['total']) + ' €', guests, ('Oui — ' + p.get('vatNumber', '')) if p.get('invoiceRequested') else 'Non']
        if row['payment_received_at']:
            paid_date = datetime.fromisoformat(row['payment_received_at']).strftime('%d/%m/%Y')
            status = '<span class="payment paid">Payé</span><small>Le ' + escape(paid_date) + '</small>'
        else:
            status = '<span class="payment unpaid">À payer</span><small>Paiement non validé</small>'
        action_link = '<td><a href="/admin/inscriptions/' + escape(row['reference'], quote=True) + '/note">Paiement / note de frais</a></td>'
        entries.append('<tr>' + ''.join('<td>' + escape(str(v)) + '</td>' for v in values) + '<td>' + status + '</td>' + action_link + '</tr>')
    updated = datetime.now(ZoneInfo('Europe/Brussels')).strftime('%d/%m/%Y à %H:%M:%S')
    headers = [('reference', 'Référence'), ('date', 'Inscription'), ('payer', 'Personne qui paie'), ('group', 'Groupe'), ('email', 'Email'), ('phone', 'Téléphone'), ('places', 'Places'), ('amount', 'Montant dû'), ('guests', 'Accompagnants'), ('invoice', 'Facture / TVA'), ('payment', 'Paiement')]
    html = """<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><meta http-equiv="refresh" content="900"><title>Inter BNI — Liste des inscrits</title><link rel="stylesheet" href="/admin/inscriptions.css"></head><body><main><p class="brand">BNI SOIGNIES · ESPACE ORGANISATEUR</p><h1>Liste des inscrits</h1><p>Inter BNI · 26 novembre 2026 · Ford Steveny Soignies</p>"""
    if re.fullmatch(r'BNI-[A-F0-9]{10}',request.args.get('added','')):
        html += '<p role="status">Inscription '+escape(request.args['added'])+' ajoutée.</p>'
    html += '<section class="stats"><div><strong>' + str(len(all_rows)) + '</strong> inscriptions</div><div><strong>' + str(sum(r['count'] for r in all_rows)) + '</strong> places</div><div><strong>' + str(sum(r['total'] for r in all_rows if r['payment_received_at'])) + ' €</strong> paiements validés</div><div><strong>' + str(sum(r['total'] for r in all_rows if not r['payment_received_at'])) + ' €</strong> restant à percevoir</div></section>'
    html += '<p>Dernière actualisation : ' + updated + ' (heure belge). Actualisation automatique toutes les 15 minutes ; le tri et le filtre sont conservés.</p><nav><a class="button" href="/admin/inscriptions/nouvelle">Ajouter une inscription</a><a class="button" href="' + escape(organizer_table_url('/admin/inscriptions.xlsx'), quote=True) + '">Télécharger Excel (.xlsx)</a><a href="' + escape(organizer_table_url(), quote=True) + '">Actualiser maintenant</a><a href="' + escape(organizer_table_url('/admin/inscriptions.csv'), quote=True) + '">Télécharger CSV</a></nav>'
    html += '<nav class="payment-filters" aria-label="Filtrer les inscriptions par paiement">'
    for value, label, count in [('all', 'Tous', len(all_rows)), ('unpaid', 'À payer', len(all_rows) - paid_count), ('paid', 'Payés', paid_count)]:
        active = ' aria-current="page"' if payment == value else ''
        html += '<a' + active + ' href="' + escape(organizer_table_url(payment=value), quote=True) + '">' + label + ' (' + str(count) + ')</a>'
    html += '</nav><p>' + str(len(rows)) + ' inscription(s) affichée(s) · ' + str(sum(r['count'] for r in rows)) + ' place(s) · ' + str(sum(r['total'] for r in rows if not r['payment_received_at'])) + ' € à percevoir dans cette sélection.</p>'
    html += '<p class="note">Cliquez sur un titre de colonne pour trier, puis une seconde fois pour inverser le tri. Les noms sont triés par nom de famille, les dates chronologiquement et les places et montants par valeur. Par défaut, les paiements non validés apparaissent en premier. Les exports suivent le tri et le filtre sélectionnés.</p><p class="note">Le statut « À payer » signifie que le paiement n’a pas encore été validé dans cet outil. Vérifiez la réception du virement avant de valider le paiement via « Paiement / note de frais ».</p><div class="table"><table><thead><tr>'
    for key, label in headers:
        selected = key == column
        next_direction = 'desc' if selected and direction == 'asc' else 'asc'
        aria = (' aria-sort="' + ('ascending' if direction == 'asc' else 'descending') + '"') if selected else ''
        arrow = (' ↑' if direction == 'asc' else ' ↓') if selected else ' ↕'
        html += '<th scope="col"' + aria + '><a href="' + escape(organizer_table_url(sort=key, direction=next_direction), quote=True) + '">' + label + '<span aria-hidden="true">' + arrow + '</span></a></th>'
    html += '<th scope="col">Actions</th></tr></thead><tbody>' + (''.join(entries) or '<tr><td colspan="12">Aucune inscription ne correspond à ce filtre.</td></tr>') + '</tbody></table></div></main></body></html>'
    return Response(html, mimetype='text/html', headers={'X-Robots-Tag': 'noindex, nofollow'})


@app.get('/admin/inscriptions.css')
@admin_required
def organizer_css():
    return Response('''*{box-sizing:border-box}body{margin:0;background:#101722;color:#e9edf3;font:15px/1.6 Arial,sans-serif}main{max-width:1600px;margin:auto;padding:40px 24px}.brand{color:#ff879b;font-weight:bold;letter-spacing:2px}h1{font-size:38px;margin:16px 0 8px}.stats{display:flex;flex-wrap:wrap;gap:16px;margin:28px 0}.stats div{background:#202b3b;border-top:3px solid #cf2030;padding:18px 26px;min-width:180px}.stats strong{display:block;font-size:32px}nav{display:flex;align-items:center;gap:20px;flex-wrap:wrap;margin:24px 0}a{color:#ffadb9}.button{background:#cf2030;color:white;padding:12px 20px;text-decoration:none;font-weight:bold}.note{color:#bdc8d8;max-width:900px}.table{overflow-x:auto;background:#192332;border:1px solid #344154}table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:13px 16px;border-bottom:1px solid #344154;vertical-align:top}th{background:#263348;white-space:nowrap}td{overflow-wrap:anywhere;min-width:110px}tr:nth-child(even){background:#1e2b3e}th a{display:block;color:#fff;text-decoration:none;padding:4px 0}th a:hover,th a:focus-visible{text-decoration:underline;color:#ffadb9}th[aria-sort]{background:#3b354b}a:focus-visible{outline:3px solid #ffadb9;outline-offset:4px}.payment-filters{gap:10px}.payment-filters a{padding:9px 16px;border:1px solid #53647b;border-radius:6px;text-decoration:none}.payment-filters a[aria-current]{background:#cf2030;border-color:#cf2030;color:#fff;font-weight:bold}.payment{display:inline-block;padding:4px 10px;border-radius:20px;white-space:nowrap;font-weight:bold}.paid{background:#143f33;color:#a7f3ce}.unpaid{background:#5b2330;color:#ffd2d9}td small{display:block;margin-top:5px;color:#bdc8d8;white-space:nowrap}@media(max-width:600px){main{padding:24px 14px}h1{font-size:30px}.stats div{flex:1;min-width:140px}}''', mimetype='text/css')


@app.get('/admin/inscriptions.xlsx')
@admin_required
def organizer_excel():
    import zipfile
    from xml.sax.saxutils import escape
    rows = organizer_view_rows(organizer_rows())
    data = [['Référence', 'Date', 'Prénom payeur', 'Nom payeur', 'Groupe', 'Email', 'Téléphone', 'Places', 'Total EUR', 'Accompagnants', 'Facture / note de frais', 'TVA', 'Paiement', 'Engagement accepté le']]
    for row in rows:
        p = json.loads(row['payload'])
        data.append([row['reference'], row['created_at'], p['firstName'], p['lastName'], p['group'], p.get('email', ''), p.get('phone', ''), row['count'], row['total'], ', '.join(g['firstName'] + ' ' + g['lastName'] for g in p['guests']), 'Oui' if p.get('invoiceRequested') else 'Non', p.get('vatNumber', ''), expense_payment_label(row['reference']), p.get('paymentAcceptedAt', '')])
    def xml_text(value):
        # Excel inline strings prevent formulas from user-provided text.
        return escape(re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(value)))
    sheet_rows = []
    for n, values in enumerate(data, 1):
        cells = []
        for col, value in enumerate(values):
            ref = chr(65 + col) + str(n)
            cells.append(f'<c r="{ref}"><v>{value}</v></c>' if isinstance(value, int) else f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xml_text(value)}</t></is></c>')
        sheet_rows.append(f'<row r="{n}">' + ''.join(cells) + '</row>')
    sheet = '<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="14" width="24" customWidth="1"/></cols><sheetData>' + ''.join(sheet_rows) + f'</sheetData><autoFilter ref="A1:N{len(data)}"/></worksheet>'
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr('_rels/.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr('xl/workbook.xml', '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Inscriptions" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr('xl/worksheets/sheet1.xml', sheet)
    return Response(output.getvalue(), mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', headers={'Content-Disposition': 'attachment; filename=BNI_Soignies_inscriptions.xlsx'})


@app.post('/api/admin/invitation-test')
@admin_required
def invitation_test():
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    # Restricted to the organizer's explicitly requested test address.
    recipient = 'xavier@cx-com.be'
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS invitation_tests (request_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL)")
    data = request.get_json(silent=True) or {}
    request_id = data.get('requestId') if isinstance(data, dict) else None
    template = data.get('template', 'invitation') if isinstance(data, dict) else None
    if template not in {'invitation', 'rappel-20261112', 'arrivee-20261126'}:
        return jsonify(error='Modèle invalide.'), 422
    reminder = template == 'rappel-20261112'
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{12,80}', request_id):
        return jsonify(error='Identifiant de demande invalide.'), 422
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT status FROM invitation_tests WHERE request_id=?', (request_id,)).fetchone()
        if existing:
            return jsonify(status=existing['status'], recipient=recipient)
        db.execute('INSERT INTO invitation_tests VALUES(?,?,?)', (request_id, 'sending', datetime.now(ZoneInfo('Europe/Brussels')).isoformat()))
    message = EmailMessage()
    message['Subject'] = ('[VALIDATION] RAPPEL : INTER BNI 26/11/2026 - Ford Steveny Soignies' if reminder else 'INTER BNI 26/11/2026 - Ford Steveny Soignies')
    message['From'] = 'hub@bim-soignies.be'
    message['To'] = recipient
    message['Reply-To'] = 'event@bim-soignies.be'
    message['Message-ID'] = '<' + request_id + '@event.bim-soignies.be>'
    from email.utils import formatdate
    message['Date'] = formatdate(localtime=False)
    message.set_content("INVITATION TEST — Inter BNI Soignies\nJeudi 26 novembre 2026, de 7 h à 10 h 30\nGarage Ford Steveny Soignies, chaussée de Mons 71, 7060 Soignies\n16 groupes, une volonté d’avancer ensemble !\nParticipation : 10 EUR par personne.\nInscription avec obligation de paiement, y compris en cas d’absence.\nInformations et inscription : https://event.bim-soignies.be/#inscription\nContact : event@bim-soignies.be\n")
    if reminder:
        message.set_content((Path(app.static_folder) / 'mailing-inter-bni-rappel-20261112.txt').read_text())
    html_name = 'mailing-inter-bni-rappel-20261112.html' if reminder else 'mailing-inter-bni.html'
    message.add_alternative((Path(app.static_folder) / html_name).read_text(), subtype='html')
    if template == 'arrivee-20261126':
        from reminder17 import PlainMail
        html = (Path(app.static_folder) / 'mailing-inter-bni-arrivee.html').read_text()
        parser = PlainMail()
        parser.feed(html)
        message = EmailMessage()
        message['Subject'] = '[VÉRIFICATION] Inter-BNI du 26 novembre : parking, arrivée et programme'
        message['From'] = 'hub@bim-soignies.be'
        message['To'] = recipient
        message['Reply-To'] = 'event@bim-soignies.be'
        message['Message-ID'] = '<' + request_id + '@event.bim-soignies.be>'
        message['Date'] = formatdate(localtime=False)
        message.set_content(parser.text())
        message.add_alternative(html, subtype='html')
        message.get_payload()[-1].add_related(
            (Path(app.static_folder) / 'plan-acces-inter-bni.png').read_bytes(),
            maintype='image', subtype='png', cid='<plan-acces-inter-bni>',
            filename='Plan-acces-Inter-BNI-26-novembre.png', disposition='inline')
    try:
        send_notification(message)
    except Exception as error:
        with database() as db:
            db.execute("UPDATE invitation_tests SET status='failed' WHERE request_id=?", (request_id,))
        return jsonify(status='failed', error=type(error).__name__, smtpCode=getattr(error, 'smtp_code', None)), 502
    with database() as db:
        db.execute("UPDATE invitation_tests SET status='accepted_by_smtp' WHERE request_id=?", (request_id,))
    return jsonify(status='accepted_by_smtp', recipient=recipient, sender='hub@bim-soignies.be', messageId=str(message['Message-ID']))

# Durable scheduled invitations. Recipients and approved HTML remain private in SQLite.
def campaign_tables():
    with database() as db:
        db.executescript('''CREATE TABLE IF NOT EXISTS invitation_campaigns (
          id TEXT PRIMARY KEY, due REAL NOT NULL, subject TEXT NOT NULL, html TEXT NOT NULL,
          created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS invitation_campaign_recipients (
          campaign_id TEXT NOT NULL, email TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          claimed_at REAL, sent_at TEXT, error TEXT, PRIMARY KEY(campaign_id,email));''')


campaign_tables()


def exclude_registered_campaign_recipients(db, campaign_id=None, due_only=True):
    # Match the current registration list immediately before claiming each message.
    # The organizer explicitly requested their own copy, even if already registered.
    scope = "AND campaign_id=?" if campaign_id else ""
    due = "AND campaign_id IN (SELECT id FROM invitation_campaigns WHERE due<=?)" if due_only else ""
    args = ([campaign_id] if campaign_id else []) + ([time.time()] if due_only else [])
    return db.execute(
        """UPDATE invitation_campaign_recipients
           SET status='excluded_registered',error='AlreadyRegistered'
           WHERE status='pending' AND lower(trim(email))<>'xavier@cx-com.be'
           AND EXISTS (
             SELECT 1 FROM registrations r WHERE r.is_test=0
             AND lower(trim(COALESCE(json_extract(r.payload,'$.email'),'')))=lower(trim(invitation_campaign_recipients.email))
           ) """ + scope + " " + due, args).rowcount


def campaign_summary(campaign_id):
    with database() as db:
        row = db.execute('SELECT id,due,subject FROM invitation_campaigns WHERE id=?', (campaign_id,)).fetchone()
        if not row:
            return None
        counts = {r['status']: r['n'] for r in db.execute('SELECT status,COUNT(*) n FROM invitation_campaign_recipients WHERE campaign_id=? GROUP BY status', (campaign_id,))}
        registered_pending = db.execute("SELECT COUNT(*) FROM invitation_campaign_recipients c WHERE c.campaign_id=? AND c.status='pending' AND lower(trim(c.email))<>'xavier@cx-com.be' AND EXISTS (SELECT 1 FROM registrations r WHERE r.is_test=0 AND lower(trim(COALESCE(json_extract(r.payload,'$.email'),'')))=lower(trim(c.email)))", (campaign_id,)).fetchone()[0]
    return dict(id=row['id'], scheduledFor=datetime.fromtimestamp(row['due'], ZoneInfo('Europe/Brussels')).isoformat(), subject=row['subject'], counts=counts, total=sum(counts.values()), registeredPendingExclusion=registered_pending, organizerCopy='xavier@cx-com.be')


@app.route('/api/admin/invitation-campaigns/<campaign_id>', methods=['GET', 'POST'])
@admin_required
def invitation_campaign(campaign_id):
    if not re.fullmatch(r'[a-z0-9-]{12,80}', campaign_id):
        return jsonify(error='Identifiant invalide.'), 422
    if request.method == 'GET':
        result = campaign_summary(campaign_id)
        return (jsonify(result), 200) if result else (jsonify(error='Envoi introuvable.'), 404)
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    data = request.get_json(silent=True) or {}
    recipients = data.get('recipients') if isinstance(data, dict) else None
    if (not isinstance(recipients, list) or not 1 <= len(recipients) <= 1000 or
        not all(isinstance(e, str) and len(e) <= 254 and re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', e) for e in recipients)):
        return jsonify(error='Destinataires invalides.'), 422
    # One explicitly approved campaign, fixed date and subject, no immediate-send mode.
    if campaign_id != 'inter-bni-20261109-0750':
        return jsonify(error='Campagne non autorisée.'), 422
    due = datetime(2026, 11, 9, 7, 50, tzinfo=ZoneInfo('Europe/Brussels')).timestamp()
    recipients = list(dict.fromkeys(['xavier@cx-com.be'] + [e.lower() for e in recipients]))
    html = (Path(app.static_folder) / 'mailing-inter-bni.html').read_text()
    subject = 'INTER BNI 26/11/2026 - Ford Steveny Soignies'
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM invitation_campaigns WHERE id=?', (campaign_id,)).fetchone():
            if due <= time.time():
                return jsonify(error='La date programmée est passée.'), 422
            db.execute('INSERT INTO invitation_campaigns VALUES(?,?,?,?,?)', (campaign_id, due, subject, html, datetime.now(ZoneInfo('Europe/Brussels')).isoformat()))
            db.executemany('INSERT INTO invitation_campaign_recipients(campaign_id,email) VALUES(?,?)', [(campaign_id,e) for e in recipients])
    return jsonify(campaign_summary(campaign_id))



@app.post('/api/admin/invitation-reminder-20261112')
@admin_required
def schedule_invitation_reminder():
    if not same_origin():
        return jsonify(error='Origine non autorisée.'), 403
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error='Données invalides.'), 422
    campaign_id = 'inter-bni-20261112-0815'
    source_id = 'inter-bni-20261109-0750'
    due = datetime(2026, 11, 12, 8, 15, tzinfo=ZoneInfo('Europe/Brussels')).timestamp()
    html = (Path(app.static_folder) / 'mailing-inter-bni-rappel-20261112.html').read_text()
    html_hash = hashlib.sha256(html.encode()).hexdigest()
    if data.get('approvedHtmlSha256') != html_hash:
        return jsonify(error='Le contenu ne correspond pas au mailing validé.'), 409
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM invitation_campaigns WHERE id=?', (campaign_id,)).fetchone():
            if due <= time.time():
                return jsonify(error='La date programmée est passée.'), 422
            source_count = db.execute('SELECT COUNT(*) FROM invitation_campaign_recipients WHERE campaign_id=?', (source_id,)).fetchone()[0]
            if source_count != 315:
                return jsonify(error='La liste source ne comporte pas les 315 adresses attendues.'), 409
            db.execute('INSERT INTO invitation_campaigns VALUES(?,?,?,?,?)', (
                campaign_id, due, 'RAPPEL : INTER BNI 26/11/2026 - Ford Steveny Soignies',
                html, datetime.now(ZoneInfo('Europe/Brussels')).isoformat()))
            db.execute("INSERT INTO invitation_campaign_recipients(campaign_id,email) SELECT ?,email FROM invitation_campaign_recipients WHERE campaign_id=?", (campaign_id,source_id))
            exclude_registered_campaign_recipients(db,campaign_id,due_only=False)
    result = campaign_summary(campaign_id)
    result.update(sourceCampaign=source_id, sender='hub@bim-soignies.be', htmlSha256=html_hash)
    return jsonify(result)


def deliver_campaign():
    now = time.time()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if globals().get('reminder17_service'):
            reminder17_service['exclude'](db)
        exclude_registered_campaign_recipients(db)
        # Do not silently resend after ambiguous delivery or a process restart.
        db.execute("UPDATE invitation_campaign_recipients SET status='unknown',error='DeliveryInterrupted' WHERE status='sending' AND claimed_at < ?", (now-300,))
        row = db.execute("SELECT c.id,c.subject,c.html,r.email FROM invitation_campaigns c JOIN invitation_campaign_recipients r ON r.campaign_id=c.id WHERE c.due<=? AND r.status='pending' ORDER BY c.due,r.rowid LIMIT 1", (now,)).fetchone()
        if not row:
            return False
        db.execute("UPDATE invitation_campaign_recipients SET status='sending',claimed_at=? WHERE campaign_id=? AND email=?", (now,row['id'],row['email']))
    message = EmailMessage()
    message['Subject'] = row['subject']
    message['From'] = 'hub@bim-soignies.be'
    message['To'] = row['email']
    message['Reply-To'] = 'event@bim-soignies.be'
    from email.utils import formatdate
    message['Date'] = formatdate(localtime=False)
    message['Message-ID'] = '<' + row['id'] + '.' + hashlib.sha256(row['email'].encode()).hexdigest()[:20] + '@event.bim-soignies.be>'
    message.set_content('Inter BNI — jeudi 26 novembre 2026, de 7 h à 10 h 30. Garage Ford Steveny Soignies, chaussée de Mons 71, 7060 Soignies. Participation : 10 EUR par personne. Inscription avec obligation de paiement, y compris en cas d’absence. Informations et inscription : https://event.bim-soignies.be/#inscription\nContact et retrait des invitations : event@bim-soignies.be')
    if row['id'] == 'inter-bni-20261112-0815':
        message.set_content((Path(app.static_folder) / 'mailing-inter-bni-rappel-20261112.txt').read_text())
    message.add_alternative(row['html'], subtype='html')
    if row['id'] in {'inter-bni-20261117-0800','inter-bni-20261121-1700','inter-bni-20261123-1630'}:
        message = reminder17_service['message'](row)
    try:
        send_notification(message)
    except Exception as error:
        status = 'failed' if isinstance(error, (smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPAuthenticationError)) else 'unknown'
        with database() as db:
            db.execute('UPDATE invitation_campaign_recipients SET status=?,error=? WHERE campaign_id=? AND email=?', (status,type(error).__name__,row['id'],row['email']))
    else:
        with database() as db:
            db.execute("UPDATE invitation_campaign_recipients SET status='accepted_by_smtp',sent_at=? WHERE campaign_id=? AND email=?", (datetime.now(ZoneInfo('Europe/Brussels')).isoformat(),row['id'],row['email']))
    return True


def expense_payment_label(ref):
    with database() as db:
        n = db.execute('SELECT paid_at FROM expense_notes WHERE reference=?',(ref,)).fetchone()
    return 'Payé le ' + n['paid_at'] if n and n['paid_at'] else 'À vérifier par virement'

from expense_notes import install as install_expense_notes
expense_service = install_expense_notes(app, database, admin_required, same_origin, send_notification, ADMIN_PASSWORD, NOTIFICATIONS_ENABLED)




from reminder17 import install as install_reminder17
reminder17_service = install_reminder17(app, database, admin_required, same_origin, RATE_SECRET, exclude_registered_campaign_recipients)

from reminder21 import install as install_reminder21
install_reminder21(app, database, admin_required, same_origin, exclude_registered_campaign_recipients, reminder17_service, campaign_summary, send_notification)

from reminder23 import install as install_reminder23
install_reminder23(app, database, admin_required, same_origin, exclude_registered_campaign_recipients, reminder17_service, campaign_summary, send_notification)

@app.get('/api/admin/participants')
@admin_required
def organizer_participants():
    participants=[]
    with database() as db:
        registrations=db.execute('SELECT reference,created_at,count,payload FROM registrations WHERE is_test=0 ORDER BY id').fetchall()
    for row in registrations:
        p=json.loads(row['payload'])
        common=dict(reference=row['reference'],registrationDate=row['created_at'],registrationGroup=p.get('group',''),bookingFirstName=p.get('firstName',''),bookingLastName=p.get('lastName',''))
        participants.append(dict(common,firstName=p.get('firstName',''),lastName=p.get('lastName',''),email=p.get('email',''),phone=p.get('phone',''),group=p.get('group',''),kind='principal'))
        for guest in p.get('guests',[]):
            participants.append(dict(common,firstName=guest.get('firstName',''),lastName=guest.get('lastName',''),email=guest.get('email',''),phone=guest.get('phone',''),group=guest.get('group',''),kind='accompagnant'))
    return jsonify(extractedAt=datetime.now(ZoneInfo('Europe/Brussels')).isoformat(),registrations=len(registrations),reservedPlaces=sum(r['count'] for r in registrations),participants=participants)

from arrival_review_v2 import install as install_arrival_review_v2
install_arrival_review_v2(app, database, send_notification)

from attendee_information24 import install as install_attendee_information24
attendee_information24_service=install_attendee_information24(app,database,admin_required,send_notification)

from manual_registration import install as install_manual_registration
install_manual_registration(app,database,admin_required,same_origin,valid_name,UNIT_PRICE,mail_wake)

@app.get('/api/admin/delivery-diagnostics')
@admin_required
def delivery_diagnostics():
    ref=request.args.get('reference','')
    if not re.fullmatch(r'BNI-[A-F0-9]{10}',ref):
        return jsonify(error='Référence invalide.'),422
    with database() as db:
        row=db.execute('SELECT reference,payload,created_at FROM registrations WHERE reference=? AND is_test=0',(ref,)).fetchone()
        if not row:return jsonify(error='Inscription introuvable.'),404
        p=json.loads(row['payload']);email=p.get('email','').strip().lower()
        confirmations=[dict(r) for r in db.execute('SELECT reference,kind,status,attempts,sent_at,last_error FROM email_deliveries WHERE reference=?',(ref,))]
        information=[dict(r) for r in db.execute('SELECT mailing_id,status,claimed_at,sent_at,variant,error FROM attendee_information_recipients WHERE email=?',(email,))]
    return jsonify(reference=ref,firstName=p.get('firstName',''),lastName=p.get('lastName',''),email=email,
        registeredAt=row['created_at'],confirmations=confirmations,information=information)

attendee_information24_resend_service=install_attendee_information24(app,database,admin_required,send_notification,
    mailing_id='inter-bni-inscrits-20261124-renvoi-1946',due_at=datetime(2026,11,24,19,46,tzinfo=ZoneInfo('Europe/Brussels')).timestamp(),
    status_path='/api/admin/attendee-information-20261124-resend')

slide25_last_call_service=install_attendee_information24(app,database,admin_required,send_notification,
    mailing_id='inter-bni-slides-20261125-1330',due_at=datetime(2026,11,25,13,30,tzinfo=ZoneInfo('Europe/Brussels')).timestamp(),
    status_path='/api/admin/slide-reminder-20261125',subject='Inter-BNI : encore 30 minutes pour envoyer votre slide !',
    custom_html="<!doctype html><html lang=\"fr\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"></head><body style=\"margin:0;background:#eceef1;color:#303a46;font-family:Arial,Helvetica,sans-serif;\"><table role=\"presentation\" width=\"100%\" cellspacing=\"0\" cellpadding=\"0\"><tr><td align=\"center\" style=\"padding:24px 10px;\"><table role=\"presentation\" width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" style=\"max-width:600px;background:#fff;border-top:5px solid #cf2030;\"><tr><td style=\"padding:25px 32px;font-weight:bold;color:#cf2030;letter-spacing:2px;\">BNI SOIGNIES · INTER-BNI</td></tr><tr><td style=\"padding:28px 32px;background:#111923;color:#fff;\"><h1 style=\"margin:0;font-family:Georgia,serif;font-size:30px;line-height:38px;font-weight:normal;\">Votre slide : encore 30 minutes !</h1></td></tr><tr><td style=\"padding:26px 32px;font-size:16px;line-height:26px;\"><p>Bonjour à toutes et à tous,</p><p>Il vous reste <strong>30 minutes pour envoyer votre slide à Amélie, avant 14h00 aujourd’hui</strong>. Elle réunira vos présentations pour notre rencontre Inter-BNI de demain.</p><p>Prévoyez <strong>une seule slide par participant</strong>. Chacun disposera de <strong>30 secondes</strong> pour présenter son activité : votre slide sera là pour vous accompagner.</p><table role=\"presentation\" width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" style=\"margin:26px 0;\"><tr><td align=\"center\" bgcolor=\"#cf2030\" style=\"padding:23px 12px;background:#cf2030;\"><a href=\"mailto:amelie@century21masure.be?subject=Inter-BNI%2026%2F11%20-%20Ma%20slide%20-%20Nom%20Pr%C3%A9nom\" style=\"display:block;color:#fff;text-decoration:none;font-size:24px;line-height:32px;font-weight:bold;\">ENVOYER MA SLIDE À AMÉLIE</a></td></tr></table><p><strong>Vous avez déjà envoyé votre slide ? Tout est en ordre, vous pouvez ignorer ce rappel. Merci !</strong></p><p>Nous vous attendons demain dès <strong>7h00 chez Ford Steveny Soignies</strong>. La réunion commencera à <strong>7h30 précises</strong>.</p><p>À demain !<br><strong>L’équipe BNI Soignies</strong></p></td></tr><tr><td style=\"padding:20px 32px;background:#f3f4f6;font-size:13px;line-height:22px;\">Pour votre slide : <a href=\"mailto:amelie@century21masure.be\" style=\"color:#a71930;\">amelie@century21masure.be</a></td></tr></table></td></tr></table></body></html>",include_plan=False)

from post_event26 import install as install_post_event26
post_event26_service=install_post_event26(app,database,admin_required,same_origin,send_notification,RATE_SECRET)



# Public gala invitation media; delivery recovery endpoint removed after completion.
"""Bounded one-day follow-up. Approved destinations and hashes stay in private env."""
import hashlib, hmac, json, os, smtplib, zipfile, io
from pathlib import Path
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from urllib.request import Request, urlopen

def install_gala_assets(app):
    from flask import send_from_directory, abort
    assets = Path(os.environ.get('BNI_EVENT_DATA_DIR','/data')) / 'gala-public-assets'
    @app.get('/gala-invitation/<filename>')
    def gala_public_asset(filename):
        if filename not in {'invitation.mp4','invitation.pdf','logo.webp','poster.jpg'}: abort(404)
        response = send_from_directory(assets, filename, max_age=3600, mimetype={'invitation.mp4':'video/mp4','invitation.pdf':'application/pdf','logo.webp':'image/webp','poster.jpg':'image/jpeg'}[filename])
        response.headers['X-Robots-Tag'] = 'noindex'
        return response

install_gala_assets(app)

def install_gala_followup(app, database, send):
    from flask import request, jsonify
    config = json.loads(os.environ.get('GALA_FOLLOWUP_20261214','{}'))
    private = Path(os.environ.get('BNI_EVENT_DATA_DIR','/data')) / 'gala-followup-20261214'
    assets = private.parent / 'gala-public-assets'
    table = 'gala_followup_20261214'
    def init():
        with database() as db:
            db.execute(f'CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, recipient TEXT NOT NULL, token TEXT NOT NULL, status TEXT NOT NULL, sent_at TEXT, error TEXT)')
    def state():
        with database() as db:
            return [dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY id')]
    def withdrawn():
        req = Request('https://gala.bim-soignies.be/api/internal/gala-20261214-mailing', headers={'X-Gala-Sync-Key':os.environ.get('GALA_CAMPAIGN_SYNC_KEY','')})
        with urlopen(req, timeout=12) as res: return set(json.load(res)['withdrawn'])
    @app.route('/api/admin/gala-followup-20261214', methods=['GET','POST'])
    def gala_followup():
        supplied = hashlib.sha256(request.headers.get('X-Gala-Followup-Key','').encode()).hexdigest()
        if not config.get('keyHash') or not hmac.compare_digest(supplied, config['keyHash']):
            return jsonify(error='Access denied'), 401
        init()
        if request.method == 'GET': return jsonify(deliveries=state())
        if datetime.now(timezone.utc).date().isoformat() != '2026-12-14': return jsonify(error='Expired'),410
        if request.content_type == 'application/zip':
            size=request.content_length
            if not isinstance(size,int) or not 1<=size<=6*1024*1024: return jsonify(error='Invalid size'),413
            raw=request.environ['wsgi.input'].read(size)
            if len(raw)!=size or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(),config['packageHash']):
                return jsonify(error='Unapproved package'),422
            allowed={'invitation.mp4','invitation.pdf','logo.webp','poster.jpg'} | {e['id']+'.eml' for e in config['entries']}
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                if set(archive.namelist())!=allowed or sum(x.file_size for x in archive.infolist())>7*1024*1024:
                    return jsonify(error='Invalid archive'),422
                private.mkdir(parents=True,exist_ok=True); assets.mkdir(parents=True,exist_ok=True)
                for name in sorted(allowed):
                    dest=(private if name.endswith('.eml') else assets)/name
                    body=archive.read(name)
                    if name.endswith('.eml'):
                        entry=next(e for e in config['entries'] if e['id']+'.eml'==name)
                        if hashlib.sha256(body).hexdigest()!=entry['sha256']: return jsonify(error='Hash mismatch'),422
                    temp=dest.with_suffix(dest.suffix+'.tmp');temp.write_bytes(body);temp.replace(dest)
            with database() as db:
                for e in config['entries']:
                    db.execute(f'INSERT OR IGNORE INTO {table}(id,recipient,token,status) VALUES(?,?,?,?)',(e['id'],e['recipient'],e['token'],'pending'))
            return jsonify(ready=True,deliveries=state())
        data=request.get_json(silent=True) or {}
        entry=next((e for e in config.get('entries',[]) if e['id']==data.get('id')),None)
        if data.get('action')!='send' or not entry: return jsonify(error='Invalid action'),422
        try: suppressed=withdrawn()
        except Exception: return jsonify(error='Suppression check unavailable'),503
        if entry['token'] in suppressed:
            with database() as db: db.execute(f"UPDATE {table} SET status='withdrawn' WHERE id=? AND status='pending'",(entry['id'],))
            return jsonify(deliveries=state()),200
        raw=(private/(entry['id']+'.eml')).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=entry['sha256']: return jsonify(error='Hash mismatch'),422
        message=BytesParser(policy=policy.SMTP).parsebytes(raw)
        if str(message['To'])!=entry['recipient'] or message.get('Cc') or message.get('Bcc') or str(message['From'])!='BNI Soignies BIM <event@bim-soignies.be>':
            return jsonify(error='Envelope mismatch'),422
        if any(p.get_content_disposition()=='attachment' for p in message.walk()) or message.get_content_type()!='multipart/alternative':
            return jsonify(error='Attachments forbidden'),422
        with database() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute(f'SELECT status FROM {table} WHERE id=?',(entry['id'],)).fetchone()
            if not row: return jsonify(error='Upload first'),409
            if row['status']!='pending': return jsonify(deliveries=state(),alreadyProcessed=True),200
            db.execute(f"UPDATE {table} SET status='sending' WHERE id=?",(entry['id'],))
        status,error,sent_at='unknown',None,None
        try:
            send(message);status='accepted_by_smtp';sent_at=datetime.now(timezone.utc).isoformat()
        except smtplib.SMTPRecipientsRefused: status,error='rejected','SMTPRecipientsRefused'
        except Exception as ex: error=type(ex).__name__
        with database() as db:
            db.execute(f'UPDATE {table} SET status=?,sent_at=?,error=? WHERE id=?',(status,sent_at,error,entry['id']))
        return jsonify(deliveries=state())

install_gala_followup(app, database, send_notification)
