import os
import json
import uuid
import threading
import hmac
import time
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
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

PRODUCT_PRICE = 1000
REQUEST_TIMEOUT = 5
RECOVERY_INTERVAL = 5

coordinator_lock = threading.RLock()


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


def sql(query, args=(), fetch=False):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, args)

            if fetch:
                return cur.fetchall()

            return cur.rowcount


# Database initialization

def init_db():
    with get_db_connection() as conn:
        with conn.cursor() as cur:

            cur.execute("""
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

            cur.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_2pc (
                    order_id VARCHAR(36) PRIMARY KEY,
                    decision ENUM(
                        'PREPARING',
                        'COMMIT',
                        'ABORT'
                    ) NOT NULL,
                    completed BOOLEAN NOT NULL DEFAULT FALSE,
                    receipt_saved BOOLEAN NOT NULL DEFAULT FALSE
                ) ENGINE=InnoDB
            """)

    print("Shop database initialized successfully")


# Request validation

def validate_request(data):
    if not isinstance(data, dict):
        return False

    user = data.get("user")
    product = data.get("product")
    qty = data.get("qty")

    return (
        isinstance(user, str)
        and 0 < len(user) <= 50
        and product == "p1"
        and type(qty) is int
        and 0 < qty <= 1000000
    )


# Administrative authorization

def admin_authorized():
    return bool(ADMIN_TOKEN) and hmac.compare_digest(
        ADMIN_TOKEN,
        request.headers.get("X-Admin-Token", "")
    )


# Order creation

def save_order(order_id, user, product, qty, amount):
    sql("""
        INSERT INTO orders (
            order_id,
            user_id,
            product_id,
            qty,
            amount,
            status
        )
        VALUES (%s,%s,%s,%s,%s,'PENDING')
    """, (order_id, user, product, qty, amount))


def update_order_status(order_id, status):
    sql("""
        UPDATE orders
        SET status=%s
        WHERE order_id=%s
    """, (status, order_id))


# Amazon S3 receipt storage

def save_receipt(order_id, user, product, qty, amount):
    receipt = {
        "order_id": order_id,
        "user": user,
        "product": product,
        "qty": qty,
        "amount": int(amount),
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


# Health checks

@app.get("/health")
def health():
    return jsonify(
        service="shop",
        status="ok"
    )


@app.get("/health/db")
def database_health():
    try:
        sql("SELECT 1", fetch=True)

        return jsonify(
            service="shop",
            database=DB_NAME,
            status="ok"
        )

    except pymysql.MySQLError:
        app.logger.exception("Database connection failed")

        return jsonify(
            service="shop",
            status="error"
        ), 503


# Participant communication

def call_participant(url, action, payload, expected):
    try:
        response = requests.post(
            f"{url}/{action}",
            json=payload,
            timeout=REQUEST_TIMEOUT
        )

        body = response.json()

        success = (
            response.status_code == 200
            and isinstance(body, dict)
            and body.get("status") == expected
            and body.get("order_id") == payload["order_id"]
        )

        return success, response.status_code

    except (requests.RequestException, ValueError):
        return False, 503


# Durable transaction registration

def register_transaction(order_id, user, product, qty, amount):
    with get_db_connection() as conn:
        conn.begin()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO orders (
                        order_id,
                        user_id,
                        product_id,
                        qty,
                        amount,
                        status
                    )
                    VALUES (%s,%s,%s,%s,%s,'PENDING')
                """, (
                    order_id,
                    user,
                    product,
                    qty,
                    amount
                ))

                cur.execute("""
                    INSERT INTO coordinator_2pc (
                        order_id,
                        decision
                    )
                    VALUES (%s,'PREPARING')
                """, (order_id,))

            conn.commit()

        except Exception:
            conn.rollback()
            raise


# Persist coordinator decision

def save_decision(order_id, decision):
    updated = sql("""
        UPDATE coordinator_2pc
        SET decision=%s
        WHERE order_id=%s
          AND decision='PREPARING'
    """, (decision, order_id))

    if updated != 1:
        raise RuntimeError("Coordinator decision conflict")


# Phase 2: Commit or Rollback

def finish_transaction(order_id, decision):
    if decision == "COMMIT":
        action = "commit"
        expected = "COMMITTED"
        order_status = "CONFIRMED"

    elif decision == "ABORT":
        action = "rollback"
        expected = "ABORTED"
        order_status = "FAILED"

    else:
        raise ValueError("Invalid transaction decision")

    warehouse_ok, _ = call_participant(
        WAREHOUSE_URL,
        action,
        {"order_id": order_id},
        expected
    )

    bank_ok, _ = call_participant(
        BANK_URL,
        action,
        {"order_id": order_id},
        expected
    )

    if not warehouse_ok or not bank_ok:
        app.logger.warning(
            "Transaction %s awaits recovery",
            order_id
        )

        return False

    with get_db_connection() as conn:
        conn.begin()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE orders
                    SET status=%s
                    WHERE order_id=%s
                """, (order_status, order_id))

                cur.execute("""
                    UPDATE coordinator_2pc
                    SET completed=TRUE
                    WHERE order_id=%s
                """, (order_id,))

            conn.commit()

        except Exception:
            conn.rollback()
            raise

    return True


# Receipt recovery

def save_pending_receipts():
    rows = sql("""
        SELECT
            o.order_id,
            o.user_id,
            o.product_id,
            o.qty,
            o.amount
        FROM orders o
        JOIN coordinator_2pc c
            ON o.order_id=c.order_id
        WHERE c.decision='COMMIT'
          AND c.completed=TRUE
          AND c.receipt_saved=FALSE
    """, fetch=True)

    for row in rows:
        try:
            save_receipt(
                row["order_id"],
                row["user_id"],
                row["product_id"],
                row["qty"],
                row["amount"]
            )

            sql("""
                UPDATE coordinator_2pc
                SET receipt_saved=TRUE
                WHERE order_id=%s
            """, (row["order_id"],))

        except Exception:
            app.logger.exception(
                "Receipt recovery failed for %s",
                row["order_id"]
            )


# Transaction recovery

def recover_transactions():
    with coordinator_lock:

        # No durable COMMIT decision means the transaction
        # must be aborted after coordinator failure.

        sql("""
            UPDATE coordinator_2pc
            SET decision='ABORT'
            WHERE decision='PREPARING'
        """)

        transactions = sql("""
            SELECT order_id, decision
            FROM coordinator_2pc
            WHERE completed=FALSE
        """, fetch=True)

        for transaction in transactions:
            try:
                finish_transaction(
                    transaction["order_id"],
                    transaction["decision"]
                )

            except Exception:
                app.logger.exception(
                    "Transaction recovery failed"
                )

        save_pending_receipts()


def recovery_loop():
    while True:
        try:
            recover_transactions()

        except Exception:
            app.logger.exception(
                "Recovery failed; retry scheduled"
            )

        time.sleep(RECOVERY_INTERVAL)


# Two-Phase Commit order processing

@app.post("/orders")
@app.post("/orders/2pc")
def create_order_2pc():
    data = request.get_json(silent=True)

    if not validate_request(data):
        return jsonify(error="invalid_request"), 400

    user = data["user"]
    product = data["product"]
    qty = data["qty"]

    order_id = str(uuid.uuid4())
    amount = PRODUCT_PRICE * qty

    with coordinator_lock:
        try:
            register_transaction(
                order_id,
                user,
                product,
                qty,
                amount
            )

            # Phase 1: Warehouse PREPARE

            warehouse_ok, warehouse_code = call_participant(
                WAREHOUSE_URL,
                "prepare",
                {
                    "order_id": order_id,
                    "product": product,
                    "qty": qty
                },
                "PREPARED"
            )

            bank_ok = False
            failure_code = warehouse_code

            # Phase 1: Bank PREPARE

            if warehouse_ok:
                bank_ok, bank_code = call_participant(
                    BANK_URL,
                    "prepare",
                    {
                        "order_id": order_id,
                        "user": user,
                        "amount": amount
                    },
                    "PREPARED"
                )

                failure_code = bank_code

            # Global decision

            decision = (
                "COMMIT"
                if warehouse_ok and bank_ok
                else "ABORT"
            )

            # Persist the decision before contacting participants.

            save_decision(order_id, decision)

            # Phase 2

            completed = finish_transaction(
                order_id,
                decision
            )

            if not completed:
                return jsonify(
                    order_id=order_id,
                    status="PENDING",
                    decision=decision
                ), 202

            if decision == "ABORT":
                if failure_code == 402:
                    error = "insufficient_funds"
                    status_code = 402

                elif failure_code == 409:
                    error = (
                        "out_of_stock"
                        if not warehouse_ok
                        else "transaction_conflict"
                    )
                    status_code = 409

                else:
                    error = "service_unavailable"
                    status_code = 503

                return jsonify(
                    order_id=order_id,
                    status="FAILED",
                    decision="ABORT",
                    error=error
                ), status_code

            # Save receipt after successful commit.

            receipt_saved = False

            try:
                save_receipt(
                    order_id,
                    user,
                    product,
                    qty,
                    amount
                )

                sql("""
                    UPDATE coordinator_2pc
                    SET receipt_saved=TRUE
                    WHERE order_id=%s
                """, (order_id,))

                receipt_saved = True

            except Exception:
                app.logger.exception(
                    "Receipt awaits recovery"
                )

            return jsonify(
                order_id=order_id,
                status="CONFIRMED",
                decision="COMMIT",
                receipt_saved=receipt_saved
            ), 201

        except (pymysql.MySQLError, RuntimeError):
            app.logger.exception(
                "Coordinator operation failed"
            )

            return jsonify(
                order_id=order_id,
                error="coordinator_error"
            ), 503


# Compensation-based order processing

@app.post("/orders/compensation")
def create_order_compensation():
    data = request.get_json(silent=True)

    if not validate_request(data):
        return jsonify(error="invalid_request"), 400

    user = data["user"]
    product = data["product"]
    qty = data["qty"]

    order_id = str(uuid.uuid4())
    amount = PRODUCT_PRICE * qty

    with coordinator_lock:
        try:
            save_order(
                order_id,
                user,
                product,
                qty,
                amount
            )

            warehouse_payload = {
                "order_id": order_id,
                "product": product,
                "qty": qty
            }

            warehouse_ok, warehouse_code = call_participant(
                WAREHOUSE_URL,
                "reserve",
                warehouse_payload,
                "RESERVED"
            )

            if not warehouse_ok:
                if warehouse_code == 409:
                    update_order_status(
                        order_id,
                        "FAILED"
                    )

                    return jsonify(
                        order_id=order_id,
                        status="FAILED",
                        error="out_of_stock"
                    ), 409

                return jsonify(
                    order_id=order_id,
                    status="PENDING",
                    error="service_unavailable"
                ), 503

            bank_ok, bank_code = call_participant(
                BANK_URL,
                "charge",
                {
                    "order_id": order_id,
                    "user": user,
                    "amount": amount
                },
                "CHARGED"
            )

            if not bank_ok:
                if bank_code == 402:

                    released, _ = call_participant(
                        WAREHOUSE_URL,
                        "release",
                        warehouse_payload,
                        "RELEASED"
                    )

                    if released:
                        update_order_status(
                            order_id,
                            "FAILED"
                        )

                        return jsonify(
                            order_id=order_id,
                            status="FAILED",
                            error="insufficient_funds"
                        ), 402

                return jsonify(
                    order_id=order_id,
                    status="PENDING",
                    error="service_unavailable"
                ), 503

            update_order_status(
                order_id,
                "CONFIRMED"
            )

            receipt_saved = False

            try:
                save_receipt(
                    order_id,
                    user,
                    product,
                    qty,
                    amount
                )

                receipt_saved = True

            except Exception:
                app.logger.exception(
                    "Compensation order receipt failed"
                )

            return jsonify(
                order_id=order_id,
                status="CONFIRMED",
                receipt_saved=receipt_saved
            ), 201

        except pymysql.MySQLError:
            app.logger.exception(
                "Compensation order failed"
            )

            return jsonify(
                order_id=order_id,
                error="database_error"
            ), 503


# Get order by ID

@app.get("/orders/<order_id>")
def get_order(order_id):
    try:
        rows = sql("""
            SELECT
                order_id,
                user_id AS user,
                product_id AS product,
                qty,
                amount,
                status
            FROM orders
            WHERE order_id=%s
        """, (order_id,), fetch=True)

        if not rows:
            return jsonify(
                error="order_not_found"
            ), 404

        return jsonify(rows[0])

    except pymysql.MySQLError:
        return jsonify(error="database_error"), 503


# Get transaction status

@app.get("/transactions/<order_id>")
def transaction_status(order_id):
    try:
        rows = sql("""
            SELECT
                order_id,
                decision,
                completed,
                receipt_saved
            FROM coordinator_2pc
            WHERE order_id=%s
        """, (order_id,), fetch=True)

        if not rows:
            return jsonify(
                error="transaction_not_found"
            ), 404

        return jsonify(rows[0])

    except pymysql.MySQLError:
        return jsonify(error="database_error"), 503


# Get distributed system state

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

        orders = {
            "CONFIRMED": 0,
            "FAILED": 0,
            "PENDING": 0
        }

        rows = sql("""
            SELECT status, COUNT(*) AS total
            FROM orders
            GROUP BY status
        """, fetch=True)

        for row in rows:
            orders[row["status"]] = row["total"]

        return jsonify(
            stock=stock,
            balances=balances,
            orders=orders
        )

    except (
        requests.RequestException,
        pymysql.MySQLError,
        ValueError,
        KeyError
    ):
        return jsonify(
            error="service_unavailable"
        ), 503


# Manual transaction recovery

@app.post("/admin/recover")
def recover_now():
    if not admin_authorized():
        return jsonify(error="unauthorized"), 401

    try:
        recover_transactions()

        pending = sql("""
            SELECT COUNT(*) AS total
            FROM coordinator_2pc
            WHERE completed=FALSE
        """, fetch=True)

        return jsonify(
            status="ok",
            pending=pending[0]["total"]
        )

    except Exception:
        app.logger.exception("Manual recovery failed")

        return jsonify(error="recovery_failed"), 503


# Reset system for laboratory testing

@app.post("/admin/reset")
def reset_system():
    if not admin_authorized():
        return jsonify(error="unauthorized"), 401

    with coordinator_lock:
        try:
            pending = sql("""
                SELECT order_id
                FROM coordinator_2pc
                WHERE completed=FALSE
                   OR (
                       decision='COMMIT'
                       AND receipt_saved=FALSE
                   )
            """, fetch=True)

            if pending:
                return jsonify(
                    error="unfinished_transactions_exist"
                ), 409

            legacy_pending = sql("""
                SELECT order_id
                FROM orders
                WHERE status='PENDING'
            """, fetch=True)

            if legacy_pending:
                return jsonify(
                    error="pending_orders_exist"
                ), 409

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

            with get_db_connection() as conn:
                conn.begin()

                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM coordinator_2pc"
                        )

                        cur.execute(
                            "DELETE FROM orders"
                        )

                    conn.commit()

                except Exception:
                    conn.rollback()
                    raise

            return jsonify(status="ok")

        except (
            requests.RequestException,
            pymysql.MySQLError
        ):
            app.logger.exception("System reset failed")

            return jsonify(
                error="reset_failed"
            ), 503


# Application startup

if __name__ == "__main__":
    init_db()

    threading.Thread(
        target=recovery_loop,
        name="transaction-recovery",
        daemon=True
    ).start()

    app.run(
        host="0.0.0.0",
        port=SHOP_PORT,
        debug=False,
        use_reloader=False
    )