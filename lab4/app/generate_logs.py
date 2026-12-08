import json
import random
import urllib.request
from datetime import datetime, timedelta, timezone

ES_URL = "http://localhost:9200"

SERVICES = ["api-gateway", "auth-service", "order-service", "payment-service", "notification-worker"]
HOSTS = ["node-eu-1", "node-eu-2", "node-eu-3"]

SCENARIOS = [
    ("INFO", 200, "Incoming POST /api/v1/orders request routed successfully", (12, 45)),
    ("INFO", 200, "JWT token validated for user session", (5, 20)),
    ("INFO", 201, "Order record persisted in primary PostgreSQL database", (25, 80)),
    ("WARN", 429, "Rate limit threshold 80% reached for client subnet", (15, 50)),
    ("WARN", 504, "Upstream payment gateway response latency degraded above 800ms", (810, 1450)),
    ("ERROR", 500, "Database connection pool timeout while acquiring connection", (2000, 3500)),
    ("ERROR", 502, "Payment provider webhook signature verification failed", (120, 300)),
    ("ERROR", 503, "Circuit breaker opened for inventory-service after 5 consecutive failures", (50, 150)),
]

def generate_bulk_payload(target: str, count: int = 36) -> str:
    now = datetime.now(timezone.utc)
    lines = []
    traces = [f"tr-{random.randint(100000, 999999)}" for _ in range(10)]

    for i in range(count):
        ts = now - timedelta(minutes=random.randint(1, 55), seconds=random.randint(0, 59))
        service = random.choice(SERVICES)
        host = random.choice(HOSTS)
        trace_id = random.choice(traces)

        # ~25% ошибок, ~20% предупреждений, ~55% INFO
        weights = [20, 20, 20, 10, 10, 8, 6, 6]
        level, status_code, message, lat_range = random.choices(SCENARIOS, weights=weights, k=1)[0]
        latency_ms = random.randint(*lat_range)

        meta = {"index": {"_index": target}}
        doc = {
            "@timestamp": ts.isoformat(),
            "service": service,
            "level": level,
            "trace_id": trace_id,
            "host": host,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "message": f"[{service}] {message} (attempt={random.randint(1, 3)})"
        }
        lines.append(json.dumps(meta))
        lines.append(json.dumps(doc))

    return "\n".join(lines) + "\n"

def send_bulk(target: str, count: int = 36):
    payload = generate_bulk_payload(target, count).encode("utf-8")
    req = urllib.request.Request(
        f"{ES_URL}/_bulk?refresh=true",
        data=payload,
        headers={"Content-Type": "application/x-ndjson"},
        method="POST"
    )
    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read().decode("utf-8"))
        print(f"Target: {target} | Errors: {result['errors']} | Indexed items: {len(result['items'])}")

if __name__ == "__main__":
    send_bulk("app-logs-demo", 36)
