"""`payinbox send`: post a signed sample webhook to an endpoint and check the reply."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
from collections.abc import Sequence
from typing import Any

import httpx

from payinbox.providers import cashfree, phonepe, razorpay
from payinbox.samples import EVENT_TYPES, sample_payload

# The status codes a correct endpoint answers with, one per request sent.
_EXPECTED = {"valid": [200], "duplicate": [200, 200], "tampered": [400]}

_SEND_DESCRIPTION = """\
Post a signed sample webhook to URL and check the response.

  payinbox send razorpay --url URL --secret S [--event TYPE] [--variant V]
  payinbox send cashfree --url URL --secret S [--event TYPE] [--variant V]
  payinbox send phonepe --url URL --username U --password P [--event TYPE]
                        [--variant V]

variants:
  valid      one correctly signed request; expects 200
  duplicate  the same request twice, byte for byte; expects 200 then 200
  tampered   razorpay, cashfree: the body is changed after signing; expects 400
             phonepe: a wrong credential hash is sent instead, because PhonePe
             does not sign the body and a changed body cannot be detected

The exit code is 0 when the responses are the expected ones and 1 otherwise.
Run "payinbox send PROVIDER --help" for that provider's event types.
"""


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="payinbox", description="Tools for testing a webhook endpoint."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser(
        "send",
        help="post a signed sample webhook to a URL",
        description=_SEND_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    providers = send.add_subparsers(dest="provider", required=True)
    for name, event_types in EVENT_TYPES.items():
        provider = providers.add_parser(name)
        provider.add_argument("--url", required=True, help="the webhook endpoint")
        if name == "phonepe":
            provider.add_argument("--username", required=True)
            provider.add_argument("--password", required=True)
        else:
            provider.add_argument("--secret", required=True, help="webhook secret")
        provider.add_argument(
            "--event",
            choices=event_types,
            default=event_types[0],
            help="default: %(default)s",
        )
        provider.add_argument(
            "--variant",
            choices=tuple(_EXPECTED),
            default="valid",
            help="default: %(default)s",
        )
    return parser


def _random_ids(provider: str) -> dict[str, Any]:
    """Fresh ids, so each run is a new event and not a duplicate of the last run."""
    if provider == "cashfree":
        # Cashfree's own payment and refund ids are numbers.
        return {
            "payment_id": secrets.randbelow(10**10),
            "order_id": f"order_{secrets.token_hex(7)}",
            "refund_id": secrets.randbelow(10**10),
        }
    tag = secrets.token_hex(7)
    return {
        "payment_id": f"pay_{tag}",
        "order_id": f"order_{tag}",
        "refund_id": f"rfnd_{tag}",
    }


def _signed_request(args: argparse.Namespace) -> tuple[bytes, dict[str, str]]:
    """Build the body to send and the headers that sign it, per the variant."""
    payload = sample_payload(args.provider, args.event, **_random_ids(args.provider))
    body = json.dumps(payload).encode()
    tampered = args.variant == "tampered"
    if args.provider == "phonepe":
        # PhonePe does not sign the body, so the only detectable tampering is
        # a wrong credential hash.
        password = args.password + "-wrong" if tampered else args.password
        headers = phonepe.auth_headers(args.username, password)
    else:
        module = razorpay if args.provider == "razorpay" else cashfree
        headers = module.sign_headers(body, args.secret)
        if tampered:
            # Still valid JSON, but no longer the bytes that were signed.
            body += b" "
    return body, {**headers, "content-type": "application/json"}


def _outcome(response: httpx.Response) -> str:
    """The `status` or `error` field of a `handle_webhook` response, if any."""
    try:
        data = response.json()
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("status") or data.get("error") or "")


async def run(args: argparse.Namespace, client: httpx.AsyncClient) -> int:
    """Send the requests for `args.variant`; return 0 if the replies are as expected."""
    body, headers = _signed_request(args)
    expected = _EXPECTED[args.variant]
    statuses = []
    for number in range(1, len(expected) + 1):
        try:
            # The same bytes and headers every time: a duplicate is identical.
            response = await client.post(args.url, content=body, headers=headers)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            print(f"request {number}: failed: {type(exc).__name__}: {exc}")
            return 1
        statuses.append(response.status_code)
        print(f"request {number}: {response.status_code} {_outcome(response)}".rstrip())
    if statuses == expected:
        print(f"PASS: {args.variant} {args.event} got {_join(statuses)}")
        return 0
    print(
        f"FAIL: {args.variant} {args.event} expected {_join(expected)}, "
        f"got {_join(statuses)}"
    )
    return 1


def _join(statuses: Sequence[int]) -> str:
    return ", ".join(str(status) for status in statuses)


async def _run_with_client(args: argparse.Namespace) -> int:
    async with httpx.AsyncClient() as client:
        return await run(args, client)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of the `payinbox` command; returns the exit code."""
    args = build_parser().parse_args(argv)
    return asyncio.run(_run_with_client(args))
