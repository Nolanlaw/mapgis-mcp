# MapGIS MCP

**Let your AI read, check and edit MapGIS maps**

**English** · [中文](README.md)

![The AI found overlapping rock units on a 1:50,000 geological map and marked the place](docs/images/overview.en.png)

[![Install test](https://github.com/Nolanlaw/mapgis-mcp/actions/workflows/install.yml/badge.svg)](https://github.com/Nolanlaw/mapgis-mcp/actions/workflows/install.yml) [![Licence](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE) ![Windows 10 | 11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4)

Works directly with the point, line and area files of MapGIS 6.7 (`.WT`, `.WL`, `.WP`): find overlaps, verify coordinate systems, check legends and codes, change attributes and styles, and pass the result to ArcGIS Pro, CorelDRAW or Surpac. **Most of it does not need MapGIS to be installed.**

## Things you can ask

- “Check `D:\maps\geology.WP` for overlaps and gaps and mark them on the map.”
- “Do these files use the same coordinate system? Which CGCS2000 zone and central meridian?”
- “Give the areas coded J2x the colour from the legend and save a copy.”
- “Draw a cross-section and logs from `holes.csv`.”
- “Compare the map before and after editing and list the changes.”
- “Export these three files so that ArcGIS Pro can open them.”

<a id="install"></a>

## Install

You need 64-bit Windows 10 or 11. MapGIS 6.7 is optional and only used for its native functions.

**The easy way: let your AI install it.** Send this to Claude Code, Codex or any other AI that can run commands:

```text
Install mapgis-mcp for me and connect it to yourself. Instructions:
https://github.com/Nolanlaw/mapgis-mcp#install
```

**Doing it yourself takes a few steps.** Press the `Win` key, type `cmd` and press Enter to open the Command Prompt.

**1.** Install [uv](https://docs.astral.sh/uv/). It takes care of Python for you. Then close the window and open a new one.

```bat
winget install astral-sh.uv
```

**2.** Install mapgis-mcp. Again, open a new window afterwards.

```bat
uv tool install --python 3.12 https://github.com/Nolanlaw/mapgis-mcp/archive/refs/heads/main.zip
uv tool update-shell
```

**3.** Run it once. It says that it is installed and prints the line for your AI app.

```bat
mapgis-mcp
```

If you have MapGIS 6.7 and want the AI to operate it, run:

```bat
mapgis-mcp --native
```

Once is enough. It remembers this, and the settings of your AI app stay as they are. If it does not find MapGIS, it tells you how to name the folder. `mapgis-mcp --no-native` turns it off again.

**4.** Connect your AI app:

| AI app | How |
| --- | --- |
| Claude Code | Run the printed `claude mcp add …` line |
| Codex | Run the printed `codex mcp add …` line |
| Claude Desktop | Settings → Developer → Edit Config, paste the printed JSON, save, then quit from the tray and open it again |
| Cursor | Paste the JSON into `%USERPROFILE%\.cursor\mcp.json` |
| VS Code | `Ctrl+Shift+P` → **MCP: Add Server** → **Command (stdio)**, enter the full path of the `.exe` that was printed |

If the file already lists other servers, add only the inner entry to `mcpServers`. The JSON looks like this:

```json
{
  "mcpServers": {
    "mapgis": {
      "command": "C:\\Users\\you\\.local\\bin\\mapgis-mcp.exe"
    }
  }
}
```

Start a new chat and ask: **“Check the environment of the MapGIS tool”** If you get an answer, you are ready.

<details>
<summary>For an AI doing the installation</summary>

Outside an interactive window `mapgis-mcp` starts as an MCP server and prints nothing, so connect it directly. Use the folder shown by `uv tool dir --bin` and write the full path:

```bat
claude mcp add --scope user mapgis -- "C:\Users\you\.local\bin\mapgis-mcp.exe"
codex mcp add mapgis -- "C:\Users\you\.local\bin\mapgis-mcp.exe"
```

`--native` from above can also go at the end of these two lines.

winget asks about its terms on first use, `--accept-source-agreements --accept-package-agreements` answers that. `mapgis-mcp --version` confirms the installation.

</details>

## What it can do

| Area | Details |
| --- | --- |
| **Reading and writing** | Geometry, attributes and styles of points, lines and areas. Changes are made on a copy and verified before they are written |
| **Checks** | Overlaps, gaps, dangling lines, coordinate systems, legends and codes (GB/T 958-2015, DZ/T 0179-2025), overlapping labels |
| **Map making** | Maps from GeoJSON and CSV, drill hole sections and logs, label placement, sheet edge matching |
| **Comparison** | Record by record and pixel by pixel, with a picture of the differences |
| **Exchange** | ArcGIS Pro (`.gpkg`), Surpac (`.str`), CorelDRAW (DXF, SVG), QGIS, GeoSciML |
| **With MapGIS 6.7** | Creates `.MPJ` projects and exports PDF and TIFF with MapGIS’s own plotting |

## Good to know

- Original files are never overwritten. Results go to new files in `%LOCALAPPDATA%\mapgis-mcp\deliverables`, and `--root` chooses another folder.
- If a file does not say which coordinate system it uses, the tool reports “unknown” and does not guess.
- Exporting PDF, TIFF or JPEG pictures needs the free 64-bit [Ghostscript](https://ghostscript.com/releases/gsdnld.html).
- Tested with MapGIS 6.7. Other versions are untested.
- Text, numbers and previews that the AI reads become part of the chat and go to your AI provider. The tool itself runs on your computer and uploads nothing on its own. Check whether that is allowed before you use it with confidential files.

## Troubleshooting

<details>
<summary>“'mapgis-mcp' is not recognized as an internal or external command”</summary>

Close the Command Prompt and open a new one. If that does not help, run `uv tool update-shell` and open another new window, or restart the computer.

</details>

<details>
<summary>Smart App Control blocks the program</summary>

Install and start it through Python itself:

```bat
winget install Python.Python.3.12
```

Open a new window, then run:

```bat
py -3.12 -m pip install https://github.com/Nolanlaw/mapgis-mcp/archive/refs/heads/main.zip
py -3.12 -m mapgis_agent
```

The last line prints how to connect your AI app.

</details>

<details>
<summary>The AI cannot find the tool</summary>

Restart the AI app after changing its settings, then start a new chat. In Claude Code, `/mcp` shows the connection.

</details>

Still stuck? [Open an issue](https://github.com/Nolanlaw/mapgis-mcp/issues) with the error message and the output of `mapgis-mcp --version`.

## Update and remove

```bat
uv tool upgrade mapgis-mcp
uv tool uninstall mapgis-mcp
```

The first line updates, the second removes. Quit your AI app first, otherwise Windows reports that a file is in use.

When you remove it, delete its entry from the AI app too, for example with `claude mcp remove --scope user mapgis`. Settings and records are in `%LOCALAPPDATA%\mapgis-mcp`, delete that folder if you no longer need them.

## More

How it works: your AI app calls this tool through [MCP](https://modelcontextprotocol.io), a Python program on your machine reads the files, and native functions use the MapGIS on your computer.

Documentation: [Capabilities](docs/CAPABILITIES.md) · [Using MapGIS itself](docs/NATIVE.md) · [Databases](docs/DATABASES.md) · [Validation](docs/VALIDATION.md) · [Sources](docs/SOURCES.md) · [Changelog](CHANGELOG.md)

Released under the [Apache 2.0](LICENSE) licence. This is an independent project, not affiliated with or endorsed by Zondy Cyber (MapGIS). Product names belong to their owners.
