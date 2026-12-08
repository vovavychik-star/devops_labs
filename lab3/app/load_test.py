import time
import urllib.request
import urllib.error
import json
from concurrent.futures import ThreadPoolExecutor

BASE_URL = "http://localhost:8000"


def worker(i: int):
    payload = json.dumps({
        "customer_name": f"Client #{i}",
        "items": f"Burger Set #{i}, Fries",
        "total_price": 750.0 + (i % 500)
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{BASE_URL}/orders",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=5) as resp:
            created = json.loads(resp.read().decode("utf-8"))
            order_id = created["order"]["id"]
        write_ms = (time.perf_counter() - t0) * 1000

        # Сразу пытаемся прочитать созданный заказ с REPLICA (read-after-write check)
        t1 = time.perf_counter()
        try:
            with urllib.request.urlopen(f"{BASE_URL}/orders/{order_id}", timeout=5) as r_resp:
                read_ms = (time.perf_counter() - t1) * 1000
                return ("OK", order_id, write_ms, read_ms)
        except urllib.error.HTTPError as e:
            read_ms = (time.perf_counter() - t1) * 1000
            if e.code == 404:
                return ("STALE_READ_404", order_id, write_ms, read_ms)
            return (f"HTTP_{e.code}", order_id, write_ms, read_ms)
    except Exception as e:
        return (f"ERR:{e}", None, 0.0, 0.0)


def main():
    total_requests = 200
    workers = 10
    print(f"Starting load test: {total_requests} write+read cycles ({workers} threads)...")
    start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(1, total_requests + 1)))

    elapsed = time.perf_counter() - start
    ok_count = sum(1 for r in results if r[0] == "OK")
    stale_count = sum(1 for r in results if r[0] == "STALE_READ_404")
    err_count = total_requests - ok_count - stale_count
    avg_write = sum(r[2] for r in results) / len(results)
    avg_read = sum(r[3] for r in results) / len(results)

    print(f"\n--- Load Test Summary ({elapsed:.2f}s, {total_requests / elapsed:.1f} req/s) ---")
    print(f"Immediate Read Hit (OK):      {ok_count}")
    print(f"Stale Read (404 on Replica):  {stale_count}")
    print(f"Other Errors:                 {err_count}")
    print(f"Avg Write Latency (Primary):  {avg_write:.2f} ms")
    print(f"Avg Read Latency (Replica):   {avg_read:.2f} ms")


if __name__ == "__main__":
    main()
