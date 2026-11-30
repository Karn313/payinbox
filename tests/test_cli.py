"""`payinbox send`: what it puts on the wire and how it judges the replies."""

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from payinbox import (
    Cashfree,
    Inbox,
    MemoryStore,
    PhonePe,
    Razorpay,
    VerificationError,
    cli,
)
from payinbox.fastapi import handle_webhook
from payinbox.samples import EVENT_TYPES

SRC = Path(__file__).resolve().parents[1] / "src"
SECRET = "whsec_cli_test"
USERNAME = "merchant_user"
PASSWORD = "merchant_pass"
URL = "http://test/webhooks"

CREDENTIALS = {
    "razorpay": ["--secret", SECRET],
    "cashfree": ["--secret", SECRET],
    "phonepe": ["--username", USERNAME, "--password", PASSWORD],
}
PROVIDERS = {
    "razorpay": Razorpay(SECRET),
    "cashfree": Cashfree(SECRET),
    "phonepe": PhonePe([(USERNAME, PASSWORD)]),
}
ALL_PROVIDERS = pytest.mark.parametrize("name", list(PROVIDERS))


def parse(name, variant="valid", *extra):
    argv = ["send", name, "--url", URL, *CREDENTIALS[name], "--variant", variant]
    return cli.build_parser().parse_args([*argv, *extra])


async def run_against(respond, args):
    """Run the CLI against `respond`; return its exit code and the requests sent."""
    requests = []

    def record(request):
        requests.append(request)
        return respond(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        code = await cli.run(args, client)
    return code, requests


def status(code):
    return lambda request: httpx.Response(code)


# --- what is sent (MockTransport) -------------------------------------------


@ALL_PROVIDERS
async def test_valid_request_verifies_with_the_provider_class(name):
    code, (request,) = await run_against(status(200), parse(name))
    assert code == 0
    assert str(request.url) == URL
    PROVIDERS[name].verify(request.content, request.headers)


@pytest.mark.parametrize(
    ("name", "event_type"),
    [(name, event) for name, events in EVENT_TYPES.items() for event in events],
)
async def test_every_event_type_parses_as_itself(name, event_type):
    _, (request,) = await run_against(
        status(200), parse(name, "valid", "--event", event_type)
    )
    event = PROVIDERS[name].construct_event(request.content, request.headers)
    assert event.event_type == event_type


@ALL_PROVIDERS
async def test_duplicate_sends_two_byte_identical_requests(name):
    code, (first, second) = await run_against(status(200), parse(name, "duplicate"))
    assert code == 0
    assert first.content == second.content
    assert first.headers == second.headers
    PROVIDERS[name].verify(second.content, second.headers)


@ALL_PROVIDERS
async def test_tampered_request_fails_verification(name):
    code, (request,) = await run_against(status(400), parse(name, "tampered"))
    assert code == 0
    with pytest.raises(VerificationError):
        PROVIDERS[name].verify(request.content, request.headers)


@ALL_PROVIDERS
async def test_each_run_is_a_new_event(name):
    _, (first,) = await run_against(status(200), parse(name))
    _, (second,) = await run_against(status(200), parse(name))
    keys = {
        PROVIDERS[name].construct_event(r.content, r.headers).dedupe_key
        for r in (first, second)
    }
    assert len(keys) == 2


def test_unknown_event_type_is_rejected_by_the_parser():
    with pytest.raises(SystemExit):
        parse("razorpay", "valid", "--event", "PAYMENT_SUCCESS_WEBHOOK")


# --- how replies are judged --------------------------------------------------


@pytest.mark.parametrize(
    ("variant", "replies"),
    [
        ("valid", [500]),
        ("duplicate", [200, 409]),
        ("tampered", [200]),
    ],
)
async def test_unexpected_status_exits_1(variant, replies, capsys):
    remaining = list(replies)
    code, _ = await run_against(
        lambda request: httpx.Response(remaining.pop(0)), parse("razorpay", variant)
    )
    assert code == 1
    assert capsys.readouterr().out.splitlines()[-1].startswith("FAIL")


async def test_connection_error_is_one_line_and_exits_1(capsys):
    def refuse(request):
        raise httpx.ConnectError("connection refused")

    code, _ = await run_against(refuse, parse("razorpay"))
    assert code == 1
    assert capsys.readouterr().out.splitlines() == [
        "request 1: failed: ConnectError: connection refused"
    ]


@ALL_PROVIDERS
@pytest.mark.parametrize("variant", ["valid", "duplicate", "tampered"])
async def test_output_never_shows_credentials_or_the_signature(name, variant, capsys):
    _, requests = await run_against(status(200), parse(name, variant))
    output = capsys.readouterr().out
    hidden = [SECRET, USERNAME, PASSWORD]
    for request in requests:
        hidden += [
            request.headers.get(header, "\0")
            for header in (
                "x-razorpay-signature",
                "x-webhook-signature",
                "authorization",
            )
        ]
    assert not [value for value in hidden if value in output]


# --- end to end (ASGITransport) ----------------------------------------------


@ALL_PROVIDERS
@pytest.mark.parametrize(
    ("variant", "lines", "handler_runs"),
    [
        ("valid", ["request 1: 200 processed"], 1),
        ("duplicate", ["request 1: 200 processed", "request 2: 200 duplicate"], 1),
        ("tampered", ["request 1: 400 InvalidSignatureError"], 0),
    ],
)
async def test_end_to_end_against_a_fastapi_app(
    name, variant, lines, handler_runs, capsys
):
    events = []
    inbox = Inbox(PROVIDERS[name], MemoryStore())
    app = FastAPI()

    async def on_event(event):
        events.append(event)

    @app.post("/webhooks")
    async def webhook(request: Request) -> Response:
        return await handle_webhook(request, inbox, on_event)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport) as client:
        code = await cli.run(parse(name, variant), client)

    assert code == 0
    assert len(events) == handler_runs
    output = capsys.readouterr().out.splitlines()
    assert output[:-1] == lines
    assert output[-1].startswith("PASS")


# --- entry points ------------------------------------------------------------


def test_python_m_payinbox_send_help():
    result = subprocess.run(
        [sys.executable, "-m", "payinbox", "send", "--help"],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "phonepe: a wrong credential hash is sent instead" in result.stdout
