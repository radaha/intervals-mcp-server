# CLAUDE.md — Intervals.icu MCP Server

MCP server that connects Claude and other MCP clients to the [Intervals.icu](https://intervals.icu) API (activities, events, workouts, wellness). Python 3.12, async `httpx`, managed with `uv`. Read the code for layout and tool lists; this file holds what the code doesn't tell you.

The framework is the standalone `fastmcp` package, not the `mcp` SDK's bundled `mcp.server.fastmcp.FastMCP`, because FastMCP Cloud deployment needs it. `mcp` (`>=2.0,<3.0`) stays a direct dependency only for the OAuth authorization-server protocol in `auth.py`.

## Commands

```bash
uv venv --python 3.12 && source .venv/bin/activate
uv sync --all-extras
cp .env.example .env            # set API_KEY and ATHLETE_ID

ruff check .                    # lint (--fix to auto-fix)
ruff format .
mypy src tests
pytest

mcp run src/intervals_mcp_server/server.py   # stdio, for local testing
```

All four checks should pass before a commit. GitHub CI only runs on `main`, so PRs into `develop` are not checked for you. The pre-commit hooks (`pre-commit install && pre-commit install -t pre-push`) run ruff, typos, and pytest on push.

## Branches and deploys

`develop` is the default and deploy branch: Render (and FastMCP Cloud, if used) redeploy production from it automatically. Work on a feature branch and open a PR into `develop`; don't push to `develop` directly. The pre-commit `no-commit-to-branch` hook only blocks `main`/`master`, so nothing stops a direct commit to `develop` except you. After a redeploy, the connector's OAuth flow has to be checked by hand (see below).

PR titles: `[intervals-mcp-server] <brief description>`. Say in the description whether ruff, mypy, and pytest passed, and list any manual testing.

## Rules for tools

- Register with `@mcp.tool(annotations=ToolAnnotations(title=..., readOnlyHint=..., destructiveHint=...))` on the shared `mcp` from `mcp_instance.py`. All three annotations are required (Anthropic directory policy); `tests/test_tool_annotations.py` fails on any registered tool without them. Add the new tool to its `EXPECTED_ANNOTATIONS` too, so the values are checked.
- Import a new tool in `server.py` and add it to `__all__` there and in `tools/__init__.py`. Importing is what registers a tool, and tests import tools from `server`.
- Every Intervals.icu call goes through `api/client.py:make_intervals_request()`, never `httpx` directly. It returns `{"error": True, "message": ...}` on failure, so check `isinstance(result, dict) and "error" in result` before using the result. Tools return a formatted `str`.
- Get the athlete with `resolve_athlete_id()` and dates with `resolve_date_params()` (`utils/validation.py`), and don't read `API_KEY`/`ATHLETE_ID` from config yourself. In multi-user mode these helpers and `make_intervals_request()` swap in the caller's own credentials (`utils/user_credentials.py`); bypassing them would serve one person's data to another.
- `get_trainerroad_plan` uses the owner's TrainerRoad login and must keep refusing multi-user callers.

## Testing

- Patch `make_intervals_request` where the tool module imported it, e.g. `monkeypatch.setattr("intervals_mcp_server.tools.training_plan.make_intervals_request", fake)`, with an `async def` fake. Patching `api.client` alone doesn't reach tools that already imported the name.
- Set `os.environ.setdefault("API_KEY", "test")` and `os.environ.setdefault("ATHLETE_ID", "i1")` before importing server modules, because `server.py` reads config at import time and `get_config()` caches it.
- Shared mock data: `tests/sample_data.py`; static fixtures: `tests/ressources/` (spelled that way).

## Environment variables

Required: `API_KEY`, `ATHLETE_ID` (digits or `i`-prefixed). Optional: `INTERVALS_API_BASE_URL`, `MCP_TRANSPORT` (`stdio` default, `sse`, `http`, `streamable-http`), `FASTMCP_HOST`, `MCP_CLIENT_ID` / `MCP_CLIENT_SECRET` / `MCP_SERVER_URL` (own OAuth, see below), `MULTI_USER_TOKEN_KEY` (Fernet key that turns on multi-user mode, see README), `TRAINERROAD_USERNAME` / `TRAINERROAD_PASSWORD` (owner only).

## Gotchas

### Structured workouts must be builder DSL
Intervals.icu parses, computes, and renders steps only when they arrive as workout-builder DSL text in `description`. A raw `workout_doc` JSON posted to `/workouts` or `/events` is stored but never rendered (empty chart, null metrics), and if you send both, the raw doc wins. Always emit steps via `str(WorkoutDoc)` into `description` (`WorkoutDoc`/`Step`/`Value` live in `utils/types.py`). `_power`/`_pace` are resolved output fields, never inputs.

### OAuth / HTTP transport
Activates only when `MCP_CLIENT_ID` + `MCP_CLIENT_SECRET` are set (`auth.py`, `mcp_instance.py`); stdio is unaffected. `SingleClientOAuthProvider` subclasses `fastmcp.server.auth.OAuthProvider`, which subclasses `mcp.server.auth.provider.OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]` with those fixed generic params; don't swap in ad hoc dataclasses for the three types, or mypy's LSP check fails.

- The ID and secret must match the connector exactly (case-sensitive), and the connector URL must end in `/mcp`.
- `resource_base_url` must be set on the provider (RFC 9728 metadata).
- The client must use `token_endpoint_auth_method="client_secret_post"`; mcp >= 1.23 defaults to None, which gives 401 "Unsupported auth method".
- `validate_scope` accepts an empty scope.
- `mcp` is pinned `>=2.0,<3.0` (raised from `<2.0` for the `fastmcp` migration; the OAuth flow was tested end-to-end on this line, see `git log auth.py`). Test OAuth against the latest SDK in that range before bumping further.
- The authorization-code store in `auth.py` is in memory and assumes one long-lived process, so verify the full connector OAuth flow by hand after any redeploy.

### FastMCP Cloud
Confirmed by hands-on testing: Horizon puts its own OAuth gateway (Server → Access → Authentication → "Horizon Authentication") in front of every deployment, and it can't be turned off on the free tier. It serves `/oauth2/authorize`, `/oauth2/token`, `/oauth2/register` and replaces this app's `/authorize`/`/token`, so `MCP_CLIENT_ID`/`MCP_CLIENT_SECRET`/`MCP_SERVER_URL` set there never reach `SingleClientOAuthProvider`; don't set them. Connectors must use DCR against Horizon's `registration_endpoint` (README, "Setup — Deploy to FastMCP Cloud"). This app's own OAuth only applies on Render and other self-hosting, where no gateway sits in front.
