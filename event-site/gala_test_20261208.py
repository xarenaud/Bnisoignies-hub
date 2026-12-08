"""One expressly authorized test: fixed sender, two fixed recipients and exact MIME content."""
import hashlib
import hmac
import json
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import formatdate

KEY_HASH = '0067fa4bcec300cfb5760086c8feb1300d04e33a1df65445844e4bc3ef0a4ed4'
PAYLOAD_HASH = 'ff7c00ee101b6e34e8ad36b7b093b6136b577bdd529c422360b55e4cc2644dc7'
RECIPIENTS = ('xavier@cx-com.be', 'amelie@century21masure.be')
TEST_ID = 'gala-20261208-review-v1'
PATH = '/api/admin/gala-test-20261208'


def install(app, database, send):
    from flask import jsonify, request

    def receipt():
        with database() as db:
            return [dict(row) for row in db.execute(
                'SELECT recipient,status,message_id,error_kind FROM gala_test_deliveries WHERE test_id=? ORDER BY recipient', (TEST_ID,))]

    @app.route(PATH, methods=['GET', 'POST'])
    def gala_test():
        key = request.headers.get('X-Gala-Test-Key', '')
        if not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), KEY_HASH):
            return jsonify(error='Access denied'), 401
        if datetime.now(timezone.utc).isoformat()[:10] != '2026-12-08':
            return jsonify(error='Test expired'), 410
        with database() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS gala_test_deliveries (
                test_id TEXT NOT NULL,recipient TEXT NOT NULL,status TEXT NOT NULL,
                message_id TEXT NOT NULL,error_kind TEXT,created_at TEXT NOT NULL,
                PRIMARY KEY(test_id,recipient))''')
        if request.method == 'GET':
            return jsonify(testId=TEST_ID, sender='event@bim-soignies.be', deliveries=receipt())
        length = request.content_length
        if not isinstance(length, int) or not 1 <= length <= 6 * 1024 * 1024:
            return jsonify(error='Invalid size'), 413
        # This specific MIME upload is independently bounded; ordinary forms retain their 64 KiB limit.
        body = request.environ['wsgi.input'].read(length)
        if len(body) != length or not hmac.compare_digest(hashlib.sha256(body).hexdigest(), PAYLOAD_HASH):
            return jsonify(error='Unapproved MIME content'), 422
        for index, recipient in enumerate(RECIPIENTS):
            message_id = '<' + TEST_ID + '-' + str(index + 1) + '@bim-soignies.be>'
            with database() as db:
                db.execute('BEGIN IMMEDIATE')
                prior = db.execute('SELECT status FROM gala_test_deliveries WHERE test_id=? AND recipient=?', (TEST_ID, recipient)).fetchone()
                if prior:
                    continue
                db.execute('INSERT INTO gala_test_deliveries VALUES(?,?,?,?,?,?)',
                           (TEST_ID, recipient, 'sending', message_id, None, datetime.now(timezone.utc).isoformat()))
            status, error_kind = 'unknown', None
            try:
                message = BytesParser(policy=policy.SMTP).parsebytes(body)
                original_subject = str(message['Subject'])
                for name in ('To','Cc','Bcc','From','Sender','Reply-To','Subject','Date','Message-ID','X-Unsent'):
                    if name in message:
                        del message[name]
                message['From'] = 'BNI Soignies BIM <event@bim-soignies.be>'
                message['To'] = recipient
                message['Reply-To'] = 'event@bim-soignies.be'
                message['Subject'] = '[TEST] ' + original_subject
                message['Date'] = formatdate(localtime=False)
                message['Message-ID'] = message_id
                if not message.get_body(preferencelist=('html',)) or len(list(message.iter_attachments())) != 2:
                    raise ValueError('Missing approved body or attachments')
                send(message)
                status = 'accepted_by_smtp'
            except Exception as error:
                error_kind = type(error).__name__
            with database() as db:
                db.execute('UPDATE gala_test_deliveries SET status=?,error_kind=? WHERE test_id=? AND recipient=?',
                           (status, error_kind, TEST_ID, recipient))
            app.logger.warning('GALA_REVIEW_TEST_RESULT %s', json.dumps(dict(recipient=recipient, status=status, messageId=message_id, error=error_kind)))
        return jsonify(testId=TEST_ID, sender='event@bim-soignies.be', deliveries=receipt())
