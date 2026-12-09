import os
import time
from pathlib import Path

import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify, request

load_dotenv(Path(__file__).resolve().parent / '.env')

app = Flask(__name__)

DB_HOST = os.getenv('DB_HOST')
DB_PORT = int(os.getenv('DB_PORT', '3306'))
DB_NAME = os.getenv('DB_NAME', 'warehouse')
DB_USER = os.getenv('DB_USER', 'warehouse_user')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_SSL_CA = os.getenv('DB_SSL_CA')

WAREHOUSE_PORT = int(os.getenv('WAREHOUSE_PORT', '8081'))
INITIAL_STOCK = int(os.getenv('INITIAL_STOCK', '10'))
RESERVATION_MODE = os.getenv('RESERVATION_MODE', 'atomic')

if RESERVATION_MODE not in ('naive', 'atomic'):
    raise ValueError('Invalid RESERVATION_MODE')


def get_db_connection():
    config = dict(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME,
        charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=10
    )

    if DB_SSL_CA:
        config.update(
            ssl_ca=os.path.expanduser(DB_SSL_CA),
            ssl_verify_cert=True,
            ssl_verify_identity=True
        )

    return pymysql.connect(**config)


def init_db():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS products (
                    product_id VARCHAR(50) PRIMARY KEY,
                    stock INT NOT NULL,
                    CHECK (stock >= 0)
                ) ENGINE=InnoDB
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS reservations (
                    order_id VARCHAR(36) PRIMARY KEY,
                    product_id VARCHAR(50) NOT NULL,
                    qty INT NOT NULL,
                    status ENUM('RESERVED','RELEASED') NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (product_id)
                        REFERENCES products(product_id),
                    CHECK (qty > 0)
                ) ENGINE=InnoDB
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS transactions_2pc (
                    order_id VARCHAR(36) PRIMARY KEY,
                    resource_id VARCHAR(50),
                    quantity BIGINT,
                    status ENUM(
                        'PREPARED',
                        'COMMITTED',
                        'ABORTED'
                    ) NOT NULL
                ) ENGINE=InnoDB
            ''')

            cursor.execute(
                "INSERT IGNORE INTO products "
                "(product_id, stock) VALUES ('p1', %s)",
                (INITIAL_STOCK,)
            )

        connection.commit()

        print('Warehouse database initialized successfully')
        print(f'Reservation mode: {RESERVATION_MODE}')

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


def validate_request(data):
    if not isinstance(data, dict):
        return False

    order_id = data.get('order_id')
    product = data.get('product')
    qty = data.get('qty')

    return (
        isinstance(order_id, str)
        and 0 < len(order_id) <= 36
        and product == 'p1'
        and type(qty) is int
        and 0 < qty <= 1000000
    )


@app.get('/health')
def health():
    return jsonify(
        service='warehouse',
        status='ok',
        reservation_mode=RESERVATION_MODE
    )


@app.get('/health/db')
def database_health():
    try:
        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
        finally:
            connection.close()

        return jsonify(
            service='warehouse',
            database=DB_NAME,
            status='ok'
        )

    except pymysql.MySQLError:
        app.logger.exception('Database connection failed')

        return jsonify(
            service='warehouse',
            status='error'
        ), 503


# LEVEL 1: STOCK RESERVATION AND COMPENSATION

def change_stock(release=False):
    data = request.get_json(silent=True)

    if not validate_request(data):
        return jsonify(error='invalid_request'), 400

    order_id = data['order_id']
    product = data['product']
    qty = data['qty']

    connection = None

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:

            naive = RESERVATION_MODE == 'naive' and not release

            if naive:
                cursor.execute(
                    'SELECT stock FROM products '
                    'WHERE product_id = %s',
                    (product,)
                )
            else:
                cursor.execute(
                    'SELECT stock FROM products '
                    'WHERE product_id = %s FOR UPDATE',
                    (product,)
                )

            product_row = cursor.fetchone()

            if product_row is None:
                return jsonify(error='product_not_found'), 404

            cursor.execute(
                'SELECT order_id FROM transactions_2pc '
                'WHERE order_id = %s',
                (order_id,)
            )

            if cursor.fetchone():
                return jsonify(error='transaction_conflict'), 409

            cursor.execute(
                'SELECT product_id, qty, status '
                'FROM reservations WHERE order_id = %s',
                (order_id,)
            )

            existing = cursor.fetchone()

            # Compensation: return previously reserved stock.
            if release:

                if existing is None:
                    return jsonify(
                        error='reservation_not_found'
                    ), 404

                if (
                    existing['product_id'] != product
                    or existing['qty'] != qty
                ):
                    return jsonify(
                        error='reservation_conflict'
                    ), 409

                if existing['status'] == 'RELEASED':
                    return jsonify(
                        order_id=order_id,
                        status='RELEASED'
                    ), 200

                cursor.execute(
                    'UPDATE products SET stock = stock + %s '
                    'WHERE product_id = %s',
                    (qty, product)
                )

                cursor.execute(
                    "UPDATE reservations SET status = 'RELEASED' "
                    "WHERE order_id = %s",
                    (order_id,)
                )

                status = 'RELEASED'

            else:

                # Repeated request for the same order.
                if existing:
                    if (
                        existing['product_id'] == product
                        and existing['qty'] == qty
                        and existing['status'] == 'RESERVED'
                    ):
                        return jsonify(
                            order_id=order_id,
                            status='RESERVED'
                        ), 200

                    return jsonify(
                        error='reservation_conflict'
                    ), 409

                # NAIVE MODE:
                # SELECT -> delay -> UPDATE.
                # Intentionally demonstrates lost updates.
                if naive:

                    if product_row['stock'] < qty:
                        return jsonify(
                            error='out_of_stock'
                        ), 409

                    time.sleep(0.2)

                    new_stock = product_row['stock'] - qty

                    cursor.execute(
                        'UPDATE products SET stock = %s '
                        'WHERE product_id = %s',
                        (new_stock, product)
                    )

                # ATOMIC MODE:
                # Conditional UPDATE prevents overselling.
                else:

                    cursor.execute(
                        'UPDATE products '
                        'SET stock = stock - %s '
                        'WHERE product_id = %s '
                        'AND stock >= %s',
                        (qty, product, qty)
                    )

                    if cursor.rowcount == 0:
                        return jsonify(
                            error='out_of_stock'
                        ), 409

                cursor.execute(
                    'INSERT INTO reservations '
                    '(order_id, product_id, qty, status) '
                    "VALUES (%s, %s, %s, 'RESERVED')",
                    (order_id, product, qty)
                )

                status = 'RESERVED'

        connection.commit()

        return jsonify(
            order_id=order_id,
            status=status
        ), 200

    except pymysql.MySQLError:

        if connection is not None:
            connection.rollback()

        app.logger.exception('Stock operation failed')

        return jsonify(error='database_error'), 503

    finally:
        if connection is not None:
            connection.close()


@app.post('/reserve')
def reserve_stock():
    return change_stock()


@app.post('/release')
def release_stock():
    return change_stock(release=True)


@app.get('/state')
def get_state():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            cursor.execute(
                'SELECT product_id, stock '
                'FROM products ORDER BY product_id'
            )

            stock = {
                row['product_id']: row['stock']
                for row in cursor.fetchall()
            }

        return jsonify(stock=stock)

    finally:
        connection.close()


@app.post('/admin/reset')
def reset_warehouse():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            cursor.execute(
                "SELECT stock FROM products "
                "WHERE product_id = 'p1' FOR UPDATE"
            )

            cursor.fetchone()

            cursor.execute(
                "SELECT order_id FROM transactions_2pc "
                "WHERE status = 'PREPARED' FOR UPDATE"
            )

            if cursor.fetchone():
                return jsonify(
                    error='prepared_transactions_exist'
                ), 409

            cursor.execute('DELETE FROM reservations')

            cursor.execute(
                "UPDATE products SET stock = %s "
                "WHERE product_id = 'p1'",
                (INITIAL_STOCK,)
            )

        connection.commit()

        return jsonify(status='ok')

    except pymysql.MySQLError:

        connection.rollback()
        app.logger.exception('Warehouse reset failed')

        return jsonify(error='database_error'), 503

    finally:
        connection.close()


# ==========================================================
# LEVEL 2: TWO-PHASE COMMIT PARTICIPANT
# Existing functionality is preserved.
# ==========================================================

@app.post('/prepare')
@app.post('/commit')
@app.post('/rollback')
def transaction_2pc():

    action = request.path[1:]
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify(error='invalid_request'), 400

    order_id = data.get('order_id')

    if (
        not isinstance(order_id, str)
        or not 0 < len(order_id) <= 36
    ):
        return jsonify(error='invalid_request'), 400

    resource = data.get('product')
    quantity = data.get('qty')

    if action == 'prepare' and not (
        resource == 'p1'
        and type(quantity) is int
        and 0 < quantity <= 1000000
    ):
        return jsonify(error='invalid_request'), 400

    try:
        with get_db_connection() as conn:

            with conn.cursor() as cur:

                cur.execute(
                    'SELECT product_id, stock '
                    'FROM products ORDER BY product_id FOR UPDATE'
                )

                resources = {
                    row['product_id']: row['stock']
                    for row in cur.fetchall()
                }

                cur.execute(
                    'SELECT * FROM transactions_2pc '
                    'WHERE order_id = %s FOR UPDATE',
                    (order_id,)
                )

                row = cur.fetchone()

                cur.execute(
                    'SELECT order_id FROM reservations '
                    'WHERE order_id = %s FOR UPDATE',
                    (order_id,)
                )

                if cur.fetchone():
                    return jsonify(
                        error='transaction_conflict'
                    ), 409

                if action == 'prepare':

                    if row:

                        if (
                            row['status'] in (
                                'PREPARED',
                                'COMMITTED'
                            )
                            and row['resource_id'] == resource
                            and row['quantity'] == quantity
                        ):
                            return jsonify(
                                order_id=order_id,
                                status=row['status']
                            ), 200

                        return jsonify(
                            error='transaction_conflict',
                            status=row['status']
                        ), 409

                    if resources.get(resource, -1) < quantity:

                        cur.execute(
                            'INSERT INTO transactions_2pc '
                            "VALUES (%s, %s, %s, 'ABORTED')",
                            (order_id, resource, quantity)
                        )

                        conn.commit()

                        return jsonify(
                            error='out_of_stock',
                            status='ABORTED'
                        ), 409

                    cur.execute(
                        'UPDATE products SET stock = stock - %s '
                        'WHERE product_id = %s',
                        (quantity, resource)
                    )

                    cur.execute(
                        'INSERT INTO transactions_2pc '
                        "VALUES (%s, %s, %s, 'PREPARED')",
                        (order_id, resource, quantity)
                    )

                    status = 'PREPARED'

                elif row is None:

                    if action == 'commit':
                        return jsonify(
                            error='transaction_not_found'
                        ), 404

                    cur.execute(
                        'INSERT INTO transactions_2pc '
                        "VALUES (%s, NULL, NULL, 'ABORTED')",
                        (order_id,)
                    )

                    status = 'ABORTED'

                else:

                    status = (
                        'COMMITTED'
                        if action == 'commit'
                        else 'ABORTED'
                    )

                    if row['status'] == status:
                        return jsonify(
                            order_id=order_id,
                            status=status
                        ), 200

                    if row['status'] != 'PREPARED':
                        return jsonify(
                            error='decision_conflict',
                            status=row['status']
                        ), 409

                    if action == 'rollback':

                        cur.execute(
                            'UPDATE products SET stock = stock + %s '
                            'WHERE product_id = %s',
                            (
                                row['quantity'],
                                row['resource_id']
                            )
                        )

                    cur.execute(
                        'UPDATE transactions_2pc SET status = %s '
                        'WHERE order_id = %s',
                        (status, order_id)
                    )

            conn.commit()

        return jsonify(
            order_id=order_id,
            status=status
        ), 200

    except pymysql.MySQLError:

        app.logger.exception('2PC operation failed')

        return jsonify(error='database_error'), 503


@app.get('/transactions/<order_id>')
def transaction_status(order_id):

    try:
        with get_db_connection() as conn:

            with conn.cursor() as cur:

                cur.execute(
                    'SELECT * FROM transactions_2pc '
                    'WHERE order_id = %s',
                    (order_id,)
                )

                row = cur.fetchone()

        if row is None:
            return jsonify(
                error='transaction_not_found'
            ), 404

        return jsonify(row)

    except pymysql.MySQLError:
        return jsonify(error='database_error'), 503


if __name__ == '__main__':

    init_db()

    app.run(
        host='0.0.0.0',
        port=WAREHOUSE_PORT,
        debug=False,
        threaded=True,
        use_reloader=False
    )
