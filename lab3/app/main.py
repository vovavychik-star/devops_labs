import os
import time
from typing import Optional

import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from prometheus_client import Gauge
from prometheus_fastapi_instrumentator import Instrumentator

app = FastAPI(title="Delivery Orders Service (Read/Write Splitting)")
Instrumentator().instrument(app).expose(app)

DB_USER = os.getenv("DB_USER", "app_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "app_password")
DB_NAME = os.getenv("DB_NAME", "delivery_db")
PRIMARY_HOST = os.getenv("PRIMARY_HOST", "pg-primary")
REPLICA_HOST = os.getenv("REPLICA_HOST", "pg-replica")

# Prometheus метрики для мониторинга кластера PostgreSQL (Часть 6)
PG_NODE_UP = Gauge("pg_node_up", "Database node availability (1=up, 0=down)", ["role", "host"])
PG_ACTIVE_CONNECTIONS = Gauge("pg_active_connections", "Active connections to PostgreSQL", ["role", "host"])
PG_REPLICATION_LAG_BYTES = Gauge("pg_replication_lag_bytes", "Replication lag in bytes (sent_lsn - replay_lsn)")
PG_REPLICATION_LAG_SECONDS = Gauge("pg_replication_lag_seconds", "Replication replay lag in seconds")


def get_primary_conn():
    return psycopg2.connect(
        host=PRIMARY_HOST,
        port=5432,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        connect_timeout=2,
    )


def get_replica_conn():
    return psycopg2.connect(
        host=REPLICA_HOST,
        port=5432,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        connect_timeout=2,
    )


def collect_pg_metrics():
    # Метрики Primary и pg_stat_replication
    try:
        conn = get_primary_conn()
        PG_NODE_UP.labels(role="primary", host=PRIMARY_HOST).set(1)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s;", (DB_NAME,))
            PG_ACTIVE_CONNECTIONS.labels(role="primary", host=PRIMARY_HOST).set(cur.fetchone()[0])

            cur.execute(
                """
                SELECT
                    COALESCE(pg_wal_lsn_diff(sent_lsn, replay_lsn), 0) AS lag_bytes,
                    COALESCE(EXTRACT(EPOCH FROM replay_lag), 0) AS lag_seconds
                FROM pg_stat_replication
                LIMIT 1;
                """
            )
            row = cur.fetchone()
            if row:
                PG_REPLICATION_LAG_BYTES.set(float(row[0]))
                PG_REPLICATION_LAG_SECONDS.set(float(row[1]))
            else:
                PG_REPLICATION_LAG_BYTES.set(0)
                PG_REPLICATION_LAG_SECONDS.set(0)
        conn.close()
    except Exception:
        PG_NODE_UP.labels(role="primary", host=PRIMARY_HOST).set(0)
        PG_ACTIVE_CONNECTIONS.labels(role="primary", host=PRIMARY_HOST).set(0)

    # Метрики Replica
    try:
        conn = get_replica_conn()
        PG_NODE_UP.labels(role="replica", host=REPLICA_HOST).set(1)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s;", (DB_NAME,))
            PG_ACTIVE_CONNECTIONS.labels(role="replica", host=REPLICA_HOST).set(cur.fetchone()[0])
        conn.close()
    except Exception:
        PG_NODE_UP.labels(role="replica", host=REPLICA_HOST).set(0)
        PG_ACTIVE_CONNECTIONS.labels(role="replica", host=REPLICA_HOST).set(0)


@app.middleware("http")
async def update_db_metrics_on_scrape(request, call_next):
    if request.url.path == "/metrics":
        collect_pg_metrics()
    return await call_next(request)


class OrderCreate(BaseModel):
    customer_name: str
    items: str
    total_price: float


@app.on_event("startup")
def init_db():
    for _ in range(15):
        try:
            conn = get_primary_conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS orders (
                        id SERIAL PRIMARY KEY,
                        customer_name VARCHAR(100) NOT NULL,
                        items TEXT NOT NULL,
                        total_price NUMERIC(10, 2) NOT NULL,
                        status VARCHAR(30) NOT NULL DEFAULT 'created',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
            conn.commit()
            conn.close()
            break
        except Exception as e:
            print(f"Waiting for primary DB: {e}")
            time.sleep(2)


@app.get("/health")
def health():
    status = {"primary": "ok", "replica": "ok", "primary_host": PRIMARY_HOST, "replica_host": REPLICA_HOST}
    try:
        conn = get_primary_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_is_in_recovery();")
            status["primary_in_recovery"] = cur.fetchone()[0]
        conn.close()
    except Exception as e:
        status["primary"] = f"error: {e}"

    try:
        conn = get_replica_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_is_in_recovery();")
            status["replica_in_recovery"] = cur.fetchone()[0]
        conn.close()
    except Exception as e:
        status["replica"] = f"error: {e}"

    return status


@app.post("/orders")
def create_order(order: OrderCreate):
    try:
        conn = get_primary_conn()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO orders (customer_name, items, total_price)
                VALUES (%s, %s, %s)
                RETURNING id, customer_name, items, total_price, status, created_at;
                """,
                (order.customer_name, order.items, order.total_price),
            )
            new_order = cur.fetchone()
            cur.execute("SELECT inet_server_addr()::text AS db_ip, pg_is_in_recovery() AS is_replica;")
            node_info = cur.fetchone()
        conn.commit()
        conn.close()
        return {
            "source_node": "PRIMARY",
            "node_info": node_info,
            "order": new_order,
        }
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Write to primary failed: {e}")


@app.get("/orders/{order_id}")
def get_order(order_id: int):
    try:
        conn = get_replica_conn()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, customer_name, items, total_price, status, created_at FROM orders WHERE id = %s;",
                (order_id,),
            )
            order = cur.fetchone()
            cur.execute("SELECT inet_server_addr()::text AS db_ip, pg_is_in_recovery() AS is_replica;")
            node_info = cur.fetchone()
        conn.close()
        if not order:
            raise HTTPException(
                status_code=404,
                detail=f"Order {order_id} not found on REPLICA yet (possible replication lag!)",
            )
        return {
            "source_node": "REPLICA",
            "node_info": node_info,
            "order": order,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Read from replica failed: {e}")


@app.get("/orders")
def list_orders(limit: int = 10):
    try:
        conn = get_replica_conn()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, customer_name, items, total_price, status, created_at FROM orders ORDER BY id DESC LIMIT %s;",
                (limit,),
            )
            rows = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS total FROM orders;")
            total = cur.fetchone()["total"]
            cur.execute("SELECT inet_server_addr()::text AS db_ip, pg_is_in_recovery() AS is_replica;")
            node_info = cur.fetchone()
        conn.close()
        return {
            "source_node": "REPLICA",
            "node_info": node_info,
            "total_orders": total,
            "orders": rows,
        }
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Read from replica failed: {e}")
