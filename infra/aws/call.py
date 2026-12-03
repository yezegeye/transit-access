"""Call the private API: requests to its Lambda function URL must be signed
with AWS credentials (SigV4), so a plain curl gets 403.

    python infra/aws/call.py URL /health
    python infra/aws/call.py URL /predict '{"tract_id": "17031010100", "departure_time": "08:00"}'

Credentials come from wherever the AWS CLI finds them (environment,
~/.aws/credentials, an SSO profile via AWS_PROFILE). The identity needs
lambda:InvokeFunctionUrl and lambda:InvokeFunction on the function; an admin
user has both. Needs botocore, with the crt extra for `aws login` sign-ins:
pip install "botocore[crt]".
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest


def region_of(url: str) -> str:
    m = re.match(r"https://[^.]+\.lambda-url\.([a-z0-9-]+)\.on\.aws", url)
    if not m:
        raise ValueError(f"not a Lambda function URL: {url}")
    return m.group(1)


def call(url: str, path: str, body: dict | None = None, timeout: float = 30) -> tuple[int, dict]:
    """(HTTP status, JSON response) for a signed GET (no body) or POST."""
    full = url.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"content-type": "application/json"} if data else {}
    request = AWSRequest(method="POST" if data else "GET", url=full, data=data, headers=headers)
    credentials = botocore.session.get_session().get_credentials()
    if credentials is None:
        raise SystemExit("no AWS credentials found: run `aws configure` (or set AWS_PROFILE)")
    SigV4Auth(credentials.get_frozen_credentials(), "lambda", region_of(url)).add_auth(request)
    req = urllib.request.Request(full, data=data, headers=dict(request.headers), method=request.method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        text = e.read()
        try:
            return e.code, json.loads(text)
        except ValueError:
            return e.code, {"raw": text.decode(errors="replace")}


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    status, payload = call(argv[0], argv[1], json.loads(argv[2]) if len(argv) == 3 else None)
    print(status, json.dumps(payload, indent=2))
    return 0 if status < 400 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
