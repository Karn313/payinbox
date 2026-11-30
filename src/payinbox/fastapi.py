"""FastAPI glue: call `handle_webhook` from inside your own route."""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from payinbox.errors import PayinboxError
from payinbox.inbox import Handler, Inbox, Outcome

logger = logging.getLogger(__name__)

_STATUS = {Outcome.PROCESSED: 200, Outcome.DUPLICATE: 200, Outcome.IN_PROGRESS: 409}


async def handle_webhook(
    request: Request, inbox: Inbox, handler: Handler
) -> JSONResponse:
    """Run the request through `inbox` and turn the result into a response.

    - processed or duplicate: 200 `{"status": "processed" | "duplicate"}`
    - another delivery is in flight: 409 `{"status": "in_progress"}`
    - bad signature or payload: 400 `{"error": "<exception class name>"}`

    An exception from the handler or the store propagates, so FastAPI answers
    500 and the provider retries.
    """
    # The raw bytes, never a parsed model: the signature covers these bytes.
    body = await request.body()
    try:
        outcome = await inbox.process(body, request.headers, handler)
    except PayinboxError as exc:
        # The detail goes to the log only; the caller is unauthenticated.
        logger.warning("webhook rejected: %s", exc)
        return JSONResponse({"error": type(exc).__name__}, status_code=exc.http_status)
    return JSONResponse({"status": outcome.value}, status_code=_STATUS[outcome])
