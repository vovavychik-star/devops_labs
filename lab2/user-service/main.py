import os
import json
import uuid
from datetime import datetime
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse
from confluent_kafka import Producer

app = FastAPI()

KAFKA_BROKER = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
TOPIC = os.getenv("KAFKA_TOPIC", "orders")

producer_conf = {"bootstrap.servers": KAFKA_BROKER}
producer = Producer(producer_conf)

orders_history = []


def render_page(last_msg: str = "") -> str:
    rows = "".join(
        f"<tr><td>{o['order_id']}</td><td>{o['item']}</td>"
        f"<td><b>{o['partition']}</b></td><td><b>{o['offset']}</b></td><td>{o['time']}</td></tr>"
        for o in reversed(orders_history)
    )
    alert = f"<div style='padding:10px;background:#e6ffed;border:1px solid #34d058;margin-bottom:15px;'>{last_msg}</div>" if last_msg else ""
    return f"""
    <html>
    <head><title>User Service (Producer)</title></head>
    <body style="font-family:sans-serif;max-width:750px;margin:40px auto;">
        <h2>🛒 User Service — Создание заказа (Kafka Producer)</h2>
        {alert}
        <form method="post" action="/order" style="margin-bottom:25px;">
            <input type="text" name="item" placeholder="Состав заказа (например: Пицца Пепперони)" required style="padding:8px;width:300px;">
            <button type="submit" style="padding:8px 16px;cursor:pointer;">Создать заказ</button>
        </form>
        <h3>Отправленные заказы:</h3>
        <table border="1" cellpadding="8" cellspacing="0" width="100%">
            <tr style="background:#f4f4f4;">
                <th>Order ID</th><th>Товар</th><th>Partition</th><th>Offset</th><th>Время</th>
            </tr>
            {rows}
        </table>
    </body>
    </html>
    """


@app.get("/", response_class=HTMLResponse)
def index():
    return render_page()


@app.post("/order", response_class=HTMLResponse)
def create_order(item: str = Form(...)):
    order_id = str(uuid.uuid4())[:8]
    now = datetime.now().strftime("%H:%M:%S")
    payload = {"order_id": order_id, "item": item, "created_at": now}
    delivery_info = {}

    def delivery_callback(err, msg):
        if err:
            delivery_info["error"] = str(err)
        else:
            delivery_info["partition"] = msg.partition()
            delivery_info["offset"] = msg.offset()

    producer.produce(
        TOPIC,
        key=order_id.encode("utf-8"),
        value=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        callback=delivery_callback,
    )
    producer.flush(5.0)

    if "error" in delivery_info:
        return render_page(f"Ошибка отправки: {delivery_info['error']}")

    record = {
        "order_id": order_id,
        "item": item,
        "partition": delivery_info["partition"],
        "offset": delivery_info["offset"],
        "time": now,
    }
    orders_history.append(record)
    return render_page(
        f"Заказ <b>{order_id}</b> отправлен в топик <b>{TOPIC}</b> "
        f"(Partition: <b>{record['partition']}</b>, Offset: <b>{record['offset']}</b>)"
    )
