import os
import json
import time
import socket
import threading
from datetime import datetime
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from confluent_kafka import Consumer

app = FastAPI()

KAFKA_BROKER = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
TOPIC = os.getenv("KAFKA_TOPIC", "orders")
GROUP_ID = os.getenv("KAFKA_GROUP_ID", "picker-group")
HOSTNAME = socket.gethostname()

processed_orders = []


def consume_loop():
    conf = {
        "bootstrap.servers": KAFKA_BROKER,
        "group.id": GROUP_ID,
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
    }
    consumer = Consumer(conf)
    consumer.subscribe([TOPIC])

    while True:
        msg = consumer.poll(1.0)
        if msg is None:
            continue
        if msg.error():
            print(f"Consumer error: {msg.error()}")
            continue

        data = json.loads(msg.value().decode("utf-8"))
        # Имитация времени сборки заказа на складе
        time.sleep(2)

        processed_orders.append({
            "order_id": data.get("order_id"),
            "item": data.get("item"),
            "partition": msg.partition(),
            "offset": msg.offset(),
            "worker": HOSTNAME,
            "processed_at": datetime.now().strftime("%H:%M:%S"),
        })
        consumer.commit(msg)


@app.on_event("startup")
def start_consumer():
    thread = threading.Thread(target=consume_loop, daemon=True)
    thread.start()


@app.get("/", response_class=HTMLResponse)
def index():
    rows = "".join(
        f"<tr><td>{o['order_id']}</td><td>{o['item']}</td>"
        f"<td><b>{o['partition']}</b></td><td><b>{o['offset']}</b></td>"
        f"<td><code>{o['worker']}</code></td><td>{o['processed_at']}</td></tr>"
        for o in reversed(processed_orders)
    )
    return f"""
    <html>
    <head>
        <title>Picker Service (Consumer)</title>
        <meta http-equiv="refresh" content="3">
    </head>
    <body style="font-family:sans-serif;max-width:850px;margin:40px auto;">
        <h2>📦 Picker Service — Сборка заказов (Kafka Consumer)</h2>
        <p>Инстанс воркера (Container ID): <code><b>{HOSTNAME}</b></code> | Consumer Group: <code>{GROUP_ID}</code></p>
        <p style="color:#666;font-size:13px;">Страница автоматически обновляется каждые 3 секунды.</p>
        <table border="1" cellpadding="8" cellspacing="0" width="100%">
            <tr style="background:#f4f4f4;">
                <th>Order ID</th><th>Товар</th><th>Partition</th><th>Offset</th><th>Воркер</th><th>Собран в</th>
            </tr>
            {rows}
        </table>
    </body>
    </html>
    """
