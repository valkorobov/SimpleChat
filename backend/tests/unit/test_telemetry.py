import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from simplechat.bootstrap.observability import HttpTelemetry
from simplechat.shared import telemetry


@pytest.fixture
def spans(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    yield exporter
    provider.shutdown()


async def test_public_trace_ignores_client_parent_and_never_records_input_or_exception(spans):
    app = FastAPI()
    app.add_middleware(HttpTelemetry)

    @app.get("/v1/example/{secret}")
    async def fail(secret: str):
        raise ValueError(f"Untrusted {secret}")

    external = "aa" * 16
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as api:
        response = await api.get(
            "/v1/example/private-value?token=sensitive",
            headers={
                "Authorization": "Bearer private-token",
                "traceparent": f"00-{external}-{'bb' * 8}-01",
            },
        )
    assert response.status_code == 500
    [span] = spans.get_finished_spans()
    assert span.name == "GET /v1/example/{secret}"
    assert span.context.trace_id != int(external, 16)
    assert span.status.status_code.name == "ERROR"
    assert not span.events
    rendered = span.to_json()
    assert not any(
        s in rendered for s in ("private-value", "sensitive", "private-token", "Untrusted")
    )


def test_linked_delivery_keeps_publisher_context(spans):
    with telemetry.span("publish"):
        source = telemetry.parent()
    with telemetry.span("receive", source=source, linked=True):
        assert set(telemetry.headers()) == {"traceparent"}
    assert telemetry.parent() is None
    publish, receive = spans.get_finished_spans()
    assert publish.context.trace_id == receive.context.trace_id
    assert receive.links[0].context.span_id == publish.context.span_id


def test_invalid_context_cannot_inject_attributes(spans):
    with telemetry.span("receive", source="not-a-traceparent", linked=True):
        assert telemetry.headers().keys() == {"traceparent"}
    [span] = spans.get_finished_spans()
    assert not span.links
    assert "not-a-traceparent" not in json.loads(span.to_json())["name"]
