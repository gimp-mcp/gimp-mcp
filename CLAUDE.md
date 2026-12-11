# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

This is a GIMP MCP (Model Context Protocol) integration that enables external control of GIMP 3.2 through Claude Desktop and other MCP clients. The system consists of two main components:

1. **GIMP Plugin** (`gimp-mcp-plugin.py`): A GIMP 3.2 plugin that starts a socket server inside GIMP
2. **MCP Server** (`gimp-mcp-server.py`): An MCP server that connects to the GIMP plugin and exposes GIMP functionality

## Architecture

The system uses a client-server architecture:
- GIMP Plugin creates a socket server (localhost:9877) that accepts Python-Fu commands
- MCP Server connects to this socket and exposes a `call_api` tool for MCP clients
- Commands are executed in GIMP's Python-Fu environment with access to the full GIMP 3.2 API

## Installation & Setup

The server and plugin ship together on PyPI as `gimp-mcp-plugin`; `uvx gimp-mcp-plugin` runs
the server, and the bundled `gimp-mcp-plugin.py` is installed with the `install-plugin` subcommand.

### GIMP Plugin Installation
```bash
uvx gimp-mcp-plugin@latest install-plugin            # from PyPI
uv run gimp_mcp_server.py install-plugin             # from a checkout (installs this repo's plugin)
```
It installs into `<GIMP config>/plug-ins/gimp-mcp-plugin/` under the newest GIMP 3.x config
dir it finds (Linux standard/Snap/Flatpak, macOS, Windows; `GIMP3_DIRECTORY` overrides).
`--dry-run` shows the target, `--gimp-dir DIR` sets it. GIMP's config dir is named after its
**major.minor** version and moves on each minor upgrade (e.g. 3.0 → 3.2), so re-run it after
upgrading GIMP; the active path is shown in **Edit > Preferences > Folders > Plug-ins**.

Then start it from **Tools > MCP > Start MCP Server** in GIMP, or enable autostart (and set the
port) in **Tools > MCP > MCP Server Settings...**. Settings are stored in `gimp-mcp.json` in the
GIMP config dir; a non-default port must also be set as `GIMP_MCP_PORT` for the MCP server.
The MCP server waits up to 300 s for GIMP per command; `GIMP_MCP_TIMEOUT` (seconds) changes that.

The plugin and server versions must match exactly. On a mismatch tool results carry a
`version_warning` with the fix command (issue #112), as do `check_server` and `get_gimp_info`.
The server checks a match only once per process, so after a plugin update ordinary tool calls
don't warn until `check_server` or `get_gimp_info` runs or the MCP client restarts.
A release bumps `pyproject.toml` `version`, `SERVER_VERSION` in `gimp_mcp_server.py` and
`PLUGIN_VERSION` in `gimp-mcp-plugin.py` together
(`tests/test_version_handshake.py` checks this). It also renames `## [Unreleased]` in
`CHANGELOG.md` to `## [X.Y.Z] - YYYY-MM-DD`, adds a fresh empty `[Unreleased]` section, and
updates the compare links at the bottom. User-facing PRs add their entry under `[Unreleased]`.

### MCP Server Configuration
Add to Claude Desktop config (`~/.config/Claude/claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "gimp": {
      "command": "uvx",
      "args": ["gimp-mcp-plugin@latest"]
    }
  }
}
```
For development, run from the checkout instead:
`"command": "uv", "args": ["run", "--directory", "/path/to/gimp-mcp", "gimp_mcp_server.py"]`.
Claude Code started in the repo uses `.mcp.json`, which does the same.

## Development Commands

There is no build step.

- **Lint:** ruff **0.15.11**, pinned in both `.github/workflows/lint.yml` (CI) and
  `.pre-commit-config.yaml` (hook, `ruff-check --fix`); bump both together. Run
  `uvx ruff@0.15.11 check`. Only `ruff check` is used: the code was never formatted with
  `ruff format`, so `ruff format --check` flags almost every file with any ruff version.
  Don't reformat files.
- **Tests:** no pytest (not a dependency, and `pytest tests` fails at collection: a few
  files run their checks and `sys.exit` on import, and
  `tests/continuous_edit_test/continuous_edit_test.py` parses the command line on import).
  Every file in `tests/` is a plain script, a few built on `unittest`, exiting 0 on pass
  and 1 on fail; run each one directly, e.g.
  `uv run python tests/test_version_handshake.py`. No CI job runs them. `*_live.py` tests
  need a running GIMP with the MCP server (`GIMP_MCP_PORT` selects the port), as does
  `run_tests.py` at the repo root (hardcoded port 9877). `tests/test_add_text_metadata.py`
  and `tests/test_pixel_color_srgb.py` also connect to 9877, despite having no `_live` suffix.
  So does `tests/continuous_edit_test/continuous_edit_test.py`, which first deletes every
  image open in that GIMP, unsaved work included: save and close your images before
  running it.
  To run every offline test (and none of those live ones):
  ```bash
  for f in tests/test_*.py; do case "$f" in *_live.py|*test_add_text_metadata.py|*test_pixel_color_srgb.py) continue;; esac; uv run python "$f" >/dev/null 2>&1 || echo "FAIL $f"; done
  ```
  With a Snap GIMP, run live tests with `TMPDIR` set to an existing directory under your
  home, e.g. `mkdir -p ~/tmp`, then
  `TMPDIR=~/tmp uv run python tests/test_bitmap_composite_live.py` (if the directory doesn't
  exist, Python silently falls back to `/tmp`). Snap GIMP has a private `/tmp`, so files the
  tests pass through it are not found (`test_bitmap_composite_live.py` and
  `test_sprite_sheet_edit_text_live.py` fail without it).
  New offline tests can load the plugin without GIMP through `install_gi_stub()` and
  `load_plugin()` from `tests/test_pdb_status.py`, as `tests/test_grouped_layers.py` and
  `tests/test_layer_undo_groups.py` do.

## API Usage

### Core MCP Tool
The main interface is the `call_api` tool with parameters:
- `api_path`: "exec" for Python-Fu execution
- `args`: Array containing procedure name and code/expressions

### Common Command Patterns

**Execute Python Commands:**
```json
{
  "api_path": "exec",
  "args": ["exec", ["print('hello world')"]]
}
```

### GIMP 3.2 API Key Points

- Use `Gimp.get_images()` instead of deprecated `Gimp.list_images()`
- Access layers via `image.get_layers()` instead of `Gimp.get_active_layer()`
- Colors: the MCP tools' color arguments (`fill`, `color`, `foreground`, ...) accept
  hex (`"#rgb"`, `"#rgba"`, `"#rrggbb"`, `"#rrggbbaa"`), CSS `"rgb(r,g,b)"`/`"rgba(r,g,b,a)"`
  (or `"rgb(r g b / a)"`), any of the 148 CSS color names (`orange`, `cornflowerblue`, ...), or `transparent`
  (or `none`).
  `rgb()` and `rgba()` both take 3 values or 4 (the 4th is alpha). RGB values are sRGB
  and read as 0-255 when any of them is above 1, else as 0-1;
  percentages (`rgb(50%,50%,50%)`) work too, for all three values or none. Alpha is read
  as 0-1 when it is at most 1, else as 0-255, or as a percentage. Anything else
  (unknown names, hex without `#`, `hsl()`, `cmyk()`, the wrong number of values)
  returns an error and paints nothing, when the tool uses the color: `fill_selection`
  with `fill_type` `background`, `pattern` or `transparent` ignores `color`.
  - Alpha: tools that paint with the color (`fill_rectangle`, `fill_ellipse`,
    `fill_layer`, `draw_*`, `fill_selection`'s foreground fill) paint a translucent color
    at its alpha as paint opacity, so it blends over the pixels below; the layer's opacity
    setting is unchanged (#145). GIMP's fills ignore the foreground's alpha, so the plugin
    paints the opaque color through `_push_paint_context(opacity)`. With no `color`,
    `fill_selection` and `draw_*` paint GIMP's current foreground opaque. A color with
    alpha 0 (`transparent`, `none`, `#ff000000`) is an error in those tools, since it
    would paint nothing. To make the selected pixels transparent, use
    `fill_selection(fill_type="transparent")`; the selection stays active, and
    `select_none` removes it. `apply_drop_shadow` multiplies its `opacity` by the color's
    alpha. `transparent`/`none` give a transparent fill as the `fill` of `new_canvas` and
    `create_layer`; as `resize_canvas`'s `fill` they enlarge the canvas without adding a
    background (nothing is flattened, and parts of layers that extend past the old edge
    become visible).
- In `call_api` code, build colors from hex: `Gegl.Color.new("#ff8000")`. Unlike the tools,
  `Gegl.Color.new()` knows only the 16 basic HTML color names and `transparent`/`none`
  besides hex, and turns any other name (`orange`, `gold`, ...) into **cyan** without an
  error.
  `Gegl.Color.new("rgb(...)")` and `set_rgba()` take **linear** values, so
  `rgb(255,...)` clamps to white and `rgb(1.0, 0.5, 0)` looks washed out; only hex is
  read as sRGB. (The plugin's tools convert every color format to hex for this reason.)
- Always call `Gimp.displays_flush()` after drawing operations

### Essential Initialization Pattern
Most GIMP operations should start with this initialization:
```python
images = Gimp.get_images()
image = images[0]  # or image1 = images[0]
layers = image.get_layers()
layer = layers[0]  # or layer1 = layers[0]
drawable = layer   # or drawable1 = layer
```

### Common Operations

**Drawing a line:**
```python
Gimp.pencil(drawable, [x1, y1, x2, y2])
Gimp.displays_flush()
```

**Setting colors:**
```python
red_color = Gegl.Color.new("red")
Gimp.context_set_foreground(red_color)
```

**Creating shapes:**
```python
Gimp.Image.select_ellipse(image, Gimp.ChannelOps.REPLACE, x, y, width, height)
Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND)
Gimp.Selection.none(image)
Gimp.displays_flush()
```

## Important Notes

- Commands execute in a persistent Python context - imports and variables persist between calls
- GIMP 3.2 API differs significantly from 2.x - consult https://developer.gimp.org/api/3.0/libgimp/
- Always verify API calls work before building complex operations
- The `gimpfu` module is not available in GIMP 3.2
- Use proper error handling as socket connections can fail

## File Structure

- `gimp-mcp-plugin.py`: GIMP plugin with socket server and command execution
- `gimp_mcp_server.py`: MCP server that bridges socket to MCP protocol
- `docs/best_practices.md`: Best practices, common recipes, self-critique checklist, and guidelines exposed via MCP prompts
- `docs/iterative_workflow.md`: Professional iterative workflow guidance for building complex images with layer management and validation
- `GIMP_MCP_PROTOCOL.md`: Detailed API documentation and examples
- `README.md`: Installation and setup instructions
- `CHANGELOG.md`: User-facing changes per release
