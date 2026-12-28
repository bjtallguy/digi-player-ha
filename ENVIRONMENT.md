# Environment: digi-player-ha

How to rebuild this project on a new machine. Keep this file current when a tool, version or service changes.

## 1. What this is, and where it lives

The Home Assistant custom integration for digi-player, installed through HACS. `main` is the release branch:
merging into it releases to HACS users (see RELEASING.md). Agents work on it in the `wl-audio` area on ai-host
(`~/work/digi-player-ha`), alongside `digi-player`, whose control core is vendored here.

## 2. Tools and versions

| Tool | Version | Ubuntu | macOS |
|---|---|---|---|
| Python | 3.12 or newer | via uv | via uv |
| uv | current | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `brew install uv` |
| Test packages | from uv, per run | see section 3 | same |
| git, gh | any current | `apt install git gh` | `brew install git gh` |

## 3. From clone to green tests

```bash
gh repo clone bjtallguy/digi-player-ha && cd digi-player-ha
git config core.hooksPath scripts     # pre-push secret scan
uv run -q --no-project --python 3.12 --with pytest --with aiohttp --with pyserial-asyncio-fast \
  --with arcam-fmj==3.1.2 python -m pytest -q
```

## 4. Services and credentials (names only, never values)

| What | Used for | Where it comes from |
|---|---|---|
| GitHub access | push, pull requests, releases | fine-grained token for this repo (`gh auth login`) |

## 5. MCP servers

`HA-Ilkley` (Ilkley's ha-mcp, local scope), to check the integration on the Ilkley HA after an install.

## 6. Data not in git

None.

## 7. Recovering on a different machine

1. Install section 2, clone, run section 3 until green.
2. Register the MCP connection if you need HA: `claude mcp add --transport http --scope local HA-Ilkley <url>`.
