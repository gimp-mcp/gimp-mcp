# GIMP MCP

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Works with Claude Desktop](https://img.shields.io/badge/Works%20with-Claude%20Desktop-7B2CBF.svg)](https://claude.ai/desktop)
[![GIMP 3.2](https://img.shields.io/badge/GIMP-3.2-orange.svg)](https://gimp.org)
[![MCP Compatible](https://img.shields.io/badge/MCP-Compatible-green.svg)](https://modelcontextprotocol.io)
[![CodeRabbit](https://img.shields.io/badge/CodeRabbit-AI%20Review-171717?logo=coderabbit)](https://coderabbit.ai)

## Demo

![GIMP MCP in action — AI agent driving GIMP through natural language](docs/mcpInAction.gif)

Full demo (with audio): https://github.com/gimp-mcp/gimp-mcp/raw/main/docs/demo.mp4

*AI agent using GIMP MCP to remove a background, edit a character's expression, and verify results — all through natural language via Claude*

---

## Overview

GIMP MCP bridges GIMP's professional image editing capabilities with AI assistants through the [Model Context Protocol](https://modelcontextprotocol.io). It lets you edit images by describing what you want — and gives the AI a live visual feedback channel to verify each change before moving on.

**What makes it different from other GIMP integrations:**

- The AI can *see* the image at any point in the workflow without saving to disk (`get_state_snapshot`)
- Supports fully autonomous multi-step pipelines: open → edit → verify → refine → export
- 80 dedicated tool commands covering every major GIMP operation
- Fully compatible with GIMP 3.2.x (all breaking API changes resolved)

## Key Features

| | |
|---|---|
| 👁️ **Live Visual Feedback** | `get_state_snapshot` returns a PNG preview mid-workflow so the AI verifies each step |
| 🎨 **80 GIMP Tools** | Adjustments, transforms, selections, layers, drawing, text, filters — all via MCP |
| 🔧 **GIMP 3.2 Compatible** | All GIMP 3.2 API breaks fixed and tested by `run_tests.py` |
| 🔁 **Iterative Workflows** | AI loops until a goal is met — e.g. keeps removing BG until no pixels remain |
| 🖼️ **Region Snapshots** | Zoom into any area for detail verification (face, mouth, corner, etc.) |
| 🔌 **Universal MCP** | Works with Claude Desktop, Claude Code, Gemini CLI, PydanticAI, and more |

## What Can It Do?

### Background Removal with Iterative Verification
The AI removes the background, takes a snapshot to inspect the result, detects remaining pixels, and loops until the image is clean:

```
"Remove the background from this image and keep looping until only the character remains"
```

### Expression Editing
```
"Make the character smile — paint a smile arc with teeth over her mouth"
```

### Complex Multi-Step Pipelines
```
"Open navi_portrait.png, remove the background, verify it's clean,
 then make her smile and export the final result as a PNG"
```

### Color & Tone Work
```
"Boost the contrast, shift the hue 15 degrees warmer, then show me a before/after zoom of the face"
```

### Text & Compositing
```
"Add a bold title at the top in white with a subtle drop shadow, then export for web"
```

---

## Prerequisites

- **GIMP 3.2+** — tested on GIMP 3.2.2 (Windows, macOS, Linux)
- **uv** (optional) — Python package manager ([install uv](https://docs.astral.sh/uv/getting-started/installation/)); its `uvx` command is the shortest way to install the GIMP plugin, but [not the only one](#install-without-uvx). Clients that connect by URL don't need it
- **MCP-compatible AI client** — Claude Desktop, Claude Code, Gemini CLI, PydanticAI, etc.

---

## Quick Start

The MCP server runs inside GIMP, as part of the plugin. Your AI client connects to it at `http://localhost:9877/mcp`. The plugin comes from the [`gimp-mcp-plugin`](https://pypi.org/project/gimp-mcp-plugin/) package on PyPI, or from this repo.

### 1. Install the GIMP Plugin

Launch GIMP once (so its config folder exists), close it, then run:

```bash
uvx gimp-mcp-plugin@latest install-plugin
```

This copies the plugin and its files into the newest GIMP 3.x config folder it finds (Linux standard, Snap and Flatpak locations, macOS, Windows) and makes it executable. Restart GIMP afterward.

- `--dry-run` shows where it would install without writing anything.
- `--gimp-dir DIR` installs into a specific GIMP config folder, e.g. `--gimp-dir ~/.config/GIMP/3.2`.

If you have more than one GIMP 3 installation (e.g. a system GIMP and a Flatpak), the newest folder found may not be the one your GIMP uses. Check the folder shown in GIMP's **Edit → Preferences → Folders → Plug-ins** and pass the folder that contains `plug-ins` with `--gimp-dir`.

> **Which folder does GIMP use?** GIMP names its per-user folder after its **major.minor**
> version (`3.0`, `3.2`, `3.4`, …) and creates a fresh one on each minor upgrade, so the
> plug-ins folder *moves* when you upgrade GIMP. Install the plugin again after upgrading.
> To check the active path, open **Edit → Preferences → Folders → Plug-ins** in GIMP.

#### Install without uvx

This puts the plugin's files where GIMP looks for them. Restart GIMP afterward.

macOS:
```bash
mkdir -p ~/Library/Application\ Support/GIMP/3.2/plug-ins/gimp-mcp-plugin && cd "$_" && curl -fsSL https://github.com/gimp-mcp/gimp-mcp/archive/main.tar.gz | tar -xz --strip-components=1
```

Linux:
```bash
mkdir -p ~/.config/GIMP/3.2/plug-ins/gimp-mcp-plugin && cd "$_" && curl -fsSL https://github.com/gimp-mcp/gimp-mcp/archive/main.tar.gz | tar -xz --strip-components=1
```

If GIMP shows a different plug-ins folder in its preferences (another version, Snap or Flatpak), use that one.

### 2. Start the MCP Server in GIMP

1. Open any image in GIMP
2. Go to **Tools > MCP > Start MCP Server**
3. GIMP shows the URL for your MCP client: `http://localhost:9877/mcp`

#### Start automatically when GIMP launches

To skip step 2 on every launch, open **Tools > MCP > MCP Server Settings...**, tick
**Start MCP server when GIMP launches**, and restart GIMP. Autostart is off by default.

The same dialog sets the **port** (default `9877`). If you change it, change it in your MCP
client's URL too, e.g. `http://localhost:9988/mcp`. A client that runs `uvx gimp-mcp-plugin`
needs `GIMP_MCP_PORT` instead:

```json
"gimp": {
  "command": "uvx",
  "args": ["gimp-mcp-plugin@latest"],
  "env": { "GIMP_MCP_PORT": "9988" }
}
```

Settings are saved to `gimp-mcp.json` in GIMP's per-user config folder (e.g.
`~/.config/GIMP/3.2/gimp-mcp.json`). Port changes apply the next time the server starts.

### 3. Configure Your MCP Client

Clients that run on your machine and support MCP over HTTP only need the URL. GIMP's MCP server
has to be running when the client connects.

#### Claude Code
```bash
claude mcp add --transport http gimp-mcp http://localhost:9877/mcp
```
If you start GIMP after Claude Code, run `/mcp` and reconnect. To share the server with everyone
who works on a project, add it to the project's `.mcp.json`:

```json
{
  "mcpServers": {
    "gimp-mcp": { "type": "http", "url": "http://localhost:9877/mcp" }
  }
}
```

#### PydanticAI
```python
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset

agent = Agent('openai:gpt-4o', toolsets=[MCPToolset('http://localhost:9877/mcp')])
```

#### Claude Desktop, and other clients that start a command

Chats in Claude Desktop reach URL connectors from Anthropic's servers, not from your machine, so
they can't use a `localhost` URL. For those chats, and for clients without MCP over HTTP, `uvx
gimp-mcp-plugin` passes messages between the client and the URL. It can start before GIMP does.

Claude Desktop: `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS),
`~/.config/Claude/claude_desktop_config.json` (Linux) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows).
Gemini CLI: `~/.config/gemini/.gemini_config.json`.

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

#### Who can connect

The server only listens on your own machine and refuses requests from websites. It has no
password: any program running on your machine can use it, including the `call_api` tool, which
runs Python code inside GIMP.

#### Long commands

The server has no time limit of its own. While GIMP works on a long command, it reports progress
to the client every 15 seconds. Your MCP client may have its own limit (in Claude Code,
`MCP_TOOL_TIMEOUT`, in milliseconds).

#### Cancelling long commands

GIMP runs one command at a time, in the order they arrive. If you cancel a call that is still
waiting its turn, it never runs. One that GIMP has already started is finished in the background,
so check the image before retrying a cancelled edit, or it may be applied twice.

### Updating

Run `uvx gimp-mcp-plugin@latest install-plugin`, or without `uvx`, the
[download command](#install-without-uvx) for your system again. Then restart GIMP. The tools are
part of the plugin, so nothing else has to match its version.

**From 0.12 or older:** the MCP server used to be the `uvx gimp-mcp-plugin` command. That setup
keeps working, but `@latest` starts the new command, which needs the new plugin: until you update
it, tool calls return an error with the command to run. Then you can switch to the URL.

### Running from a Git Checkout (contributors)

To work on the code, install the plugin from a clone instead:

```bash
git clone https://github.com/gimp-mcp/gimp-mcp.git
cd gimp-mcp
uv sync
uv run gimp_mcp_server.py install-plugin    # installs this checkout's plugin
```

Claude Code uses the URL from the repo's `.mcp.json` when started in the checkout. After `git pull` or any
change to the plugin's files, re-run `install-plugin` and restart GIMP.

---

## Available MCP Tools

### 👁️ Visual Feedback

#### `get_state_snapshot(image_index, max_size, region, label)`
Returns a live PNG of the current image state — the AI's primary feedback mechanism. Call this between any edits to verify the result without saving to disk.

```python
# Full image snapshot
snapshot = get_state_snapshot(max_size=512)

# Zoom into a face region for detail inspection
snapshot = get_state_snapshot(
    region={"x": 140, "y": 80, "width": 240, "height": 300},
    max_size=512,
    label="face-check"
)
```

This enables iterative agentic workflows: **edit → snapshot → assess → refine → repeat**.

#### `get_image_bitmap(image_index, max_width, max_height, region)`
Lower-level bitmap fetch with region extraction and scaling. Returns base64-encoded PNG.

### 🎨 Adjustments
| Tool | Description |
|---|---|
| `adjust_brightness_contrast` | Brightness and contrast |
| `adjust_curves` | Curves by channel (RGB/R/G/B/A) |
| `adjust_hue_saturation` | Hue, saturation, lightness |
| `adjust_color_balance` | Shadows/midtones/highlights color balance |
| `auto_levels` | Auto-stretch levels |
| `desaturate` | Convert to grayscale (keep RGB mode) |
| `invert_colors` | Invert all channels |
| `convert_color_mode` | Convert between RGB, grayscale, and indexed modes |
| `sharpen` | Unsharp mask sharpening |
| `blur` | Gaussian blur |
| `denoise` | Noise reduction |

### 🔄 Transforms
| Tool | Description |
|---|---|
| `scale_image` | Scale to exact dimensions |
| `scale_to_fit` | Scale within bounding box (aspect-safe) |
| `crop_to_rect` | Crop to rectangle |
| `crop_to_selection` | Crop canvas to the current selection bounds |
| `rotate_image` | Rotate 90/180/270 or arbitrary angle |
| `flip_image` | Flip horizontal or vertical |
| `resize_canvas` | Resize canvas without scaling content |
| `warp_region` | Warp / liquify a region by pushing pixels in a direction |

### ✂️ Selections
| Tool | Description |
|---|---|
| `select_rectangle` | Rectangular marquee |
| `select_ellipse` | Elliptical marquee |
| `select_by_color` | Select by color (global); anti-aliased edges need a higher `threshold` or a `modify_selection` grow |
| `select_all` / `select_none` | Select all / deselect |
| `invert_selection` | Invert selection |
| `modify_selection` | Grow, shrink, feather, or border |

### 🗂️ Layers
| Tool | Description |
|---|---|
| `create_layer` | New empty layer |
| `duplicate_layer` | Duplicate a layer (default: the selected one) |
| `delete_layer` | Delete named layer |
| `rename_layer` | Rename layer |
| `set_layer_properties` | Opacity, blend mode, visibility |
| `reorder_layer` | Move layer in stack |
| `merge_visible_layers` | Flatten visible to one layer |
| `flatten_image` | Flatten all layers |
| `list_layers` | List all layers with properties |

### 🖌️ Drawing & Fill
| Tool | Description |
|---|---|
| `fill_layer` | Fill entire layer with color |
| `fill_selection` | Fill selection (foreground/background/transparent) |
| `fill_rectangle` | Fill a rectangle region |
| `fill_ellipse` | Fill an ellipse region |
| `draw_line` | Draw a line (pencil or paintbrush) |
| `draw_rectangle` | Draw a rectangle outline |
| `draw_ellipse` | Draw an ellipse outline |
| `gradient_fill` | Apply linear or radial gradient |
| `set_colors` | Set foreground/background colors |

### 🔤 Text
| Tool | Description |
|---|---|
| `add_text` | Add a text layer |
| `edit_text` | Edit existing text layer |
| `list_fonts` | List available fonts |

### ✨ Filters & Effects
| Tool | Description |
|---|---|
| `apply_gaussian_blur` | Gaussian blur filter |
| `apply_pixelate` | Pixelate/mosaic effect |
| `apply_emboss` | Emboss effect |
| `apply_vignette` | Vignette darkening |
| `apply_noise` | Add noise/grain |
| `apply_drop_shadow` | Drop shadow effect |
| `add_filter` | Add a live (non-destructive) GEGL filter that can be changed later |
| `list_filters` | List a layer's live filters and their settings |
| `edit_filter` | Change a live filter's settings, blend mode, opacity or visibility |
| `remove_filter` | Remove a live filter |
| `merge_filters` | Apply a layer's visible live filters to its pixels; hidden ones stay live |
| `describe_filter` | List the operations live filters can use, or one operation's properties |

### 📁 File Operations
| Tool | Description |
|---|---|
| `open_image` | Open image file |
| `open_image_as_layer` | Import an image file as a new layer in an open image |
| `export_image` | Export to PNG, JPEG, WebP, TIFF, BMP |
| `save_xcf` | Save as GIMP XCF (preserves layers and metadata) |
| `new_canvas` | Create blank canvas |
| `close_image` | Close image |
| `list_images` | List open images |
| `set_active_image` | Bring a specific open image to the front |

### 📦 Batch & Multi-Format Export
| Tool | Description |
|---|---|
| `batch_export` | Export all open images (or one) to a directory |
| `batch_resize` | Resize all open images to a common size |
| `export_web_optimized` | Export as JPEG and PNG, keeping the smaller |
| `export_icon_sizes` | Export a full Android or iOS icon set |
| `export_social_media_kit` | Export resized versions for social media platforms |
| `export_sprite_sheet` | Combine frames into a sprite sheet PNG |

### ↩️ History
| Tool | Description |
|---|---|
| `undo` | Not supported on GIMP 3.x: returns an error (use Ctrl+Z in GIMP) |
| `redo` | Not supported on GIMP 3.x: returns an error (use Ctrl+Y in GIMP) |

### 🔍 Info & Context
| Tool | Description |
|---|---|
| `get_image_metadata` | Image size, mode, layers, filename |
| `get_gimp_info` | GIMP version, platform, capabilities |
| `get_context_state` | Current colors, brush, opacity, mode |
| `get_pixel_color` | Color value at a specific pixel |
| `get_histogram` | Histogram data for a channel |
| `get_selection_bounds` | Current selection bounds |

### 🔌 Connection & Raw API
| Tool | Description |
|---|---|
| `check_server` | Check the GIMP plugin socket is reachable and that the plugin version matches the server |
| `restart_server` | Drop and re-establish the connection to the plugin |
| `call_api` | Run arbitrary Python-Fu code inside GIMP (escape hatch for anything not covered above) |

---

## AI Agent Feedback Loop

The `get_state_snapshot` tool enables a pattern where the AI loops until a goal is visually confirmed:

```text
┌─────────────┐
│  Apply edit │
└──────┬──────┘
       │
       ▼
┌─────────────────┐
│ get_state_      │  ← AI sees live PNG, no disk save needed
│ snapshot()      │
└──────┬──────────┘
       │
       ▼
┌─────────────────┐     ┌──────────────────┐
│ Goal achieved?  │─ No─▶ Adjust & retry   │
└──────┬──────────┘     └──────────────────┘
       │ Yes
       ▼
┌─────────────┐
│   Export    │
└─────────────┘
```

### Example: Iterative Background Removal

See [`bg_remove_iterative.py`](bg_remove_iterative.py) for a complete example. The AI:

1. Removes the background using edge-seeded contiguous select
2. Takes a snapshot to check the result
3. Scans for remaining background-colored pixels
4. Runs targeted removal passes with progressively finer grids (25px → 1px)
5. Runs a final despeckle pass for isolated pixels
6. Loops until no background pixels remain

---

## Example Scripts

| Script | Description |
|---|---|
| [`run_tests.py`](run_tests.py) | Test suite — run against your GIMP to verify all tools work |
| [`bg_remove_iterative.py`](bg_remove_iterative.py) | Iterative BG removal with snapshot checkpoints |
| [`bg_remove.py`](bg_remove.py) | Simple single-pass background removal |
| [`agent_edit_demo.py`](agent_edit_demo.py) | Full pipeline: open → remove BG → edit expression → export |
| [`tests/test_add_text_metadata.py`](tests/test_add_text_metadata.py) | Regression test: `add_text` returns real layer metadata |
| [`tests/continuous_edit_test/continuous_edit_test.py`](tests/continuous_edit_test/continuous_edit_test.py) | End-to-end agent editing loop: BG removal, selective recolor, composite |

Run the test suite to verify your setup:
```bash
python run_tests.py
# Expected: === TOTAL: N/N PASSED === (every test passes)
```

---

## Technical Architecture

### How a Tool Call Reaches GIMP
```text
Claude Code, ...                 Claude Desktop, ...
      │                                │  MCP (stdio)
      │                                ▼
      │                          gimp_mcp_server.py     ← uvx gimp-mcp-plugin: passes messages on
      │  MCP (HTTP)                    │  MCP (HTTP)
      ▼                                ▼
http://localhost:9877/mcp  ─  the plugin, inside GIMP
      gimp_mcp_http.py           ← MCP over HTTP
      gimp_mcp_tools.py          ← tool definitions
      gimp-mcp-plugin.py         ← the commands behind the tools
      │  PyGObject
      ▼
GIMP 3.2 (gi.repository.Gimp)
```

- The server supports MCP 2026-07-28, and clients that use the older `initialize` handshake
  (2025-11-25 and earlier). It only uses Python's standard library, so there is nothing to install into GIMP's Python
- Scripts can also send plain JSON commands to the same port, without MCP: `{"type": "...", "params": {...}}` for a tool's command, `{"cmds": ["python..."]}` for arbitrary code. See [GIMP_MCP_PROTOCOL.md](GIMP_MCP_PROTOCOL.md#plugin-architecture)

### GIMP 3.2 Compatibility Notes

GIMP 3.x introduced breaking API changes from GIMP 2.x. Key fixes included in this release:

| Issue | Fix |
|---|---|
| `layer.copy(False)` → error | `layer.copy()` takes no args in GIMP 3.2 |
| `Gimp.text_fontname()` and PDB `gimp-text-fontname` removed | Use `Gimp.TextLayer.new()` (PDB `gimp-text-font` as a fallback) |
| `gimp-blend` removed | Use `drawable.edit_gradient_fill()` (PDB `gimp-drawable-edit-gradient-fill`). `gegl:linear-gradient` and `gegl:radial-gradient` are source operations, which `Gimp.DrawableFilter` can't apply |
| `gimp-levels-stretch`, `plug-in-gauss`, `plug-in-unsharp-mask`, `plug-in-iwarp` removed | `gimp-drawable-levels-stretch`; GEGL filters (`gegl:gaussian-blur`, `gegl:unsharp-mask`, ...) through `Gimp.DrawableFilter`; `warp_region` runs `gegl:warp` in its own GEGL graph, since `Gimp.DrawableFilter` can't apply it |
| GEGL filter properties aren't on the filter | Set them on `filter.get_config()`, then call `filter.update()` and `drawable.merge_filter(filter)` |
| `GimpDoubleArray` TypeError in curves | Use `drawable.curves_spline()` directly |
| `Gimp.fonts_get_list()` returns `Font` objects | Convert via `.get_name()` before JSON serialization |
| `image.select_none()` removed | Use `Gimp.Selection.none(image)` |
| `layer.get_pixel()` returns `Gegl.Color` | Use `.get_rgba()` to extract float components |
| `Gimp.get_displays()` removed | The plugin keeps track of the displays it opens |
| The PDB has no undo/redo procedure | `undo` and `redo` return an error saying so |
| `Gegl.Color.new()` misreads most colors | It turns unknown names (e.g. `orange`) into cyan and reads `rgb()` values as linear, so the plugin parses colors itself and passes hex |

---

## Troubleshooting

### "Could not connect to GIMP"
- GIMP must be running with an image open
- Start the MCP server: **Tools > MCP > Start MCP Server**, or enable autostart in **Tools > MCP > MCP Server Settings...**
- If you changed the port in GIMP, use the same one in your MCP client: in the URL, or as `GIMP_MCP_PORT` with `uvx gimp-mcp-plugin`
- In Claude Code, run `/mcp` to reconnect if GIMP was started later
- Check port 9877 (or your custom port) is not blocked by firewall

### "The GIMP plugin is older than this MCP server"
- Run the command in the message and restart GIMP. See [Updating](#updating)

### Plugin Not Visible in GIMP
- Look under **Tools > MCP** (the plugin adds an `MCP` submenu, not a top-level `Tools` entry)
- Confirm the plugin file is in the correct directory: the folder shown in **Edit > Preferences > Folders > Plug-ins** should contain `gimp-mcp-plugin/gimp-mcp-plugin.py`
- **Upgraded GIMP recently?** A minor upgrade (e.g. 3.0 → 3.2) moves the per-user config folder to a new version directory, so [install the plugin](#1-install-the-gimp-plugin) again
- On Linux/macOS: ensure the file has execute permission (`chmod +x`)
- Restart GIMP after installation
- Check **Filters > Script-Fu > Console** for error messages

### Tests Failing
Run the test suite and check the failure list:
```bash
python run_tests.py
```
Each failure includes the tool name and error — most issues on GIMP 3.2 are covered by the fixes above.

---

## Example Output

<img src="gimp-screenshot1.png" alt="GIMP MCP Example" width="400">

*"Draw me a face and a sheep" — generated entirely through natural language via GIMP MCP*

---

## Future Enhancements

- **📚 Recipe Collection**: Reusable workflow templates (portrait cleanup, product photo, etc.)
- **🚀 Dynamic Discovery**: Auto-generate MCP tools from GIMP's full PDB procedure database
- **🔒 Security**: Sandboxed execution for untrusted command inputs
- **⚡ Performance**: Optimized bitmap transfer for large images
- **🌐 Remote Access**: Network-accessible GIMP instances

---

## Contributing

Contributions are welcome — bug fixes, new tools, documentation, or example scripts. Open a PR or issue on GitHub.

### Development Setup

Install dev dependencies and activate the pre-commit hook so `ruff` runs on every commit:

```bash
uv sync
uv run pre-commit install
```

After this, `ruff` checks staged files on each `git commit` (with `--fix` applied automatically). The same check runs in CI, so the hook is just a fast local safety net.

To bump the pinned hook versions later:

```bash
uv run pre-commit autoupdate
```

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
