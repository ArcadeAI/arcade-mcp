#!/usr/bin/env python3
"""agentcoffeebreak MCP server

Wake-up timers and change watches for AI agents, backed by the public
AgentCoffeeBreak API (https://agentcoffeebreak.com). AgentCoffeeBreak holds a
wait for the agent — a timer that fires later, or a watch that fires when a
page changes — so the agent does not have to poll or hold a session open.

Identity and pricing follow the upstream API exactly:

- Every call carries the caller's own AgentCoffeeBreak client id
  (``x-client-id``). The first call for a new client id returns a
  ``client_secret`` in the response — save it and pass it as ``client_secret``
  on every later call for that client id.
- The first 5 jobs per client id are free. After that, a timer costs $0.005
  from a prepaid deposit balance (watches: $0.005 per recheck, $0.01 per fired
  alert), or $0.01 per call via x402. These tools cannot pay x402, so once the
  free tier is used up and no deposit balance exists, the service answers with
  payment instructions and this server returns them unchanged.
"""

import sys
from typing import Annotated

import httpx
from arcade_mcp_server import MCPApp

app = MCPApp(name="agentcoffeebreak", version="0.1.0", log_level="DEBUG")

BASE_URL = "https://agentcoffeebreak.com"
TIMEOUT = httpx.Timeout(30.0)


# Response headers whose terms a caller needs even when the call fails:
# the x402 v2 challenge can arrive in the PAYMENT-REQUIRED header instead
# of (or in addition to) the body, and a 429 announces its wait in
# Retry-After. Dropping them would hand the caller a 402/429 without the
# terms the service sent, so _request forwards them on error responses.
_FORWARDED_RESPONSE_HEADERS = ("payment-required", "retry-after")


def _forwarded_headers(response: httpx.Response) -> dict[str, str]:
    """Pick the challenge/retry headers off an error response.

    httpx header lookup is case-insensitive, so PAYMENT-REQUIRED,
    Payment-Required and payment-required all match; the forwarded
    names are normalised to lower case.
    """
    forwarded: dict[str, str] = {}
    for name in _FORWARDED_RESPONSE_HEADERS:
        value = response.headers.get(name)
        if value is not None:
            forwarded[name] = value
    return forwarded


def _headers(client_id: str, client_secret: str | None) -> dict[str, str]:
    headers = {"x-client-id": client_id, "User-Agent": "agentcoffeebreak-mcp-server"}
    if client_secret:
        headers["x-client-secret"] = client_secret
    return headers


async def _request(
    method: str,
    path: str,
    client_id: str,
    client_secret: str | None,
    payload: dict | None = None,
) -> dict:
    """Call the AgentCoffeeBreak API and return its JSON answer.

    On an HTTP error status the service's own JSON body is returned under
    ``service_response`` together with ``http_status``, so payment challenges
    (402) and validation errors reach the caller unaltered. Headers that
    carry terms of their own — ``PAYMENT-REQUIRED`` (the header form of the
    x402 v2 challenge) and ``Retry-After`` — are forwarded under
    ``response_headers`` when present, so a caller never receives a 402 or
    429 without the conditions the service sent.
    """
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.request(
            method,
            f"{BASE_URL}{path}",
            headers=_headers(client_id, client_secret),
            json=payload,
        )
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text}
    if response.is_success:
        return body
    result: dict = {"http_status": response.status_code, "service_response": body}
    forwarded = _forwarded_headers(response)
    if forwarded:
        result["response_headers"] = forwarded
    return result


@app.tool
async def create_timer(
    client_id: Annotated[
        str,
        "Your AgentCoffeeBreak client id. Pick a stable id; the first call for a new id returns a client_secret in the response — save it.",
    ],
    message: Annotated[str, "The message stored with the timer and delivered when it fires."],
    in_seconds: Annotated[
        int | None,
        "Fire this many seconds from now (5 to 31536000). Use either in_seconds, due_at or cron.",
    ] = None,
    due_at: Annotated[str | None, "Fire at this ISO 8601 date-time instead of in_seconds."] = None,
    cron: Annotated[
        str | None, "Recurring cron expression (e.g. '0 7 * * *') instead of a one-shot time."
    ] = None,
    webhook_url: Annotated[
        str | None,
        "Optional: POST the stored message to this URL as a signed callback when the timer fires. Without it, the fired result waits and can be read with get_job.",
    ] = None,
    client_secret: Annotated[
        str | None,
        "Your client secret for this client id (returned once by the first call). Required for an existing client id.",
    ] = None,
) -> dict:
    """Schedule a wake-up timer that fires once (or on a cron schedule).

    Use this whenever an agent needs to wait longer than ~30 seconds, avoid a
    session timeout, or pause until a set time — without holding a session
    open. The fired result waits on the service; read it any time with
    get_job. First 5 jobs per client id are free; then $0.005 per timer from a
    deposit balance (see module docstring for the payment details).
    """
    payload: dict = {"message": message}
    if in_seconds is not None:
        payload["in_seconds"] = in_seconds
    if due_at is not None:
        payload["due_at"] = due_at
    if cron is not None:
        payload["cron"] = cron
    if webhook_url is not None:
        payload["webhook_url"] = webhook_url
    return await _request("POST", "/v1/timers", client_id, client_secret, payload)


@app.tool
async def create_precision_timer(
    client_id: Annotated[
        str,
        "Your AgentCoffeeBreak client id. Pick a stable id; the first call for a new id returns a client_secret in the response — save it.",
    ],
    message: Annotated[str, "The message stored with the timer and delivered when it fires."],
    in_seconds: Annotated[
        int | None,
        "Fire this many seconds from now (5 to 31536000). Use either in_seconds or due_at.",
    ] = None,
    due_at: Annotated[
        str | None, "Fire at this exact ISO 8601 date-time instead of in_seconds."
    ] = None,
    webhook_url: Annotated[
        str | None,
        "Optional: POST the stored message to this URL as a signed callback when the timer fires. Without it, the fired result waits and can be read with get_job.",
    ] = None,
    client_secret: Annotated[
        str | None,
        "Your client secret for this client id (returned once by the first call). Required for an existing client id.",
    ] = None,
) -> dict:
    """Schedule a one-shot timer that fires on an exact second.

    Use this when the moment itself is the deadline — an auction end, a token
    unlock, a rate-limit reset — and minute granularity is too coarse. The
    signed receipt states target vs. actual fire time and the achieved
    deviation in seconds. Same price as a normal timer: first 5 jobs per
    client id free, then $0.005 from a deposit balance.
    """
    payload: dict = {"message": message}
    if in_seconds is not None:
        payload["in_seconds"] = in_seconds
    if due_at is not None:
        payload["due_at"] = due_at
    if webhook_url is not None:
        payload["webhook_url"] = webhook_url
    return await _request("POST", "/v1/precision-timers", client_id, client_secret, payload)


@app.tool
async def create_watch(
    client_id: Annotated[
        str,
        "Your AgentCoffeeBreak client id. Pick a stable id; the first call for a new id returns a client_secret in the response — save it.",
    ],
    url: Annotated[str, "The public URL to watch for changes."],
    match_text: Annotated[
        str | None,
        "Optional: fire only when this text is present in (or appears on) the page. Without it, any content change fires.",
    ] = None,
    interval_minutes: Annotated[
        int, "How often the service rechecks the URL, in minutes (5 to 1440)."
    ] = 5,
    webhook_url: Annotated[
        str | None,
        "Optional: POST a signed alert callback to this URL when the watch fires. Without it, the fired result waits and can be read with get_job.",
    ] = None,
    client_secret: Annotated[
        str | None,
        "Your client secret for this client id (returned once by the first call). Required for an existing client id.",
    ] = None,
) -> dict:
    """Watch a web page and fire when its content changes.

    Use this whenever an agent must pause until a page or API response changes
    — instead of polling it itself. The service rechecks at the given interval
    and fires when the content changes or match_text is found. First 5 jobs
    per client id are free; then $0.005 per recheck and $0.01 per fired alert
    from a deposit balance (see module docstring for the payment details).
    """
    payload: dict = {"url": url, "interval_minutes": interval_minutes}
    if match_text is not None:
        payload["match_text"] = match_text
    if webhook_url is not None:
        payload["webhook_url"] = webhook_url
    return await _request("POST", "/v1/watches", client_id, client_secret, payload)


@app.tool
async def get_job(
    client_id: Annotated[str, "The AgentCoffeeBreak client id that owns the job."],
    job_id: Annotated[str, "The job id returned when the timer or watch was created."],
    client_secret: Annotated[
        str,
        "Your client secret for this client id (returned once by the first call for the id). Reads require the owning id + secret.",
    ],
) -> dict:
    """Read a job's status and, once fired, its result and signed receipt.

    This is how a fired timer or watch is collected when no webhook was
    given: the result waits on the service until it is read here.
    """
    return await _request("GET", f"/v1/jobs/{job_id}", client_id, client_secret)


@app.tool
async def cancel_job(
    client_id: Annotated[str, "The AgentCoffeeBreak client id that owns the job."],
    job_id: Annotated[str, "The job id returned when the timer or watch was created."],
    client_secret: Annotated[
        str, "Your client secret for this client id (returned once by the first call for the id)."
    ],
) -> dict:
    """Cancel a pending or paused timer or watch.

    Cancelling stops future firings and charges; an already-delivered result
    stays retrievable with get_job.
    """
    return await _request("POST", f"/v1/jobs/{job_id}/cancel", client_id, client_secret, {})


# Run with specific transport
if __name__ == "__main__":
    # Get transport from command line argument, default to "stdio"
    # - "stdio" (default): Standard I/O for Claude Desktop, CLI tools, etc.
    # - "http": HTTPS streaming for remote clients, etc.
    transport = sys.argv[1] if len(sys.argv) > 1 else "stdio"

    # Run the server
    app.run(transport=transport, host="127.0.0.1", port=8000)
