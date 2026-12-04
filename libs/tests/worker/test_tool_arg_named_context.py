"""A tool argument named ``context`` reaches the tool through /worker/tools/invoke."""

import secrets
from typing import Annotated

import jwt
from arcade_serve.fastapi.worker import FastAPIWorker
from arcade_tdk import tool
from fastapi import FastAPI
from fastapi.testclient import TestClient


@tool
def answer(
    question: Annotated[str, "The question"],
    context: Annotated[str, "Background text for the question"] = "",
) -> Annotated[str, "The question and its background"]:
    """Answer a question from background text."""
    return f"{question}|{context}"


def test_worker_invoke_passes_tool_argument_named_context():
    app = FastAPI()
    worker = FastAPIWorker(app=app, secret=secrets.token_urlsafe(32))
    worker.register_tool(answer, toolkit_name="Kit")
    token = jwt.encode({"aud": "worker", "ver": "1"}, worker.secret, algorithm="HS256")

    with TestClient(app) as client:
        response = client.post(
            "/worker/tools/invoke",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "execution_id": "ctx",
                "tool": {"toolkit": "Kit", "name": "Answer"},
                "inputs": {"question": "q", "context": "c"},
                "context": {"user_id": "alice"},
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body
    assert body["output"]["value"] == "q|c"
