"""Web Push fixtures shared by the registration and delivery scenarios."""

import base64
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from tests.integration.test_api import PASSWORD
from tests.integration.test_push_registration import public_key

PATH = "notifications/web"
ORDINARY = {"message": True, "membership": True, "security": True, "incoming_call": False}
CALLS_ONLY = {"message": False, "membership": False, "security": False, "incoming_call": True}


@asynccontextmanager
async def browser(app: FastAPI, login: str = "private_admin") -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "web",
            "Origin": "https://chat.test",
            "X-CSRF-Protection": "1",
        },
    ) as web:
        response = await web.post("sessions", json={"login": login, "password": PASSWORD})
        web.headers["X-Session-Id"] = response.raise_for_status().json()["session_id"]
        yield web


def registration(
    endpoint: str = "https://fcm.googleapis.com/fcm/send/browser",
    mode: str = "hidden",
    key_id: str = "current",
) -> dict[str, Any]:
    return {
        "subscription": {
            "endpoint": endpoint,
            "keys": {
                "p256dh": base64.urlsafe_b64encode(public_key()).decode().rstrip("="),
                "auth": base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("="),
            },
        },
        "key_id": key_id,
        "mode": mode,
    }


async def bind(
    web: httpx.AsyncClient, body: dict[str, Any], revision: str = "initial"
) -> dict[str, Any]:
    response = await web.put(PATH, json=body, headers={"X-Binding-Revision": revision})
    return response.raise_for_status().json()
