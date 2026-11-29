import os
import json
import uuid
from pathlib import Path

import boto3
import requests
import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify, request

load_dotenv(Path(__file__).resolve().parent / ".env")

app = Flask(__name__)

DB_HOST = os.getenv("DB_HOST")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_NAME = os.getenv("DB_NAME", "shop")
DB_USER = os.getenv("DB_USER", "shop_user")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_SSL_CA = os.getenv("DB_SSL_CA")

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
S3_BUCKET = os.getenv("S3_BUCKET")

WAREHOUSE_URL = os.getenv(
    "WAREHOUSE_URL",
    "http://172.31.29.25:8081"
).rstrip("/")

BANK_URL = os.getenv(
    "BANK_URL",
    "http://172.31.25.192:8082"
).rstrip("/")

SHOP_PORT = int(os.getenv("SHOP_PORT", "8080"))

PRODUCT_PRICE = 1000
REQUEST_TIMEOUT = 5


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
        "autocommit": True,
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
                CREATE TABLE IF NOT EXISTS orders (
                    order_id VARCHAR(36) PRIMARY KEY,
                    user_id VARCHAR(50) NOT NULL,
                    product_id VARCHAR(50) NOT NULL,
                    qty INT NOT NULL,
                    amount DECIMAL(12, 2) NOT NULL,
                    status ENUM(
                        'PENDING',
                        'CONFIRMED',
                        'FAILED'
                    ) NOT NULL DEFAULT 'PENDING',
                    created_at TIMESTAMP
                        DEFAULT CURRENT_TIMESTAMP,
                    CHECK (qty > 0)
                ) ENGINE=InnoDB
            """)

        print("Shop database initialized successfully")

    finally:
        connection.close()


# Order creation

def save_order(order_id, user, product, qty, amount):
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO orders (
                    order_id,
                    user_id,
                    product_id,
                    qty,
                    amount,
                    status
                )
                VALUES (%s, %s, %s, %s, %s, 'PENDING')
            """, (order_id, user, product, qty, amount))

    finally:
        connection.close()


# Order status update

def update_order_status(order_id, status):
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                UPDATE orders
                SET status = %s
                WHERE order_id = %s
            """, (status, order_id))

    finally:
        connection.close()


# Save receipt to Amazon S3

def save_receipt(order_id, user, product, qty, amount):
    receipt = {
        "order_id": order_id,
        "user": user,
        "product": product,
        "qty": qty,
        "amount": amount,
        "currency": "UAH",
        "status": "CONFIRMED"
    }

    s3 = boto3.client(
        "s3",
        region_name=AWS_REGION
    )

    s3.put_object(
        Bucket=S3_BUCKET,
        Key=f"receipts/{order_id}.json",
        Body=json.dumps(
            receipt,
            ensure_ascii=False,
            indent=2
        ).encode("utf-8"),
        ContentType="application/json"
    )


# Warehouse compensation

def release_stock(order_id, product, qty):
    response = requests.post(
        f"{WAREHOUSE_URL}/release",
        json={
            "order_id": order_id,
            "product": product,
            "qty": qty
        },
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()


# Health check

@app.get("/health")
def health():
    return jsonify({
        "service": "shop",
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
            "service": "shop",
            "database": DB_NAME,
            "status": "ok"
        })

    except pymysql.MySQLError:
        app.logger.exception("Database connection failed")

        return jsonify({
            "service": "shop",
            "status": "error"
        }), 503


# POST /orders

@app.post("/orders")
def create_order():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "invalid_request"
        }), 400

    user = data.get("user")
    product = data.get("product")
    qty = data.get("qty")

    if (
        not isinstance(user, str)
        or not user
        or len(user) > 50
        or product != "p1"
        or type(qty) is not int
        or qty <= 0
        or qty > 1000000
    ):
        return jsonify({
            "error": "invalid_request"
        }), 400

    order_id = str(uuid.uuid4())
    amount = PRODUCT_PRICE * qty

    save_order(
        order_id,
        user,
        product,
        qty,
        amount
    )

    # Step 1: reserve product

    try:
        warehouse_response = requests.post(
            f"{WAREHOUSE_URL}/reserve",
            json={
                "order_id": order_id,
                "product": product,
                "qty": qty
            },
            timeout=REQUEST_TIMEOUT
        )

    except requests.RequestException:
        return jsonify({
            "error": "service_unavailable"
        }), 503

    if warehouse_response.status_code == 409:
        update_order_status(order_id, "FAILED")

        return jsonify({
            "error": "out_of_stock"
        }), 409

    if warehouse_response.status_code != 200:
        return jsonify({
            "error": "service_unavailable"
        }), 503

    # Step 2: charge customer

    try:
        bank_response = requests.post(
            f"{BANK_URL}/charge",
            json={
                "order_id": order_id,
                "user": user,
                "amount": amount
            },
            timeout=REQUEST_TIMEOUT
        )

    except requests.RequestException:
        # The payment outcome is unknown.
        # Keep the order PENDING for reconciliation.
        return jsonify({
            "error": "service_unavailable"
        }), 503

    if bank_response.status_code == 402:
        try:
            release_stock(order_id, product, qty)

        except requests.RequestException:
            app.logger.exception(
                "Warehouse compensation failed"
            )

            return jsonify({
                "error": "service_unavailable"
            }), 503

        update_order_status(order_id, "FAILED")

        return jsonify({
            "error": "insufficient_funds"
        }), 402

    if bank_response.status_code != 200:
        return jsonify({
            "error": "service_unavailable"
        }), 503

    # Step 3: confirm order

    update_order_status(order_id, "CONFIRMED")

    # Step 4: save receipt

    try:
        save_receipt(
            order_id,
            user,
            product,
            qty,
            amount
        )

    except Exception:
        app.logger.exception(
            "Failed to save receipt for %s",
            order_id
        )

        return jsonify({
            "error": "receipt_unavailable",
            "order_id": order_id,
            "status": "CONFIRMED"
        }), 503

    return jsonify({
        "order_id": order_id,
        "status": "CONFIRMED"
    }), 201


# GET /orders/{id}

@app.get("/orders/<order_id>")
def get_order(order_id):
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT
                    order_id,
                    user_id AS user,
                    product_id AS product,
                    qty,
                    status
                FROM orders
                WHERE order_id = %s
            """, (order_id,))

            order = cursor.fetchone()

        if order is None:
            return jsonify({
                "error": "order_not_found"
            }), 404

        return jsonify(order), 200

    finally:
        connection.close()


# GET /state

@app.get("/state")
def get_state():
    try:
        warehouse_response = requests.get(
            f"{WAREHOUSE_URL}/state",
            timeout=REQUEST_TIMEOUT
        )

        bank_response = requests.get(
            f"{BANK_URL}/state",
            timeout=REQUEST_TIMEOUT
        )

        warehouse_response.raise_for_status()
        bank_response.raise_for_status()

        stock = warehouse_response.json()["stock"]
        balances = bank_response.json()["balances"]

    except (requests.RequestException, ValueError, KeyError):
        return jsonify({
            "error": "service_unavailable"
        }), 503

    orders = {
        "CONFIRMED": 0,
        "FAILED": 0,
        "PENDING": 0
    }

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT status, COUNT(*) AS total
                FROM orders
                GROUP BY status
            """)

            for row in cursor.fetchall():
                orders[row["status"]] = row["total"]

    finally:
        connection.close()

    return jsonify({
        "stock": stock,
        "balances": balances,
        "orders": orders
    })


# POST /admin/reset

@app.post("/admin/reset")
def reset_system():
    try:
        warehouse_response = requests.post(
            f"{WAREHOUSE_URL}/admin/reset",
            timeout=REQUEST_TIMEOUT
        )

        warehouse_response.raise_for_status()

        bank_response = requests.post(
            f"{BANK_URL}/admin/reset",
            timeout=REQUEST_TIMEOUT
        )

        bank_response.raise_for_status()

    except requests.RequestException:
        return jsonify({
            "error": "service_unavailable"
        }), 503

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM orders")

    finally:
        connection.close()

    return jsonify({
        "status": "ok"
    })


# Application startup

if __name__ == "__main__":
    init_db()

    app.run(
        host="0.0.0.0",
        port=SHOP_PORT,
        debug=False
    )