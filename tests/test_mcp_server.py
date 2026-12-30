"""The uipath-dev MCP server, driven end to end by an in-process mcp client.

HTTP and WebSocket calls to the dev server are faked, so these tests cover
tool registration, Context injection, progress and log notifications, and
result serialization without a running dev server.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from mcp import Client

import uipath.dev.mcp as server

TOOLS = {
    "list_entrypoints",
    "get_entrypoint_schema",
    "run_entrypoint",
    "get_run_status",
    "list_eval_sets",
    "get_eval_set",
    "run_eval_set",
    "list_eval_runs",
    "get_eval_run",
}


def _own_loop(test: Callable[..., Awaitable[None]]) -> Callable[..., None]:
    """Run an async test on a fresh event loop in a worker thread.

    The Playwright e2e tests leave an event loop running on the main thread,
    so pytest-asyncio can't start one there for tests collected after them.
    """

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, test(*args, **kwargs)).result()  # type: ignore[arg-type]

    return run


class _FakeWebSocket:
    def __init__(self, messages: Iterable[dict[str, Any]]) -> None:
        self._messages = [json.dumps(m) for m in messages]
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def __aiter__(self) -> AsyncIterator[str]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[str]:
        for raw in self._messages:
            yield raw


@pytest.fixture
def dev_server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake the dev server's REST API and WebSocket; return what the tools sent."""
    state: dict[str, Any] = {
        "routes": {},
        "requests": [],
        "ws": None,
        "ws_messages": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        state["requests"].append((request.method, request.url.path, body))
        key = (request.method, request.url.path)
        if key not in state["routes"]:
            return httpx.Response(404, json={"detail": f"no fake for {key}"})
        return httpx.Response(200, json=state["routes"][key])

    monkeypatch.setattr(server, "_token", lambda: "test-token")
    monkeypatch.setattr(
        server,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    @asynccontextmanager
    async def connect(url: str) -> AsyncIterator[_FakeWebSocket]:
        state["ws_url"] = url
        state["ws"] = _FakeWebSocket(state["ws_messages"])
        yield state["ws"]

    monkeypatch.setattr("websockets.connect", connect)
    return state


def _payload(result: Any) -> Any:
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@_own_loop
async def test_registers_every_tool_and_hides_the_injected_context() -> None:
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(tools) == TOOLS
    assert set(tools["run_entrypoint"].input_schema["properties"]) == {
        "entrypoint",
        "input_data",
    }
    assert tools["run_entrypoint"].input_schema["required"] == ["entrypoint"]
    assert set(tools["run_eval_set"].input_schema["properties"]) == {"eval_set_id"}


@_own_loop
async def test_run_entrypoint_streams_progress_and_returns_the_run(
    dev_server: dict[str, Any],
) -> None:
    final = {"id": "run-1", "status": "completed", "output": {"greeting": "hi"}}
    dev_server["routes"] = {
        ("POST", "/api/mcp/events"): {},
        ("POST", "/api/runs"): {"id": "run-1"},
        ("GET", "/api/runs/run-1"): final,
    }
    dev_server["ws_messages"] = [
        {"type": "run.updated", "payload": {"id": "other", "status": "completed"}},
        {
            "type": "state",
            "payload": {"run_id": "run-1", "node_name": "a", "phase": "started"},
        },
        {
            "type": "log",
            "payload": {"run_id": "run-1", "level": "INFO", "message": "working"},
        },
        {"type": "run.updated", "payload": {"id": "run-1", "status": "running"}},
        {"type": "run.updated", "payload": {"id": "run-1", "status": "completed"}},
        {"type": "log", "payload": {"run_id": "run-1", "message": "after the end"}},
    ]
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(
        progress: float, total: float | None, message: str | None
    ) -> None:
        seen.append((progress, total, message))

    logs: list[tuple[str, Any]] = []

    async def on_log(params: Any) -> None:
        logs.append((params.level, params.data))

    async with Client(server.mcp, log_level="debug", logging_callback=on_log) as client:
        result = await client.call_tool(
            "run_entrypoint",
            {"entrypoint": "agent/greeting.py:main", "input_data": {"name": "x"}},
            progress_callback=on_progress,
        )

    assert _payload(result) == final
    assert seen == [
        (0, 1, "Run status: running"),
        (1, 1, "Run status: completed"),
    ]
    assert logs == [
        ("info", "Run run-1 created — streaming updates..."),
        ("info", "Node 'a' started"),
        ("info", "working"),
        ("info", "Run completed: run-1"),
    ]
    assert dev_server["ws"].sent == [
        {"type": "subscribe", "payload": {"run_id": "run-1"}}
    ]
    assert dev_server["ws_url"].endswith("/ws?token=test-token")
    assert (
        "POST",
        "/api/runs",
        {
            "entrypoint": "agent/greeting.py:main",
            "input_data": {"name": "x"},
            "mode": "run",
        },
    ) in dev_server["requests"]


@_own_loop
async def test_run_eval_set_streams_progress_and_returns_the_summary(
    dev_server: dict[str, Any],
) -> None:
    dev_server["routes"] = {
        ("POST", "/api/mcp/events"): {},
        ("POST", "/api/eval-sets/set-1/runs"): {"id": "eval-1"},
        ("GET", "/api/eval-runs/eval-1"): {
            "id": "eval-1",
            "status": "completed",
            "overall_score": 0.5,
            "evaluator_scores": {"exact": 0.5},
            "traces": ["dropped from the summary"],
            "results": [
                {
                    "name": "case 1",
                    "status": "completed",
                    "scores": {"exact": 1.0},
                    "justifications": {"exact": "match"},
                    "overall_score": 1.0,
                    "error": None,
                    "output": "dropped from the summary",
                },
                {
                    "name": "case 2",
                    "status": "failed",
                    "scores": {},
                    "justifications": {},
                    "overall_score": 0.0,
                    "error": "x" * 150,
                },
            ],
        },
    }
    dev_server["ws_messages"] = [
        {
            "type": "eval_run.progress",
            "payload": {
                "run_id": "eval-1",
                "completed": 1,
                "total": 2,
                "item_result": {
                    "name": "case 1",
                    "status": "completed",
                    "overall_score": 1.0,
                },
            },
        },
        {
            "type": "eval_run.progress",
            "payload": {"run_id": "eval-1", "completed": 2, "total": 2},
        },
        {
            "type": "eval_run.completed",
            "payload": {"run_id": "eval-1", "overall_score": 0.5},
        },
    ]
    seen: list[tuple[float, float | None]] = []

    async def on_progress(
        progress: float, total: float | None, message: str | None
    ) -> None:
        seen.append((progress, total))

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "run_eval_set", {"eval_set_id": "set-1"}, progress_callback=on_progress
        )

    summary = _payload(result)
    assert seen == [(1, 2), (2, 2)]
    assert summary["id"] == "eval-1"
    assert summary["overall_score"] == 0.5
    assert "traces" not in summary
    assert summary["results"][0] == {
        "name": "case 1",
        "status": "completed",
        "scores": {"exact": 1.0},
        "justifications": {"exact": "match"},
        "overall_score": 1.0,
        "error": None,
    }
    assert summary["results"][1]["error"] == "x" * 100 + "..."


@_own_loop
async def test_a_dev_server_error_comes_back_as_a_tool_error(
    dev_server: dict[str, Any],
) -> None:
    dev_server["routes"] = {("POST", "/api/mcp/events"): {}}

    async with Client(server.mcp) as client:
        result = await client.call_tool("list_entrypoints", {})

    assert result.is_error


@pytest.mark.parametrize(
    ("tool", "arguments", "create", "detail", "event"),
    [
        (
            "run_entrypoint",
            {"entrypoint": "agent/greeting.py:main"},
            "/api/runs",
            "/api/runs/id-1",
            {"type": "run.updated", "payload": {"id": "id-1", "status": "completed"}},
        ),
        (
            "run_eval_set",
            {"eval_set_id": "set-1"},
            "/api/eval-sets/set-1/runs",
            "/api/eval-runs/id-1",
            {"type": "eval_run.completed", "payload": {"run_id": "id-1"}},
        ),
    ],
)
def test_returns_when_the_run_finishes_before_create_responds(
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    create: str,
    detail: str,
    event: dict[str, Any],
) -> None:
    """The dev server only sends an event to clients connected at that moment."""
    connected: list[asyncio.Queue[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) == ("POST", create):
            for queue in connected:
                queue.put_nowait(json.dumps(event))
            return httpx.Response(200, json={"id": "id-1"})
        if (request.method, request.url.path) == ("GET", detail):
            return httpx.Response(200, json={"id": "id-1", "status": "completed"})
        return httpx.Response(200, json={})

    class LiveWebSocket(_FakeWebSocket):
        def __init__(self, queue: asyncio.Queue[str]) -> None:
            super().__init__([])
            self._queue = queue

        async def _iter(self) -> AsyncIterator[str]:
            while True:
                yield await self._queue.get()

    @asynccontextmanager
    async def connect(url: str) -> AsyncIterator[LiveWebSocket]:
        queue: asyncio.Queue[str] = asyncio.Queue()
        connected.append(queue)
        yield LiveWebSocket(queue)

    monkeypatch.setattr(server, "_token", lambda: "test-token")
    monkeypatch.setattr(
        server,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr("websockets.connect", connect)

    @_own_loop
    async def call() -> None:
        async with Client(server.mcp) as client:
            result = await asyncio.wait_for(client.call_tool(tool, arguments), 5)
        assert _payload(result)["status"] == "completed"

    call()
