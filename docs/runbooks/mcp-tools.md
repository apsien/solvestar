# A store's MCP tool isn't as reviewed (McpToolNotAsReviewed)

**What it means:** a store whose agent takes its order tools from the store's MCP server (`order_tools` in its `tenant.yaml`; item 4.8) lists a tool that differs from its reviewed copy in `config/mcp/eastwind.json`: its description, schemas, or annotations changed, it's new, or it's missing. SolveStar never calls that tool: the model's calls to it fail as if the store's order system were down, so order questions that need it go to the support team. The other tools keep working.

**Look at:**
- The api's and the worker's logs (Loki, `{service_name="solvestar-api"} |= "isn't as reviewed"`): which tool, and what changed.
- `make mcp-pin` (with the store's server reachable and its token in `.env`): the differences, line by line.

**Likely causes:** the store deployed a new version of its MCP server; a server, or something between it and SolveStar, changing what the model would read (the reason for the check).

**What to do:**
1. Read the differences. A description is what the model reads, and the schemas what it may send and gets back: a change that tells the model to do something, asks for more data, or returns contact details is not accepted.
2. If the change is expected and harmless, `make mcp-pin WRITE=1`, review the diff in git, and deploy it; until then the tool stays unused.
3. If not, ask the store about the change; meanwhile, to stop using the server, remove `order_tools` from the store's `tenant.yaml` and deploy: the agent goes back to SolveStar's own order tools over the store's REST API.
