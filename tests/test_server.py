from __future__ import annotations

import asyncio
import json
from typing import Any, cast
from unittest.mock import Mock

import pytest
import requests
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolRequestParams, ReadResourceRequestParams
from test_gold_standard_contract import citations

from lawmatics_mcp import server


def test_server_imports_and_registers_all_36_tools():
    tools = asyncio.run(server.mcp.list_tools())
    tool_names = {tool.name for tool in tools}

    assert len(tool_names) == 36
    assert tool_names == {
        "get_current_user",
        "list_users",
        "get_user",
        "list_matters",
        "get_matter",
        "create_matter",
        "update_matter",
        "find_matter",
        "list_contacts",
        "get_contact",
        "create_contact",
        "update_contact",
        "list_tasks",
        "get_task",
        "create_task",
        "update_task",
        "complete_task",
        "list_task_statuses",
        "list_notes",
        "get_note",
        "create_note",
        "update_note",
        "list_events",
        "get_event",
        "create_event",
        "update_event",
        "list_custom_fields",
        "get_custom_field",
        "list_interactions",
        "create_interaction",
        "list_custom_emails",
        "get_custom_email",
        "list_forms",
        "get_form",
        "list_form_entries",
        "submit_form",
    }


def test_server_registers_expected_resources_and_prompts():
    resources = asyncio.run(server.mcp.list_resources())
    prompts = asyncio.run(server.mcp.list_prompts())

    assert {(str(resource.uri), resource.mime_type) for resource in resources} == {
        ("lawmatics://users", "application/json"),
        ("lawmatics://custom-fields", "application/json"),
        ("lawmatics://security-notes", "text/markdown"),
        ("lawmatics://capabilities", "application/json"),
        ("lawmatics://guide/workflows", "text/markdown"),
        ("lawmatics://reference/safety", "text/markdown"),
    }
    assert {prompt.name for prompt in prompts} == {
        "triage_new_leads",
        "review_pipeline_health",
        "sweep_stale_follow_ups",
        "web_form_lead_review",
        "duplicate_prospect_check",
    }


def _call_tool(name: str, arguments: dict | None = None):
    return asyncio.run(
        server.mcp._handle_call_tool(
            cast(Any, None), CallToolRequestParams(name=name, arguments=arguments or {})
        )
    )


@pytest.mark.parametrize(
    ("status", "headers", "payload", "expected"),
    [
        (
            401,
            {},
            {},
            "AUTH_FAILED: Lawmatics authentication was rejected or expired. Reauthorize with lawmatics-mcp-setup.",
        ),
        (
            403,
            {},
            {},
            "PERMISSION_DENIED: Lawmatics denied access. Check account permissions or reauthorize with lawmatics-mcp-setup.",
        ),
        (
            429,
            {"Retry-After": "60"},
            {},
            "RATE_LIMITED: Lawmatics rate limit reached without automatic retries. Retry after 60 seconds.",
        ),
        (
            429,
            {"Retry-After": "999999"},
            {},
            "RATE_LIMITED: Lawmatics rate limit reached without automatic retries. Retry after 999999 seconds.",
        ),
        (
            429,
            {"Retry-After": "1; https://attacker.invalid/token"},
            {},
            "RATE_LIMITED: Lawmatics rate limit reached without automatic retries. Retry later.",
        ),
        (
            404,
            {},
            {"error": "not_found"},
            "NOT_FOUND: No Lawmatics record found for get_current_user. Check the record ID.",
        ),
        (
            422,
            {},
            {"error": "customer person@example.test Bearer secret-token"},
            "VALIDATION_ERROR: Lawmatics reported HTTP 422 (request could not be processed). Check the submitted fields against the schema.",
        ),
    ],
)
def test_http_failures_are_sanitized_in_actual_tool_result(
    status, headers, payload, expected, mock_requests
):
    _calls, enqueue = mock_requests
    enqueue(status_code=status, headers=headers, json_data=payload)

    result = _call_tool("get_current_user")

    text = result.content[0].text
    assert result.is_error is True
    assert text == expected
    assert "person@example.test" not in text
    assert "secret-token" not in text
    assert "attacker.invalid" not in text
    assert "Retry-After:" not in text


def test_missing_credentials_returns_setup_guidance(monkeypatch):
    monkeypatch.delenv("LAWMATICS_ACCESS_TOKEN", raising=False)

    result = _call_tool("get_current_user")

    assert result.is_error is True
    assert result.content[0].text == (
        "AUTH_FAILED: Lawmatics credentials are missing. Run lawmatics-mcp-setup or set LAWMATICS_ACCESS_TOKEN."
    )
    assert "private detail" not in result.content[0].text


def test_client_validation_is_actionable_and_argument_values_are_hidden(mock_requests):
    _calls, _enqueue = mock_requests
    result = _call_tool("list_users", {"sort_order": "person@example.test"})

    assert result.is_error is True
    assert (
        result.content[0].text
        == "VALIDATION_ERROR: 'sort_order' must be one of '', 'asc', 'desc'. Check the tool's documented arguments."
    )
    assert "person@example.test" not in result.content[0].text


def test_pydantic_validation_does_not_echo_input_or_unknown_argument_names():
    sentinel = "PII-SENTINEL-person@example.test"
    result = _call_tool("list_users", {"page": sentinel, "attacker-key": sentinel})
    text = result.content[0].text

    assert result.is_error is True
    assert text == "VALIDATION_ERROR: 'page' must be integer >= 1. Check the tool's documented arguments."
    assert sentinel not in text
    assert "attacker-key" not in text


def test_unknown_exception_result_and_logs_are_masked(monkeypatch, caplog):
    sentinel = "UNKNOWN-EXCEPTION-secret-token-person@example.test"

    def crash():
        raise RuntimeError(sentinel)

    monkeypatch.setattr(server, "_client", crash)
    result = _call_tool("get_current_user")

    assert result.is_error is True
    assert result.content[0].text == "Error executing tool get_current_user"
    assert sentinel not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    ("resource", "client_method", "expected_call", "payload"),
    [
        (
            server.users_resource,
            "list_users",
            {"page": 1, "fields": "all"},
            {"data": [{"id": "user-1", "name": "Intake Owner"}]},
        ),
        (
            server.custom_fields_resource,
            "list_custom_fields",
            {"fields": "all", "page": 1},
            {"data": [{"id": "field-1", "name": "Practice Area"}]},
        ),
    ],
)
def test_json_resources_call_the_client_and_return_valid_json(
    monkeypatch, resource, client_method, expected_call, payload
):
    client = Mock()
    getattr(client, client_method).return_value = payload
    monkeypatch.setattr(server, "_client", Mock(return_value=client))

    assert json.loads(resource()) == payload
    getattr(client, client_method).assert_called_once_with(**expected_call)


@pytest.mark.parametrize(
    "uri, label",
    [("lawmatics://users", "users"), ("lawmatics://custom-fields", "custom fields")],
)
def test_resource_failure_is_a_safe_protocol_error(monkeypatch, caplog, uri, label):
    sentinel = "RESOURCE-SECRET https://evil.test/token"

    def fail():
        raise RuntimeError(sentinel)

    monkeypatch.setattr(server, "_client", fail)
    with pytest.raises(MCPError) as error:
        asyncio.run(
            server.mcp._handle_read_resource(
                cast(Any, None), ReadResourceRequestParams(uri=uri)
            )
        )
    assert (
        str(error.value)
        == f"UPSTREAM_ERROR: Unable to read Lawmatics {label}. Check the connection and authorization."
    )
    assert sentinel not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    ("prompt", "kwargs"),
    [
        (server.triage_new_leads, {}),
        (server.review_pipeline_health, {"days_stale": 21}),
        (server.sweep_stale_follow_ups, {"days_stale": 10}),
        (server.web_form_lead_review, {"form_uuid": "example-form"}),
        (server.duplicate_prospect_check, {"phone": "202-555-0101"}),
    ],
)
def test_prompts_reference_registered_tools_and_bind_required_arguments(prompt, kwargs):
    tools = asyncio.run(server.mcp.list_tools())
    schemas = {tool.name: tool.input_schema for tool in tools}
    text = prompt(**kwargs)
    assert text.strip()
    assert citations(text, schemas, kwargs, prompt.__name__)


@pytest.mark.parametrize(
    ("example", "missing"),
    [
        ("get_form()", "form_uuid"),
        ("list_form_entries(page=1)", "form_uuid"),
        ("submit_form(form_uuid=<form UUID>)", "fields"),
        ("create_task(taskable_id=<prospect ID>)", "name"),
    ],
)
def test_incomplete_workflow_calls_are_rejected(example, missing):
    tools = asyncio.run(server.mcp.list_tools())
    schemas = {tool.name: tool.input_schema for tool in tools}
    with pytest.raises(AssertionError, match=f"missing {missing}"):
        citations(example, schemas, (), "workflow")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"code": "validation_error", "message": "private@example.test"},
            "VALIDATION_ERROR: Lawmatics reported HTTP 422 (request parameters were invalid). Check the submitted fields against the schema.",
        ),
        (
            {"error": {"code": "conflict"}},
            "VALIDATION_ERROR: Lawmatics reported HTTP 422 (the request conflicts with the current record). Check the submitted fields against the schema.",
        ),
        (
            {"code": ["private@example.test"], "error": {"code": {"secret": "value"}}},
            "VALIDATION_ERROR: Lawmatics reported HTTP 422 (request could not be processed). Check the submitted fields against the schema.",
        ),
    ],
)
def test_http_reason_allowlist_and_malformed_codes(mock_requests, body, expected):
    _calls, enqueue = mock_requests
    enqueue(status_code=422, json_data=body)
    result = _call_tool("get_current_user")
    assert result.is_error is True
    assert result.content[0].text == expected


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [
        (
            requests.Timeout,
            "TIMEOUT: Lawmatics request timed out. Retry the read when the service is available.",
        ),
        (
            requests.ConnectionError,
            "UPSTREAM_ERROR: Could not connect to Lawmatics. Check connectivity, then retry the read.",
        ),
        (ValueError, "Error executing tool get_current_user"),
    ],
)
def test_transport_failure_and_unknown_valueerror(
    monkeypatch, caplog, error_type, expected
):
    def fail(*_args, **_kwargs):
        raise error_type("private@example.test token=private")

    monkeypatch.setattr(requests.Session, "request", fail)
    result = _call_tool("get_current_user")
    assert result.is_error is True
    assert result.content[0].text == expected
    assert "private@example.test" not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [
        (
            requests.Timeout,
            "TIMEOUT: Lawmatics request timed out. The outcome is unknown. Check whether the change completed before retrying.",
        ),
        (
            requests.ConnectionError,
            "UPSTREAM_ERROR: Could not connect to Lawmatics. The outcome is unknown. Check whether the change completed before retrying.",
        ),
    ],
)
def test_write_transport_failures_warn_that_outcome_is_unknown(
    monkeypatch, error_type, expected
):
    def fail(*_args, **_kwargs):
        raise error_type("private URL https://evil.test/?token=sentinel")

    monkeypatch.setattr(requests.Session, "request", fail)
    result = _call_tool(
        "create_note",
        {"name": "x", "body": "y", "notable_type": "Prospect", "notable_id": "1"},
    )
    assert result.is_error is True
    assert result.content[0].text == expected
    assert "evil.test" not in result.content[0].text


def test_sdk_validation_error_does_not_echo_hostile_value():
    sentinel = "SCHEMA-SECRET https://evil.test/?key=abc"
    result = _call_tool("list_users", {"page": sentinel})
    assert result.is_error is True
    assert result.content[0].text == "VALIDATION_ERROR: 'page' must be integer >= 1. Check the tool's documented arguments."
    assert sentinel not in result.content[0].text


def test_unexpected_tool_error_with_known_nested_cause_stays_masked(monkeypatch):
    sentinel = "NESTED-SECRET"

    def crash():
        try:
            raise requests.Timeout("secret")
        except requests.Timeout as cause:
            raise RuntimeError(sentinel) from cause

    monkeypatch.setattr(server, "_client", crash)
    result = _call_tool("get_current_user")
    assert result.is_error is True
    assert result.content[0].text == "Error executing tool get_current_user"
    assert sentinel not in result.content[0].text


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"estimated_value_cents": "private@example.test"},
            "VALIDATION_ERROR: 'estimated_value_cents' must be integer or null. Check the tool's documented arguments.",
        ),
        (
            {"extra_fields": "private@example.test"},
            "VALIDATION_ERROR: 'extra_fields' must be object or null. Check the tool's documented arguments.",
        ),
    ],
)
def test_optional_argument_shapes(arguments, expected):
    result = _call_tool("create_matter", arguments)
    assert result.is_error is True
    assert result.content[0].text == expected
