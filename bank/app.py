import os
from pathlib import Path
import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify, request

load_dotenv(Path(__file__).resolve().parent / '.env')
app = Flask(__name__)
INITIAL_BALANCE = int(os.getenv('INITIAL_BALANCE', '10000'))
USERS = tuple(dict.fromkeys(os.getenv('BANK_USERS', 'u1,u2').split(',')))

def get_db_connection():
    config = dict(host=os.getenv('DB_HOST'), port=int(os.getenv('DB_PORT', '3306')),
                  user=os.getenv('DB_USER', 'bank_user'), password=os.getenv('DB_PASSWORD'),
                  database=os.getenv('DB_NAME', 'bank'), charset='utf8mb4',
                  cursorclass=pymysql.cursors.DictCursor, autocommit=False, connect_timeout=10)
    if os.getenv('DB_SSL_CA'):
        config.update(ssl_ca=os.path.expanduser(os.environ['DB_SSL_CA']), ssl_verify_cert=True, ssl_verify_identity=True)
    return pymysql.connect(**config)

def init_db():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('''CREATE TABLE IF NOT EXISTS accounts (user_id VARCHAR(50) PRIMARY KEY, balance BIGINT NOT NULL, CHECK(balance >= 0)) ENGINE=InnoDB''')
            cur.execute('''CREATE TABLE IF NOT EXISTS payments (order_id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(50) NOT NULL, amount BIGINT NOT NULL, FOREIGN KEY(user_id) REFERENCES accounts(user_id), CHECK(amount > 0)) ENGINE=InnoDB''')
            for user in sorted(USERS):
                cur.execute('INSERT IGNORE INTO accounts VALUES (%s,%s)', (user, INITIAL_BALANCE))
        conn.commit()
    print('Bank database initialized successfully')

@app.get('/health')
def health():
    return jsonify(service='bank', status='ok')

@app.get('/health/db')
def database_health():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT 1')
        return jsonify(service='bank', database=os.getenv('DB_NAME', 'bank'), status='ok')
    except pymysql.MySQLError:
        app.logger.exception('Database health failed')
        return jsonify(service='bank', status='error'), 503

@app.post('/charge')
def charge():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error='invalid_request'), 400
    order_id, user, amount = (data.get(k) for k in ('order_id','user','amount'))
    if not (isinstance(order_id, str) and 0 < len(order_id) <= 36 and isinstance(user, str) and 0 < len(user) <= 50 and type(amount) is int and 0 < amount <= 1000000000):
        return jsonify(error='invalid_request'), 400
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT balance FROM accounts WHERE user_id=%s FOR UPDATE', (user,))
                account = cur.fetchone()
                cur.execute('SELECT user_id, amount FROM payments WHERE order_id=%s FOR UPDATE', (order_id,))
                existing = cur.fetchone()
                if existing:
                    conn.rollback()
                    if existing['user_id'] == user and existing['amount'] == amount:
                        return jsonify(order_id=order_id, status='CHARGED')
                    return jsonify(error='payment_conflict'), 409
                if account is None or account['balance'] < amount:
                    conn.rollback()
                    return jsonify(error='insufficient_funds'), 402
                cur.execute('UPDATE accounts SET balance=balance-%s WHERE user_id=%s', (amount,user))
                cur.execute('INSERT INTO payments VALUES (%s,%s,%s)', (order_id,user,amount))
            conn.commit()
        return jsonify(order_id=order_id, status='CHARGED')
    except pymysql.MySQLError:
        app.logger.exception('Payment failed')
        return jsonify(error='database_error'), 503

@app.get('/state')
def get_state():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT user_id,balance FROM accounts ORDER BY user_id')
                balances = {row['user_id']: row['balance'] for row in cur.fetchall()}
        return jsonify(balances=balances)
    except pymysql.MySQLError:
        app.logger.exception('State failed')
        return jsonify(error='database_error'), 503

@app.post('/admin/reset')
def reset_bank():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT user_id FROM accounts ORDER BY user_id FOR UPDATE')
                cur.fetchall()
                cur.execute('DELETE FROM payments')
                cur.execute('UPDATE accounts SET balance=%s', (INITIAL_BALANCE,))
            conn.commit()
        return jsonify(status='ok')
    except pymysql.MySQLError:
        app.logger.exception('Reset failed')
        return jsonify(error='database_error'), 503

if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=int(os.getenv('BANK_PORT','8082')), debug=False)
