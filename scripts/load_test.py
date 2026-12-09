import argparse
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from urllib.request import Request, urlopen
from urllib.error import HTTPError

parser = argparse.ArgumentParser()
parser.add_argument(
    "--url",
    default="http://127.0.0.1:8080"
)
parser.add_argument("--users", type=int, default=20)
parser.add_argument("--qty", type=int, default=1)
args = parser.parse_args()

BASE_URL = args.url.rstrip("/")
barrier = threading.Barrier(args.users)


def get_state():
    with urlopen(BASE_URL + "/state", timeout=30) as response:
        return json.loads(response.read().decode())


def purchase(user_id):
    payload = json.dumps({
        "user": user_id,
        "product": "p1",
        "qty": args.qty
    }).encode("utf-8")

    request = Request(
        BASE_URL + "/orders/compensation",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    barrier.wait()

    try:
        with urlopen(request, timeout=60) as response:
            result = json.loads(response.read().decode())
            return user_id, response.status, result

    except HTTPError as error:
        result = json.loads(error.read().decode())
        return user_id, error.code, result

    except Exception as error:
        return user_id, 0, {"error": str(error)}


def main():
    print("=== INITIAL STATE ===")
    before = get_state()
    print(json.dumps(before, indent=2))

    start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=args.users) as executor:
        results = list(executor.map(
            purchase,
            [f"u{i}" for i in range(1, args.users + 1)]
        ))

    elapsed = time.perf_counter() - start

    print("\n=== PURCHASE RESULTS ===")

    for user, code, result in results:
        print(user, code, json.dumps(result))

    counts = Counter(code for _, code, _ in results)

    confirmed = sum(
        code == 201 and result.get("status") == "CONFIRMED"
        for _, code, result in results
    )

    print("\n=== SUMMARY ===")
    print("Total requests:", len(results))
    print("Confirmed:", confirmed)
    print("Other responses:", len(results) - confirmed)
    print("HTTP codes:", dict(counts))
    print("Execution time:", round(elapsed, 2), "seconds")

    print("\n=== FINAL STATE ===")
    after = get_state()
    print(json.dumps(after, indent=2))

    initial_stock = before["stock"]["p1"]
    final_stock = after["stock"]["p1"]
    expected_stock = initial_stock - confirmed * args.qty

    print("\n=== CONSISTENCY CHECK ===")
    print("Initial stock:", initial_stock)
    print("Final stock:", final_stock)
    print("Expected stock:", expected_stock)
    print(
        "Stock consistency:",
        "OK" if final_stock == expected_stock else "VIOLATED"
    )
    print(
        "Overselling:",
        "YES" if confirmed * args.qty > initial_stock else "NO"
    )


if __name__ == "__main__":
    main()