"""Check a fresh deploy: the private URL refuses unsigned requests, /health
answers with the expected model version, /predict returns a count, and a bad
tract gets 400. Run by ml.yml after deploying:

    python infra/aws/check_deploy.py URL GIT_SHA
"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from call import call  # noqa: E402


def main(url: str, sha: str) -> int:
    try:
        urllib.request.urlopen(url.rstrip("/") + "/health", timeout=30)
        print("FAIL: unsigned request was accepted; the URL should require AWS_IAM auth")
        return 1
    except urllib.error.HTTPError as e:
        if e.code != 403:
            print(f"FAIL: unsigned request returned {e.code}, expected 403")
            return 1
    print("unsigned request refused (403)")

    # A new image can take a few seconds to start; the first call also loads the model.
    for attempt in range(12):
        status, health = call(url, "/health")
        if status == 200:
            break
        print(f"waiting for /health ({status}: {health})")
        time.sleep(5)
    print("health:", health)
    if status != 200 or health.get("model_version") != sha:
        print(f"FAIL: expected model_version {sha}")
        return 1

    status, pred = call(url, "/predict", {"tract_id": "17031010100", "departure_time": "08:00"})
    print("predict:", status, pred)
    if status != 200 or not isinstance(pred.get("jobs_45"), int) or pred["jobs_45"] < 0:
        print("FAIL: /predict did not return a job count")
        return 1

    status, err = call(url, "/predict", {"tract_id": "nope", "departure_time": "08:00"})
    if status != 400:
        print(f"FAIL: unknown tract returned {status}, expected 400")
        return 1
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
