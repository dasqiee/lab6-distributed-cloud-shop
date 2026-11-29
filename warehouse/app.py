import os
from pathlib import Path

import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify, request

load_dotenv(Path(__file__).resolve().parent / ".env")

app = Flask(__name__)

DB_HOST = os.getenv("DB_HOST")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_NAME = os.getenv("DB_NAME", "warehouse")
DB_USER = os.getenv("DB_USER", "warehouse_user")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_SSL_CA = os.getenv("DB_SSL_CA")

WAREHOUSE_PORT = int(os.getenv("WAREHOUSE_PORT", "8081"))
INITIAL_STOCK = int(os.getenv("INITIAL_STOCK", "100"))


# Database connection
def get_db_connection():
    config = {
        "host": DB_HOST,
        "port": DB_PORT,
        "user": DB_USER,
        "password": DB_PASSWORD,
        "database": DB_NAME,
        "charset": "utf8mb4",
        "cursorclass": pymysql.cursors.DictCursor,
        "autocommit": False,
        "connect_timeout": 10
    }

    if DB_SSL_CA:
        config.update({
            "ssl_ca": os.path.expanduser(DB_SSL_CA),
            "ssl_verify_cert": True,
            "ssl_verify_identity": True
        })

    return pymysql.connect(**config)


# Database initialization
def init_db():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    product_id VARCHAR(50) PRIMARY KEY,
                    stock INT NOT NULL,
                    CHECK (stock >= 0)
                ) ENGINE=InnoDB
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reservations (
                    order_id VARCHAR(36) PRIMARY KEY,
                    product_id VARCHAR(50) NOT NULL,
                    qty INT NOT NULL,
                    status ENUM(
                        'RESERVED',
                        'RELEASED'
                    ) NOT NULL,
                    created_at TIMESTAMP
                        DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (product_id)
                        REFERENCES products(product_id),
                    CHECK (qty > 0)
                ) ENGINE=InnoDB
            """)

            cursor.execute("""
                INSERT IGNORE INTO products (
                    product_id, stock
                )
                VALUES ('p1', %s)
            """, (INITIAL_STOCK,))

        connection.commit()
        print("Warehouse database initialized successfully")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


# Request validation
def validate_request(data):
    if not isinstance(data, dict):
        return False

    order_id = data.get("order_id")
    product = data.get("product")
    qty = data.get("qty")

    return (
        isinstance(order_id, str)
        and 0 < len(order_id) <= 36
        and product == "p1"
        and type(qty) is int
        and 0 < qty <= 1000000
    )


# Health check
@app.get("/health")
def health():
    return jsonify({
        "service": "warehouse",
        "status": "ok"
    })


# Database health check
@app.get("/health/db")
def database_health():
    try:
        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        finally:
            connection.close()

        return jsonify({
            "service": "warehouse",
            "database": DB_NAME,
            "status": "ok"
        })

    except pymysql.MySQLError:
        app.logger.exception("Database connection failed")

        return jsonify({
            "service": "warehouse",
            "status": "error"
        }), 503


# Reserve stock
@app.post("/reserve")
def reserve_stock():
    data = request.get_json(silent=True)

    if not validate_request(data):
        return jsonify({
            "error": "invalid_request"
        }), 400

    order_id = data["order_id"]
    product = data["product"]
    qty = data["qty"]

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT stock
                FROM products
                WHERE product_id = %s
                FOR UPDATE
            """, (product,))

            product_row = cursor.fetchone()

            if product_row is None:
                connection.rollback()
                return jsonify({
                    "error": "product_not_found"
                }), 404

            cursor.execute("""
                SELECT product_id, qty, status
                FROM reservations
                WHERE order_id = %s
                FOR UPDATE
            """, (order_id,))

            existing = cursor.fetchone()

            if existing:
                connection.rollback()

                if (
                    existing["product_id"] == product
                    and existing["qty"] == qty
                    and existing["status"] == "RESERVED"
                ):
                    return jsonify({
                        "order_id": order_id,
                        "status": "RESERVED"
                    }), 200

                return jsonify({
                    "error": "reservation_conflict"
                }), 409

            if product_row["stock"] < qty:
                connection.rollback()

                return jsonify({
                    "error": "out_of_stock"
                }), 409

            cursor.execute("""
                UPDATE products
                SET stock = stock - %s
                WHERE product_id = %s
            """, (qty, product))

            cursor.execute("""
                INSERT INTO reservations (
                    order_id,
                    product_id,
                    qty,
                    status
                )
                VALUES (%s, %s, %s, 'RESERVED')
            """, (order_id, product, qty))

        connection.commit()

        return jsonify({
            "order_id": order_id,
            "status": "RESERVED"
        }), 200

    except pymysql.MySQLError:
        connection.rollback()
        app.logger.exception("Stock reservation failed")

        return jsonify({
            "error": "database_error"
        }), 503

    finally:
        connection.close()


# Release stock
@app.post("/release")
def release_stock():
    data = request.get_json(silent=True)

    if not validate_request(data):
        return jsonify({
            "error": "invalid_request"
        }), 400

    order_id = data["order_id"]
    product = data["product"]
    qty = data["qty"]

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT stock
                FROM products
                WHERE product_id = %s
                FOR UPDATE
            """, (product,))

            if cursor.fetchone() is None:
                connection.rollback()
                return jsonify({
                    "error": "product_not_found"
                }), 404

            cursor.execute("""
                SELECT product_id, qty, status
                FROM reservations
                WHERE order_id = %s
                FOR UPDATE
            """, (order_id,))

            reservation = cursor.fetchone()

            if reservation is None:
                connection.rollback()

                return jsonify({
                    "error": "reservation_not_found"
                }), 404

            if (
                reservation["product_id"] != product
                or reservation["qty"] != qty
            ):
                connection.rollback()

                return jsonify({
                    "error": "reservation_conflict"
                }), 409

            if reservation["status"] == "RELEASED":
                connection.rollback()

                return jsonify({
                    "order_id": order_id,
                    "status": "RELEASED"
                }), 200

            cursor.execute("""
                UPDATE products
                SET stock = stock + %s
                WHERE product_id = %s
            """, (qty, product))

            cursor.execute("""
                UPDATE reservations
                SET status = 'RELEASED'
                WHERE order_id = %s
            """, (order_id,))

        connection.commit()

        return jsonify({
            "order_id": order_id,
            "status": "RELEASED"
        }), 200

    except pymysql.MySQLError:
        connection.rollback()
        app.logger.exception("Stock release failed")

        return jsonify({
            "error": "database_error"
        }), 503

    finally:
        connection.close()


# Get warehouse state
@app.get("/state")
def get_state():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT product_id, stock
                FROM products
                ORDER BY product_id
            """)

            stock = {
                row["product_id"]: row["stock"]
                for row in cursor.fetchall()
            }

        return jsonify({
            "stock": stock
        })

    finally:
        connection.close()


# Reset warehouse
@app.post("/admin/reset")
def reset_warehouse():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT stock
                FROM products
                WHERE product_id = 'p1'
                FOR UPDATE
            """)

            cursor.fetchone()

            cursor.execute("DELETE FROM reservations")

            cursor.execute("""
                UPDATE products
                SET stock = %s
                WHERE product_id = 'p1'
            """, (INITIAL_STOCK,))

        connection.commit()

        return jsonify({
            "status": "ok"
        })

    except pymysql.MySQLError:
        connection.rollback()
        app.logger.exception("Warehouse reset failed")

        return jsonify({
            "error": "database_error"
        }), 503

    finally:
        connection.close()


# Application startup
if __name__ == "__main__":
    init_db()

    app.run(
        host="0.0.0.0",
        port=WAREHOUSE_PORT,
        debug=False
    )
