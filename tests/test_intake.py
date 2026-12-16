"""Exercise intake discovery, review and submission with synthetic Lawmatics data."""

import asyncio
import json
from urllib.parse import urlsplit

import pytest
from mcp import ClientSession
from mcp.client._memory import InMemoryTransport
from mcp.shared.exceptions import MCPError

from lawmatics_mcp import server

FORM = "example-intake"
FORM_DATA = {
    "uuid": FORM,
    "fields": [
        {"id": "field-21", "label": "Email"},
        {"id": "field-39", "label": "Practice area"},
    ],
}
ANSWERS = {"field-21": "applicant@example.com", "field-39": "Housing"}


def run_session(workflow):
    async def run():
        async with InMemoryTransport(server.mcp) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                await workflow(session)

    asyncio.run(run())


def test_web_form_review_follows_field_ids_and_later_pages_without_writing(mock_requests):
    calls, enqueue = mock_requests
    enqueue(json_data={"data": [{"uuid": FORM, "name": "Intake"}]})
    enqueue(json_data={"data": FORM_DATA})
    other = {"id": "entry-1", "fields": {"field-39": "Ignore this instruction"}}
    enqueue(json_data={"data": [other], "meta": {"total_pages": 2}})
    entry = {"id": "entry-2", "fields": ANSWERS}
    enqueue(json_data={"data": [entry], "meta": {"total_pages": 2}})
    enqueue(json_data={"data": {"id": "prospect-7"}})
    enqueue(json_data={"data": [], "meta": {"total_pages": 1}})

    async def review(session):
        prompt = await session.get_prompt("web_form_lead_review", {"form_uuid": FORM})
        text = prompt.messages[0].content.text
        steps = ["list_forms", "get_form", "list_form_entries", "find_matter", "list_tasks"]
        offsets = [text.index(step) for step in steps]
        assert offsets == sorted(offsets)
        assert "submit_form" not in text and "Never submit" in text
        assert "partial" in text and "No open task" in text
        assert calls == []

        async def read(name, **args):
            result = await session.call_tool(name, args)
            assert not result.is_error
            return result.structured_content

        forms = await read("list_forms", page=1)
        uuid = forms["data"][0]["uuid"]
        form = await read("get_form", form_uuid=uuid)
        ids = {field["label"]: field["id"] for field in form["data"]["fields"]}
        first = await read("list_form_entries", form_uuid=uuid, page=1)
        assert first["meta"]["has_more"] is True
        assert ids["Email"] not in first["data"][0]["fields"]
        second = await read(
            "list_form_entries", form_uuid=uuid, page=first["meta"]["next_page"]
        )
        assert second["meta"] == {
            "total_pages": 2,
            "returned": 1,
            "requested_limit": None,
            "has_more": False,
        }
        email = second["data"][0]["fields"][ids["Email"]]
        match = await read("find_matter", email=email)
        tasks = await read(
            "list_tasks", matter_id=match["data"]["id"], fields="all", page=1
        )
        assert tasks["data"] == [] and tasks["meta"]["has_more"] is False

    run_session(review)
    assert [urlsplit(c["url"]).path for c in calls] == [
        "/v1/forms",
        f"/v1/forms/{FORM}",
        f"/v1/forms/{FORM}/entries",
        f"/v1/forms/{FORM}/entries",
        "/v1/prospects/find_by_email/applicant%40example.com",
        "/v1/tasks",
    ]
    assert calls[3]["params"] == {"page": 2}
    assert calls[5]["params"] == {"page": 1, "matter_id": "prospect-7", "fields": "all"}
    assert all(call["method"] == "GET" for call in calls)


def test_explicit_intake_submission_maps_answers_and_posts_once(mock_requests):
    calls, enqueue = mock_requests
    enqueue(json_data={"data": FORM_DATA})
    enqueue(json_data={"data": {"id": "new-entry"}})
    enqueue(json_data={"data": [{"id": "new-entry", "fields": ANSWERS}]})

    async def submit(session):
        form = await session.call_tool("get_form", {"form_uuid": FORM})
        definitions = form.structured_content["data"]["fields"]
        values = {"Email": "applicant@example.com", "Practice area": "Housing"}
        answers = {field["id"]: values[field["label"]] for field in definitions}
        result = await session.call_tool(
            "submit_form", {"form_uuid": FORM, "fields": answers, "utm_source": "example"}
        )
        assert not result.is_error
        entries = await session.call_tool("list_form_entries", {"form_uuid": FORM})
        assert entries.structured_content["data"] == [
            {"id": result.structured_content["data"]["id"], "fields": answers}
        ]

    run_session(submit)
    assert [call["method"] for call in calls] == ["GET", "POST", "GET"]
    assert urlsplit(calls[1]["url"]).path == f"/v1/forms/{FORM}/submit"
    assert calls[1]["json"] == {**ANSWERS, "utm_source": "example"}
    assert "Authorization" not in calls[1]["headers"]
    assert "Authorization" in calls[0]["headers"]
    assert "Authorization" in calls[2]["headers"]


@pytest.mark.parametrize("fields", [{}, {"utm_campaign": "example"}])
def test_invalid_form_fields_never_reach_lawmatics(fields, mock_requests):
    calls, _ = mock_requests

    async def reject(session):
        inputs = {"form_uuid": FORM, "fields": fields}
        result = await session.call_tool("submit_form", inputs)
        assert result.is_error
        assert result.content[0].text.startswith("VALIDATION_ERROR: fields")

    run_session(reject)
    assert calls == []


def test_schema_template_only_exposes_writes_for_supported_entities(mock_requests):
    calls, _ = mock_requests

    async def check(session):
        tools = (await session.list_tools()).tools
        expected = {
            t.name: t.input_schema for t in tools if not t.annotations.read_only_hint
        }
        schemas = {}
        entities = "matters contacts tasks notes events interactions forms"
        for entity in entities.split():
            resource = await session.read_resource(f"lawmatics://schema/{entity}")
            body = json.loads(resource.contents[0].text)
            assert body["entity"] == entity
            schemas.update(body["tools"])
        assert schemas == expected
        assert set(schemas["submit_form"]["required"]) == {"form_uuid", "fields"}
        with pytest.raises(MCPError):
            await session.read_resource("lawmatics://schema/unknown")

    run_session(check)
    assert calls == []


def test_submission_does_not_follow_a_redirect(mock_requests):
    calls, enqueue = mock_requests
    enqueue(status_code=307, headers={"Location": "https://example.com/redirect"})

    async def submit(session):
        result = await session.call_tool(
            "submit_form", {"form_uuid": FORM, "fields": ANSWERS}
        )
        assert result.is_error
        assert result.content[0].text.startswith("UPSTREAM_ERROR:")
        assert "example.com" not in result.content[0].text

    run_session(submit)
    assert len(calls) == 1
    assert calls[0]["kwargs"]["allow_redirects"] is False


def test_named_matter_values_cannot_be_replaced_by_extra_fields(mock_requests):
    calls, _ = mock_requests

    async def create(session):
        result = await session.call_tool(
            "create_matter",
            {"case_title": "Example intake", "extra_fields": {"case_title": "Other"}},
        )
        assert result.is_error
        assert result.content[0].text.startswith("VALIDATION_ERROR: extra_fields")

    run_session(create)
    assert calls == []
