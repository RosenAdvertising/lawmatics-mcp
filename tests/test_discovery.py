"""Keep public setup instructions and operation effects aligned with discovery."""

import ast
import asyncio
import json
import re
import shlex
from pathlib import Path

from lawmatics_mcp import __version__, server

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def table_rows(kind):
    body = README.split(f"<!-- BEGIN {kind} -->")[1].split(f"<!-- END {kind} -->")[0]
    return [
        [cell.strip() for cell in row.strip("|").split("|")]
        for row in body.strip().splitlines()[2:]
    ]


def test_readme_matches_discovery_and_effects():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    prompts = asyncio.run(server.mcp.list_prompts())
    resources = asyncio.run(server.mcp.list_resources())
    templates = asyncio.run(server.mcp.list_resource_templates())
    inventory = {}
    for group, access, names in table_rows("tools"):
        for name in re.findall(r"`([^`]+)`", names):
            assert name not in inventory
            assert server.tool_metadata(name)["group"] == group
            inventory[name] = access
    assert inventory.keys() == tools.keys()
    assert list(inventory.values()).count("Read") == 23
    assert list(inventory.values()).count("Write") == 13
    assert {row[0].strip("`") for row in table_rows("prompts")} == {
        prompt.name for prompt in prompts
    }
    uris = {str(r.uri) for r in resources} | {r.uri_template for r in templates}
    assert {row[0].strip("`") for row in table_rows("resources")} == uris
    assert all(r.name and r.title and r.description for r in resources + templates)
    assert "**36 tools** (23 read · 13 write · 0 delete · 0 unavailable)" in README
    assert f"**{len(prompts)} prompts** · **{len(uris)} resources**" in README

    for name, tool in tools.items():
        read = name.startswith(("get_", "list_", "find_"))
        update = name.startswith("update_") or name == "complete_task"
        outbound = name in {"submit_form", "create_event"}
        assert inventory[name] == ("Read" if read else "Write")
        assert tool.annotations.model_dump(by_alias=True, exclude_unset=True) == {
            "readOnlyHint": read,
            "destructiveHint": update or outbound,
            "idempotentHint": read or update,
            "openWorldHint": True,
        }
        props = tool.input_schema["properties"]
        assert tool.title and tool.description
        assert "confirm" not in props
        assert all(prop.get("description") for prop in props.values())
        if name.startswith("list_"):
            assert name in server.PAGINATION
            assert ("page" in props) == (name != "list_task_statuses")


def test_worked_example_replays_against_synthetic_page(mock_requests):
    assert "utm_campaign=lawmatics-mcp" in README.splitlines()[0]
    opening = " ".join(README.split()[:150])
    example = re.search(r"```python (.+?) ```.*?```json (.+?) ```", opening)
    assert example
    call = ast.parse(example[1], mode="eval").body
    assert isinstance(call, ast.Call) and call.func.id == "list_matters" and not call.args
    arguments = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
    assert arguments == {"page": 1, "fields": "all"}
    calls, enqueue = mock_requests
    matter = {"id": "example-7", "attributes": {"case_title": "Example housing intake"}}
    enqueue(json_data={"data": [matter], "meta": {"total_pages": 2}})
    assert server.list_matters(**arguments) == json.loads(example[2])
    assert [call["method"] for call in calls] == ["GET"]
    assert calls[0]["params"] == arguments


def test_client_blocks_launch_the_same_entry_point():
    section = README.split("## Connect a client")[1].split("## Verify")[0]
    blocks = re.findall(r"```(\w+)\n(.*?)\n```", section, re.S)
    assert [kind for kind, _ in blocks] == ["json", "bash", "json", "toml"]
    command = [
        "uv",
        "run",
        "--locked",
        "--directory",
        "/absolute/path/to/lawmatics-mcp",
        "lawmatics-mcp",
    ]
    for index in (0, 2):
        config = json.loads(blocks[index][1])["mcpServers"]["lawmatics"]
        assert [config["command"], *config["args"]] == command
    prefix = ["claude", "mcp", "add", "lawmatics", "--"]
    assert shlex.split(blocks[1][1]) == prefix + command
    config = tomllib.loads(blocks[3][1])["mcp_servers"]["lawmatics"]
    assert [config["command"], *config["args"]] == command


def test_version_and_environment_parity():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    locked = next(p for p in packages if p["name"] == project["name"])
    registry = json.loads((ROOT / "server.json").read_text())
    (package,) = registry["packages"]
    assert registry["name"] == f"io.github.rosenadvertising/{project['name']}"
    assert package["identifier"] == project["name"]
    assert project["scripts"][project["name"]] == "lawmatics_mcp.server:main"
    assert (
        project["version"]
        == locked["version"]
        == __version__
        == server.mcp.version
        == registry["version"]
        == package["version"]
    )
    variables = {v["name"] for v in package["environmentVariables"]}
    sample = (ROOT / ".env.example").read_text()
    assert variables == set(re.findall(r"^([A-Z_]+)=", sample, re.M))
    settings = README.split("### Configuration")[1].split("## Connect a client")[0]
    assert variables == set(re.findall(r"^\| `([A-Z_]+)` \|", settings, re.M))


def test_list_metadata_preserves_vendor_fields_and_unknown_coverage(mock_requests):
    calls, enqueue = mock_requests
    for name, kind in server.PAGINATION.items():
        args = {"form_uuid": "example-form"} if name == "list_form_entries" else {}
        if kind != "PG-D":
            args["page"] = 3
        enqueue(json_data={"data": [{"id": "example-id"}], "meta": {"source": "demo"}})
        result = getattr(server, name)(**args)
        expected = {
            "source": "demo",
            "returned": 1,
            "requested_limit": None,
            "has_more": None,
        }
        if kind != "PG-D":
            expected["next_page"] = 4
        assert result["meta"] == expected
        assert calls[-1]["method"] == "GET"
