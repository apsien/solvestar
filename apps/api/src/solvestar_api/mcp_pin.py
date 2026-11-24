"""Shows how a store's MCP server's tools differ from their reviewed copy, and with --write
makes the live tools the reviewed copy (item 4.8; `make mcp-pin`, `make mcp-pin WRITE=1`).

python -m solvestar_api.mcp_pin [--store home] [--write]

Read the differences before writing: the descriptions are what the model reads, and the
schemas what it may send and gets back. The store's server is the one at EASTWIND_API_URL,
with the store's token from EASTWIND_MCP_TOKENS.
"""

import argparse
import asyncio
import difflib
import json
import sys
from pathlib import Path

import httpx2

from solvestar_adapters.mcp import McpTools, differences, load_pins, pinned_form
from solvestar_api.settings import Settings


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default="home")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    token = settings.eastwind_mcp_tokens.get(args.store)
    if token is None:
        sys.exit(f"EASTWIND_MCP_TOKENS has no token for {args.store!r}")
    path = settings.mcp_pins_dir / "eastwind.json"
    pins = load_pins(path) if path.exists() else {}

    async with httpx2.AsyncClient(
        base_url=settings.eastwind_api_url,
        headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        timeout=10,
    ) as http:
        listed = await McpTools(http, "/mcp/", pins, args.store).list_tools()

    found = differences(pins, listed)
    if not found:
        print(f"{path}: the server's {len(listed)} tools are as reviewed.")
        return
    live = {tool.name: pinned_form(tool) for tool in listed}
    for name, what in sorted(found.items()):
        print(f"{name}: {what}")
        before = json.dumps(pins.get(name, {}), indent=2, sort_keys=True).splitlines()
        after = json.dumps(live.get(name, {}), indent=2, sort_keys=True).splitlines()
        sys.stdout.writelines(
            line + "\n"
            for line in difflib.unified_diff(before, after, "reviewed", "live", n=2, lineterm="")
        )
    if args.write:
        write(path, [live[name] for name in sorted(live)])
        print(f"Wrote {path}: review the change in git before committing it.")
    else:
        print("Nothing written: with --write (make mcp-pin WRITE=1) the live tools are pinned.")


def write(path: Path, tools: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "server": "eastwind",
        "note": "The reviewed copy of the store's MCP tools (make mcp-pin). Review changes.",
        "tools": tools,
    }
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
