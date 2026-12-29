"""Post one final RISE check from the scheduled hosted report job."""

from http.client import HTTPSConnection
import json
import os
import re
import sys
from urllib.parse import urlencode

CONTEXT = "toolchain-ci-rise-test"
STATES = {"success", "warning", "fail"}
REPO = "riseproject-dev/gcc-precommit-ci"
TARGET = re.compile(
    rf"https://github\.com/{REPO}/issues/[1-9][0-9]*#issuecomment-[1-9][0-9]*"
)


def request(path, token=None, data=None):
    # Never forward credentials on redirects or retry an ambiguous POST.
    conn = HTTPSConnection("patchwork.sourceware.org", timeout=30)
    try:
        headers = {"Accept": "application/json", "User-Agent": "RISE-GCC-precommit"}
        if token:
            headers["Authorization"] = f"Token {token}"
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(
            "POST" if data else "GET",
            "/api/1.3/" + path,
            urlencode(data) if data else None,
            headers,
        )
        response = conn.getresponse()
        if response.status != (201 if data else 200):
            raise RuntimeError(f"Patchwork HTTP {response.status}")
        if 'rel="next"' in response.getheader("Link", ""):
            raise ValueError("incomplete Patchwork response")
        return json.loads(response.read(4 * 1024 * 1024))
    finally:
        conn.close()


def publish(patch, result, username, token, api=request):
    if (
        type(patch) is not int
        or patch < 1
        or not token
        or not username
        or set(result) != {"state", "description", "target_url"}
        or result["state"] not in STATES
        or not TARGET.fullmatch(result["target_url"])
        or not 0 < len(result["description"]) <= 255
        or not result["description"].isprintable()
    ):
        raise ValueError("invalid final check")

    path = f"patches/{patch}/checks/"

    def existing():
        checks = api(path + "?per_page=100")
        if not isinstance(checks, list):
            raise ValueError("missing check list")
        return [
            row
            for row in checks
            if row["user"]["username"] == username
            and row["context"] == CONTEXT
            and row["state"] in STATES
        ]

    if existing():
        return "already reported"
    payload = dict(result, context=CONTEXT)
    created = api(path, token=token, data=payload)
    if not any(
        row["id"] == created["id"] and all(row[k] == v for k, v in payload.items())
        for row in existing()
    ):
        raise RuntimeError("check could not be verified")
    return "published and verified"


def main():
    if (
        os.environ["GITHUB_REPOSITORY"] != REPO
        or os.environ["GITHUB_REF"] != "refs/heads/main"
        or os.environ["GITHUB_EVENT_NAME"] != "schedule"
        or os.environ["GITHUB_WORKFLOW"] not in ("Patchworks", "Downtime-Runner")
        or os.environ["REPORTING"] != "final"
    ):
        raise SystemExit("Not a production polling run")
    token = os.environ.pop("PATCHWORK_FINAL_TOKEN")
    username = os.environ["PATCHWORK_CHECK_USERNAME"].strip()
    failed = False
    for patch, result in json.loads(os.environ["REPORTS"]):
        try:
            status = publish(patch, result, username, token)
            print(f"Patch {patch} · {status}")
        except Exception as error:
            # Neither server response bodies nor request headers belong in CI logs.
            reason = (
                str(error) if isinstance(error, RuntimeError) else type(error).__name__
            )
            print(
                f"::error::Patch {patch} · {reason}. Check Patchwork before retrying."
            )
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
