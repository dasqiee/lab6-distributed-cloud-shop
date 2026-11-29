import os
from pathlib import Path

import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify

load_dotenv(Path(__file__).resolve().parent / ".env")

app = Flask(__name__)


def get_db_connection():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.getenv("DB_NAME", "shop"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        ssl_ca=os.environ["DB_SSL_CA"],
        ssl_verify_cert=True,
        ssl_verify_identity=True,
        autocommit=True
    )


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
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    CHECK (qty > 0),
                    CHECK (amount >= 0)
                ) ENGINE=InnoDB
            """)

        print("Shop database initialized successfully!")

    finally:
        connection.close()


@app.get("/health")
def health():
    return jsonify({
        "service": "shop",
        "status": "ok"
    })


@app.get("/health/db")
def database_health():
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT DATABASE() AS db")
            result = cursor.fetchone()

        return jsonify({
            "service": "shop",
            "database": result["db"],
            "status": "ok"
        })

    finally:
        connection.close()


if __name__ == "__main__":
    init_db()

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("SHOP_PORT", "8080"))
    )