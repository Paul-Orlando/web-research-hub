import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from agents import openrouter
from agents.openrouter import OpenRouterError, chat, warn_if_model_unavailable
from agents.planner import run_planner
from models.schemas import DepthMode
from tests.conftest import OPENROUTER_URL, openrouter_reply

MODELS_URL = "https://openrouter.ai/api/v1/models"
RETIRED = "google/gemini-2.5-flash is no longer available on OpenRouter: no provider serves this model anymore."


def not_found_reply() -> httpx.Response:
    return httpx.Response(404, json={"error": {"message": RETIRED, "code": 404}})


async def test_non_2xx_raises_with_openrouter_message_and_logs_it(respx_mock, caplog):
    respx_mock.post(OPENROUTER_URL).mock(return_value=not_found_reply())

    with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
        with pytest.raises(OpenRouterError) as info:
            await chat({"messages": []}, timeout=5)

    assert str(info.value) == f"The AI service rejected the request: {RETIRED}"
    assert info.value.status_code == 404
    assert RETIRED in caplog.text
    assert "test-openrouter-key" not in caplog.text
    assert "Bearer" not in caplog.text


async def test_non_json_error_body_falls_back_to_status(respx_mock):
    respx_mock.post(OPENROUTER_URL).mock(return_value=httpx.Response(502, text="<html>Bad gateway</html>"))

    with pytest.raises(OpenRouterError, match=r"rejected the request: HTTP 502$"):
        await chat({"messages": []}, timeout=5)


async def test_error_in_200_body_raises(respx_mock):
    respx_mock.post(OPENROUTER_URL).mock(
        return_value=httpx.Response(200, json={"error": {"message": "Provider returned error", "code": 502}})
    )

    with pytest.raises(OpenRouterError, match="Provider returned error"):
        await chat({"messages": []}, timeout=5)


async def test_model_comes_from_env_with_default(respx_mock, monkeypatch):
    route = respx_mock.post(OPENROUTER_URL).mock(return_value=openrouter_reply("ok"))

    await chat({"messages": []}, timeout=5)
    assert json.loads(route.calls.last.request.content)["model"] == "test/model"

    monkeypatch.delenv("OPENROUTER_MODEL")
    await chat({"messages": []}, timeout=5)
    assert json.loads(route.calls.last.request.content)["model"] == openrouter.DEFAULT_MODEL


def test_research_shows_rejection_message_to_user(respx_mock):
    respx_mock.post(OPENROUTER_URL).mock(return_value=not_found_reply())

    response = TestClient(main.app).post(
        "/research", json={"query": "AI chips", "depth_mode": "quick", "session_id": "s"}
    )

    assert f'"message": "The AI service rejected the request: {RETIRED}"' in response.text
    assert "test-openrouter-key" not in response.text


async def test_planner_propagates_openrouter_error(respx_mock):
    respx_mock.post(OPENROUTER_URL).mock(return_value=not_found_reply())

    with pytest.raises(OpenRouterError):
        await run_planner("q", DepthMode.quick, [])


async def test_startup_warns_when_model_not_listed(respx_mock, caplog):
    respx_mock.get(MODELS_URL).mock(return_value=httpx.Response(200, json={"data": [{"id": "other/model"}]}))

    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        await warn_if_model_unavailable()

    assert "'test/model' is not in OpenRouter's model list" in caplog.text


async def test_startup_silent_when_model_listed(respx_mock, caplog):
    respx_mock.get(MODELS_URL).mock(return_value=httpx.Response(200, json={"data": [{"id": "test/model"}]}))

    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        await warn_if_model_unavailable()

    assert caplog.text == ""


async def test_startup_check_survives_network_failure(respx_mock, caplog):
    respx_mock.get(MODELS_URL).mock(side_effect=httpx.ConnectError("down"))

    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        await warn_if_model_unavailable()

    assert "Could not check OpenRouter model list" in caplog.text
