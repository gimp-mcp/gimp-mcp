# GIMP PyGObject via MCP Documentation

## Overview
This document describes how to execute PyGObject commands in GIMP using the MCP (Model Context Protocol) interface. The GIMP MCP server provides multiple tools for interacting with GIMP 3.0, including image export capabilities that return MCP-compliant Image objects.

## Available MCP Tools

### 1. Image Export Tools

#### `get_image_bitmap()` 
Returns the current open image as an MCP-compliant Image object in PNG format.
- **Returns**: Image object that Claude can directly process
- **Format**: PNG
- **MCP Compliant**: Yes - returns proper ImageContent structure

#### `get_image_metadata(image_index=0)` 
Returns comprehensive metadata about an open image without transferring bitmap data.
- **Parameters**: `image_index` picks the image, as in the other tools (default 0, the most recent)
- **Returns**: Dictionary containing detailed image information
- **Performance**: Much faster than `get_image_bitmap()` - no image export required
- **Use case**: Perfect for analysis, decision making, and information gathering

**Returned metadata includes:**
- **Basic properties**: width, height, color mode, precision, resolution, unsaved changes status
- **Structure information**: number of layers/channels/paths with detailed properties
- **Layer details**: name, visibility, opacity, blend mode, dimensions, alpha channel
- **Channel information**: name, visibility, opacity, color
- **Path/vector data**: name, visibility, stroke count
- **File information**: path, URI, basename (if image was saved)

#### `get_gimp_info()` 
Returns comprehensive information about the GIMP installation and runtime environment.
- **Returns**: Dictionary containing detailed GIMP environment information
- **Performance**: Fast - gathers system information without heavy operations
- **Use case**: Environment discovery, troubleshooting, capability detection, optimal support

**Returned information includes:**
- **Version details**: GIMP version string, major/minor/micro versions
- **Directory paths**: user directory, system data, plugins, locale, sysconf directories
- **Session information**: number of open images, file paths, basic image properties
- **PDB capabilities**: Procedure Database availability, sample procedure tests
- **Current context**: foreground/background colors, brush settings
- **System capabilities**: Python modules, MCP features, API version
- **Platform information**: OS details, environment variables, Python version

### 2. General API Tool

#### `call_api(api_path, args=[], kwargs={})`

Execute GIMP 3.0 API methods through PyGObject console.

**GIMP MCP Protocol:**
- args[0] is "pyGObject-console" to run code, or "pyGObject-eval" to evaluate expressions
- args[1] is a list of Python code strings, run one after another
- Commands execute in persistent context - imports and variables persist
- Always call Gimp.displays_flush() after drawing operations

For image operations, use `get_image_bitmap()` for full image export, `get_image_metadata()` for fast information gathering, or `get_gimp_info()` for environment discovery.
All tools return MCP-compliant data that AI assistants can process directly.

## Basic Method

### Function Call Structure
```json
{
  "api_path": "exec",
  "args": ["pyGObject-console", ["<python_code>"]]
}
```

### Parameters Explanation
- **api_path**: `"exec"`. The plugin doesn't read it.
- **args**: Array with two elements:
  - the mode: `"pyGObject-console"` runs code, `"pyGObject-eval"` evaluates expressions
    (see [PyGObject Procedure Types](#pygobject-procedure-types))
  - `["<python_code>", ...]` - a list of Python code strings, run one after another.
    All commands run in the same persistent context, so `["x=5", "print(x)"]` works.
    A single string instead of a list is an error.
- **kwargs**: Not used.

## Tested Examples

### Simple Print Command (Console)
```json
{
  "api_path": "exec",
  "args": ["pyGObject-console", ["print('hello world')"]]
}
```

**Result**: Returns `"hello world\n"` when successful (what the code printed).

### Simple Expression Evaluation
```json
{
  "api_path": "exec",
  "args": ["pyGObject-eval", ["2 + 2"]]
}
```

**Result**: Returns `"4"` - the actual result of the Python expression.

## Important Notes

### String Escaping
- Use single quotes inside double quotes: `["print('hello world')"]`
- Or escape double quotes: `["print(\"hello world\")"]`
- Python code must be properly escaped as a JSON string

### PyGObject Procedure Types
- **`pyGObject-console`**: Executes Python code and returns what it prints, one string per
  code string.
- **`pyGObject-eval`**: Evaluates Python expressions and returns each value as a string
  (`str(value)`). Expressions see the variables earlier commands set. `"python-fu-eval"`
  works too.
- Any other mode runs code like `pyGObject-console`.

### Return Values
- **pyGObject-console**: Returns command output on success, error messages on failure
- **pyGObject-eval**: Returns each expression's value as a string (`str(value)`)
- Print statements from pyGObject-console are returned in MCP response
- Errors will return error messages or exception details. If a code string raises, the
  strings before it have run, but their output isn't returned, and the rest don't run.

### Limitations
- Commands execute in GIMP's PyGObject environment
- Access to GIMP's Python API and loaded modules

## GIMP 3.0 API Findings

### Working Methods
- **`Gimp.get_images()`**: Returns a list of currently open images
  ```python
  images = Gimp.get_images()  # Returns list of Image objects
  ```

- **`image.get_layers()`**: Gets layers from an image object
  ```python
  layers = image.get_layers()  # Returns list of Layer objects
  ```

- **`image.get_selected_layers()`**: Gets the selected layers of an image (GIMP 3 has
  no `get_active_layer()`)
  ```python
  selected = image.get_selected_layers()  # Returns a list of Layer objects
  layer = (selected or image.get_layers())[0]  # what the tools use by default
  ```

- **Get foreground color** 
  ```python
    fg_color = Gimp.context_get_foreground(); 
    print(f'Current foreground: {fg_color}'); 
    print(type(fg_color))
  ```
  
- **Set foreground color** 
  ```python
    from gi.repository import Gegl; 
    black_color = Gegl.Color.new('black'); 
    Gimp.context_set_foreground(black_color); 
    print('Foreground color set to black')`
  ```
  
 - **Basic object access**:
  ```python
  images = Gimp.get_images()
  image = images[0]  # Get first image
  layers = image.get_layers()
  layer = layers[0]  # Get first layer
  ```

- **Draw a line**:
  ```python
Gimp.pencil(Gimp.get_images().get_layers()[0], [0, 0, 200, 200])
Gimp.displays_flush()
    ```

- **Draw a filled ellipse**: 
  ```python
  Gimp.Image.select_ellipse(image, Gimp.ChannelOps.REPLACE, 100, 100, 30, 20)
  Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND)
  Gimp.Selection.none(image)
  Gimp.displays_flush()
  ```

- **Paint curve with paintbrush**:
  ```python
  Gimp.paintbrush_default(drawable, [50.0, 50.0, 150.0, 200.0, 250.0, 50.0, 350.0, 200.0])
  Gimp.displays_flush()
  ```

- **Draw bezier curve**:
  ```python
  path = Gimp.Path.new(image, 'my_bezier_path')
  image.insert_path(path, None, 0)
  stroke_id = path.bezier_stroke_new_moveto(100, 100)
  path.bezier_stroke_cubicto(stroke_id, 150, 50, 250, 150, 300, 100)
  Gimp.Drawable.edit_stroke_item(drawable, path)
  Gimp.Selection.none(image)
  Gimp.displays_flush()
  ```

- **Create new image**:
  ```python
  image = Gimp.Image.new(350, 800, Gimp.ImageBaseType.RGB)
  layer = Gimp.Layer.new(image, 'Background', 350, 800, Gimp.ImageType.RGB_IMAGE, 100, Gimp.LayerMode.NORMAL)
  image.insert_layer(layer, None, 0)
  drawable = layer
  white_color = Gegl.Color.new('white')
  Gimp.context_set_background(white_color)
  Gimp.Drawable.edit_fill(drawable, Gimp.FillType.BACKGROUND)
  Gimp.Display.new(image)
  ```

### Important Tips
- When filling layers with color, ensure layer has alpha channel using `Gimp.Layer.add_alpha()`
- Use `Gimp.Drawable.fill()` for reliable full-layer fills
- Build colors from hex, e.g. `Gegl.Color.new("#ff8000")`: Gegl reads `rgb(...)`/`rgba(...)` values as linear, so `rgb(255, ...)` clamps to white
- After drawing operations, always call `Gimp.displays_flush()`
- After selection operations for drawing, unselect with `Gimp.Selection.none(image)`
- Use `from gi.repository import Gio` for file operations: `Gio.File.new_for_path(path)`

### Non-Working Methods (GIMP 3.0 Changes)
- **`Gimp.get_active_image()`**: ❌ Does not exist
- **`Gimp.list_images()`**: ❌ Does not exist  
- **`Gimp.get_active_layer()`**: ❌ Does not exist, nor does `image.get_active_layer()` (use `image.get_selected_layers()` or `image.get_layers()` instead)
- **`from gimpfu import *`**: ❌ gimpfu module not available in GIMP 3.0
- **`Gimp.file_new_for_path()`**: ❌ Use `Gio.File.new_for_path()` instead

### API Structure Insights
- GIMP 3.0 uses GObject Introspection (gi.repository.Gimp)
- PDB object type: `<class 'gi.repository.Gimp.PDB'>`
- Image objects: `<Gimp.Image object at 0x... (GimpImage at 0x...)>`
- Layer objects: `<Gimp.Layer object at 0x... (GimpLayer at 0x...)>`
- The API has significantly changed from GIMP 2.x to 3.0
- Colors are created with `Gegl.Color.new("#ff8000")`. Use hex: besides hex, `Gegl.Color.new()`
  knows only the 16 basic HTML color names and `transparent`/`none`, turns any other name
  (such as `orange`) into cyan without an error, and reads `rgb(...)` strings as linear values
- File objects use Gio library: `from gi.repository import Gio`

### Tested Working Examples

### Tested Working Example
- **Get layers** 
```json
{
  "api_path": "exec",
  "args": ["pyGObject-console", ["images = Gimp.get_images(); image = images[0]; layers = image.get_layers(); print(f'Found {len(images)} images with {len(layers)} layers')"]]
}
```
- **draw a diagonal line from [0,200] to [200,0]** 
```json
{
  "api_path": "exec",
  "args": ["pyGObject-console", [
    "from gi.repository import Gimp",
    "images = Gimp.get_images()", 
    "image = images[0]", 
    "layers = image.get_layers()", 
    "layer = layers[0]", 
    "drawable = layer",
    "Gimp.context_set_brush_size(2.0)",
    "Gimp.pencil(drawable, [0, 200, 200, 0])",
    "Gimp.displays_flush()"
  ]]
}
```

#### Initialize Working Context
```json
{
  "api_path": "exec",
  "args": ["pyGObject-console", [
    "images = Gimp.get_images()",
    "image1 = images[0]",
    "layers = image1.get_layers()",
    "layer1 = layers[0]",
    "drawable1 = layer1"
  ]]
}
```

## MCP Image Export Integration

### Direct Image Access
The GIMP MCP server now provides dedicated tools for image export that return MCP-compliant Image objects:

#### Using `get_image_bitmap()`
```python
# This returns an Image object that Claude can directly process
image = get_image_bitmap()

**Purpose:** Get the current image as a base64-encoded PNG bitmap with support for region extraction and scaling

**Parameters:**
- `image_index` (integer, optional): Index of the image to capture as `list_images` numbers it (default 0); the snapshot renders the visible composite, layer filters included and tinted by any visible channel such as Quick Mask, and returns an error when no layer is visible
- `max_width` (integer, optional): Maximum width for scaling the full image, or a region without its own bounds (center inside), at least 1
- `max_height` (integer, optional): Maximum height for scaling the full image, or a region without its own bounds (center inside), at least 1
- `region` (object, optional): Rectangle to extract, with integer keys:
  - `origin_x`, `origin_y`: Top-left corner, at least 0 (required with `region`)
  - `width`, `height`: Size of the rectangle, at least 1 (required with `region`)
  - `max_width`, `max_height` (optional): Bounds for scaling the extracted region (center inside), at least 1

**Usage Modes:**
1. **Full Image:** No parameters - returns full image
2. **Full Image Scaled:** `max_width` and/or `max_height` - scales full image to fit within bounds
3. **Region Extract:** `region` with `origin_x`, `origin_y`, `width`, `height` - extracts specific region
4. **Region Extract + Scale:** `region` also with `max_width` and/or `max_height` - extracts and scales

**Scaling Behavior:** All scaling uses "center inside" logic, preserving aspect ratio without cropping or distortion. Bounds only shrink: an image or region already within them is returned at its own size, never enlarged. A bound given alone limits only its own dimension. A region with either bound of its own ignores the top-level bounds.

**Response Format:**
```json
{
  "status": "success",
  "results": {
    "image_data": "<base64-encoded-png-data>",
    "format": "png", 
    "width": 800,
    "height": 600,
    "original_width": 1920,
    "original_height": 1080,
    "encoding": "base64",
    "processing_applied": {
      "region_extracted": true,
      "scaled": true,
      "region_coords": {
        "x": 100,
        "y": 100,
        "w": 400,
        "h": 300
      }
    }
  }
}
```

#### Using `get_image_metadata()`
```python
# Fast metadata retrieval without bitmap transfer
metadata = get_image_metadata()

# Example response structure:
{
  "basic": {
    "width": 1920,
    "height": 1080,
    "base_type": "RGB",
    "precision": "U8_NON_LINEAR",
    "resolution_x": 72.0,
    "resolution_y": 72.0,
    "is_dirty": true
  },
  "structure": {
    "num_layers": 3,
    "num_channels": 0,
    "num_paths": 1,
    "layers": [
      {
        "name": "Background",
        "visible": true,
        "opacity": 100.0,
        "width": 1920,
        "height": 1080,
        "has_alpha": false,
        "is_group": false,
        "layer_type": "RGB",
        "blend_mode": "NORMAL"
      }
    ],
    "channels": [],
    "paths": [
      {
        "name": "Path 1",
        "visible": true,
        "num_strokes": 2
      }
    ]
  },
  "file": {
    "path": "/home/user/image.xcf",
    "basename": "image.xcf"
  }
}
```

`layer_type` is the layer's pixel format: `RGB`, `RGBA`, `GRAY`, `GRAYA`, `INDEXED` or
`INDEXEDA`. `RGB` and `RGBA` differ only in the alpha channel, so `RGB` there means "RGB
without alpha"; `basic.base_type` is the image's color mode (`RGB`, `Grayscale` or `Indexed`)
and says nothing about alpha. `blend_mode` uses the names `create_layer` and
`set_layer_properties` take: 16 common names (`NORMAL`, `HARD_LIGHT`, ...) and GIMP's other
layer modes by name (`ADDITION`, `SUBTRACT`, `NORMAL_LEGACY`, ...). See
[Blend mode names](#blend-mode-names) for the full list.

#### Blend mode names
`create_layer` and `set_layer_properties` take these `blend_mode` names. They are GIMP's own
nicks for `Gimp.LayerMode`, in upper case with `-` written as `_`, and are matched ignoring case,
with spaces or hyphens for underscores. `list_layers` reports a layer's mode under the same name.

- Common names (16): `NORMAL`, `MULTIPLY`, `SCREEN`, `OVERLAY`, `DARKEN`, `LIGHTEN`, `DODGE`,
  `BURN`, `HARD_LIGHT`, `SOFT_LIGHT`, `DIFFERENCE`, `HUE`, `SATURATION`, `COLOR`, `LUMINOSITY`,
  `DISSOLVE`. Each is also taken under GIMP's nick (`DARKEN_ONLY`, `LIGHTEN_ONLY`, `HARDLIGHT`,
  `SOFTLIGHT`, `HSV_HUE`, `HSV_SATURATION`, `HSL_COLOR`, `HSV_VALUE`).
- Other modes: `ADDITION`, `SUBTRACT`, `DIVIDE`, `GRAIN_EXTRACT`, `GRAIN_MERGE`, `VIVID_LIGHT`,
  `PIN_LIGHT`, `LINEAR_LIGHT`, `HARD_MIX`, `EXCLUSION`, `LINEAR_BURN`, `LUMA_DARKEN_ONLY`,
  `LUMA_LIGHTEN_ONLY`, `LUMINANCE`, `COLOR_ERASE`, `ERASE`, `MERGE`, `SPLIT`, `LCH_HUE`,
  `LCH_CHROMA`, `LCH_COLOR`, `LCH_LIGHTNESS`.
- Legacy modes: `NORMAL_LEGACY`, `MULTIPLY_LEGACY`, `SCREEN_LEGACY`,
  `DIFFERENCE_LEGACY`, `ADDITION_LEGACY`, `SUBTRACT_LEGACY`,
  `DARKEN_ONLY_LEGACY`, `LIGHTEN_ONLY_LEGACY`, `HSV_HUE_LEGACY`, `HSV_SATURATION_LEGACY`,
  `HSL_COLOR_LEGACY`, `HSV_VALUE_LEGACY`, `DIVIDE_LEGACY`, `DODGE_LEGACY`, `BURN_LEGACY`,
  `HARDLIGHT_LEGACY`, `SOFTLIGHT_LEGACY`, `GRAIN_EXTRACT_LEGACY`, `GRAIN_MERGE_LEGACY`.
- `PASS_THROUGH` only works on a layer group. `set_layer_properties` returns GIMP's error for any
  other layer, and `create_layer` returns an error because GIMP would create a `NORMAL` layer.

GIMP refuses these modes on a layer, so both tools reject them with an error and leave the image
alone: `BEHIND`, `BEHIND_LEGACY`, `COLOR_ERASE_LEGACY`, `OVERLAY_LEGACY`, `REPLACE`, `OVERWRITE`. `OVERLAY_LEGACY` is refused
because GIMP 3.2 treats it as `SOFTLIGHT_LEGACY`; use that. (The filter tools
take `REPLACE`; see `add_filter`.)

`LUMINOSITY` is HSV Value (`HSV_VALUE`). `LUMINANCE` is GIMP's separate Luminance mode, a
different one; GIMP 3.2 renamed its old `LUMINOSITY` to `LUMINANCE`, and this tool kept
`LUMINOSITY` for HSV Value.

#### Using `get_gimp_info()`
```python
# Get comprehensive GIMP environment information
gimp_info = get_gimp_info()

# Example response structure:
{
  "version": {
    "version_method": "3.1.4",
    "detected_version": "3.1.4",
    "available_version_attributes": ["version"],
    "gimp_module_type": "<class 'gi.module.Gimp'>"
  },
  "directories": {
    "user_directory": "/home/user/.config/GIMP/3.1",
    "system_data_directory": "/usr/share/gimp/3.1", 
    "plugin_directory": "/usr/lib/gimp/3.1/plug-ins",
    "available_directory_methods": ["directory", "data_directory", "plug_in_directory"]
  },
  "session": {
    "num_open_images": 2,
    "has_open_images": true,
    "open_image_files": [
      {
        "index": 0,
        "width": 1920,
        "height": 1080,
        "base_type": "RGB",
        "path": "/home/user/photo.jpg",
        "is_dirty": false
      }
    ]
  },
  "pdb": {
    "available": true,
    "sample_procedures": [
      {"name": "file-png-export", "available": true},
      {"name": "gimp-image-new", "available": true}
    ]
  },
  "context": {
    "foreground_color": {"color_hex": "#000000", "color_rgb": [0, 0, 0], "alpha": 255},
    "background_color": {"color_hex": "#ffffff", "color_rgb": [255, 255, 255], "alpha": 255},
    "brush_size": 20.0
  },
  "capabilities": {
    "has_python_console": true,
    "mcp_server_running": true,
    "supports_image_export": true,
    "supports_metadata_export": true,
    "supports_gimp_info": true,
    "api_version": "3.0+",
    "gimp_module_attributes": 127,
    "gimp_methods": ["Brush", "Channel", "Context", "Display", "Drawable"],
    "available_modules": [
      {"name": "gi.repository.Gimp", "available": true},
      {"name": "gi.repository.Gegl", "available": true}
    ]
  },
  "system": {
    "platform": "Linux-6.2.0-generic-x86_64",
    "python_version": "3.11.4",
    "environment_vars": {
      "HOME": "/home/user",
      "USER": "user"
    }
  }
}
```

#### When to Use Each Tool
- **`get_image_bitmap()`**: When you need to visually analyze or process the actual image
- **`get_image_metadata()`**: When you need image properties for decision making, validation, or information display
- **`get_gimp_info()`**: When you need environment information for troubleshooting, capability detection, or optimal support

## Plugin Architecture

### MCP over HTTP
MCP clients use `http://localhost:9877/mcp` (Streamable HTTP). The plug-in answers `POST`
requests of MCP 2026-07-28, and of the versions with an `initialize` handshake (2024-11-05 to
2025-11-25), as JSON. A tool call that takes longer than 10 s is answered as an event stream,
with a `notifications/progress` every 15 s if the client sent a progress token. Requests whose
`Host` or `Origin` isn't this machine are refused, so web pages can't use the server.

### JSON Commands
Scripts can send commands to the same port without MCP, as the uvx servers up to 0.12 did. The
plug-in tells the two apart by the first byte of a connection.

- **Host**: localhost
- **Port**: 9877 (default)
- **Transport**: TCP socket
- **Requests**: one JSON object each, ending with a newline (a request without the
  newline is accepted too)
- **Replies**: one JSON object per request, in order, each followed by a newline
- **Auto-disconnect**: after replying, the plug-in closes the connection once every request
  that has already arrived is answered. Requests sent in one write usually arrive
  together, but TCP doesn't promise it, and one that arrives after the close is lost. It
  can also cost the reply before it: closing a connection with unread input makes the
  system reset it, and the client may lose a reply it hasn't read yet. To
  send several requests on one connection reliably, send `disable_auto_disconnect` (a bare
  line, not JSON) first. The connection then stays open until the client closes it or
  sends nothing for 300 s.
  This applies only to that connection.
- **One command at a time**: a request that arrives while another connection's command is
  running waits for it. If the client has closed the connection by the time the request's
  turn comes, the request is dropped and never runs: a caller that gave up waiting must be
  able to retry without the change being applied twice. (A client that sends 1 MiB or
  more while its request waits may have it run anyway.) Requests sent together on one
  connection are checked only when one has to wait for another connection's command, not
  while they wait for each other, so a client that may give up should send one request per
  connection. Closing only the sending side (`shutdown(SHUT_WR)`)
  looks the same to the plug-in, so a client that does it gets no reply to a request that
  had to wait; keep the connection open until the reply arrives.
- **Errors**: a line that isn't JSON or UTF-8, a JSON value that isn't an object, other
  text after the object on its line (if it arrives together with the object; a complete
  object is run as soon as it has arrived), or a request left unfinished for 30 s or by
  the client closing its end, gets a
  `{"status": "error", "error": "Malformed request: ..."}` reply, and the connection is
  closed: nothing sent after it runs. A connection with no request for 300 s is
  closed.

### Command Types
1. **`"get_image_bitmap"`**: Direct bitmap export
2. **`"disable_auto_disconnect"`**: Keep this connection open for more requests
3. **JSON with `"cmds"`**: Execute command array
4. **JSON with `"params"`**: Structured API calls

### Error Handling
- Multiple export fallback methods
- Robust error reporting with tracebacks
- Graceful handling of missing procedures
- Property name flexibility for different GIMP versions

## Potential Use Cases
- Execute GIMP automation scripts
- Test GIMP Python API functions
- Batch process images
- Create custom GIMP tools and filters
- Debug GIMP Python scripts
