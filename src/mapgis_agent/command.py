"""The `mapgis-mcp` command: choose a workspace, remember the MapGIS folder, start the server."""
import json
import os
from pathlib import Path
import sys

NAME = 'mapgis-mcp'
CLIENT_KEY = 'mapgis'
EDITOR = 'program/mdiedit6x.exe'
FOLDERS = ('MapGIS67', 'MAPGIS67', 'MapGIS6.7', 'MapGIS 6.7', 'MapGIS', 'MAPGIS')
NATIVE = ('native_backend_legacy_dep_compatibility', 'native_general_private_ui', 'native_volume_private_ui')


def default_root():
    configured = os.environ.get('MAPGIS_MCP_ROOT')
    return Path(configured or Path(os.environ.get('LOCALAPPDATA') or Path.home()) / NAME)


def find_mapgis():
    """Look for a MapGIS 6.7 installation in the usual folders on local drives."""
    for drive in 'CDEFGH':
        for parent in ('', 'Program Files/', 'Program Files (x86)/'):
            for folder in FOLDERS:
                candidate = Path(f'{drive}:/{parent}{folder}')
                if (candidate / EDITOR).is_file():
                    return candidate
    return None


def installation(value):
    """Accept the installation folder, its program folder or the editor executable."""
    path = Path(value)
    if path.name.casefold() == 'mdiedit6x.exe':
        path = path.parent.parent
    elif path.name.casefold() == 'program':
        path = path.parent
    if not (path / EDITOR).is_file():
        sys.exit(f'MapGIS 6.7 was not found at {value}. Pass the folder that contains {EDITOR}.\n'
                 f'这里没有 MapGIS 6.7。请写包含 {EDITOR} 的那个文件夹。')
    return path


def take(args, name):
    """Remove one option and its value from the argument list."""
    if name in args and args.index(name) + 1 < len(args):
        index = args.index(name)
        value = args[index + 1]
        del args[index:index + 2]
        return value
    return None


def configure(root, chosen=None, native=None):
    """Remember the MapGIS folder and whether the AI may use MapGIS itself. None keeps the earlier choice."""
    path = root / 'config.local.json'
    current = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    wanted = dict(current)
    if chosen:
        wanted['mapgis_installation'] = str(installation(chosen))
    elif not (Path(wanted.get('mapgis_installation') or '.') / EDITOR).is_file() and (found := find_mapgis()):
        wanted['mapgis_installation'] = str(found)
    if native is not None:
        wanted.update(dict.fromkeys(NATIVE, native))
    if wanted != current:
        path.write_text(json.dumps(wanted, ensure_ascii=False, indent=2), encoding='utf-8')
    return wanted


def _welcome(version, config, *options):
    """Started by hand in a terminal: confirm the install and show how to connect an AI app."""
    command = [sys.argv[0] + ("" if sys.argv[0].lower().endswith(".exe") else ".exe")]
    if not os.path.isfile(command[0]):
        command = [sys.executable, "-m", __package__]
    command += options
    server = {"command": command[0]} | ({"args": command[1:]} if command[1:] else {})
    line = " ".join(part if part.startswith("-") else f'"{part}"' for part in command)
    sys.stdout.reconfigure(errors="replace")
    print(f"{NAME} {version} is installed and working. / 安装成功。")
    folder = config.get('mapgis_installation')
    if folder and config.get(NATIVE[0]) is True:
        print(f"The AI may use MapGIS 6.7 in {folder}. / AI 可以操作这里的 MapGIS 6.7。")
    elif folder:
        print(f"MapGIS 6.7: {folder}")
        print(f"To let the AI use it, run once: {NAME} --native / 想让 AI 操作它，就运行一次这个命令。")
    elif config.get(NATIVE[0]) is True:
        print(f'\nMapGIS 6.7 was not found. Run this once with your folder / 没有找到 MapGIS 6.7，把文件夹换成你的，运行一次：')
        print(f'  {NAME} --native --mapgis "D:\\MapGIS67"')
    print("\nConnect your AI app: run the line for it, or paste the JSON into its MCP settings.")
    print("连接 AI 软件：运行对应的一行，或者把 JSON 粘贴到它的 MCP 设置里。\n")
    print(f"Claude Code:  claude mcp add --scope user {CLIENT_KEY} -- {line}")
    print(f"Codex:        codex mcp add {CLIENT_KEY} -- {line}\n")
    print(json.dumps({"mcpServers": {CLIENT_KEY: server}}, indent=2, ensure_ascii=False))
    print(f"\nhttps://github.com/Nolanlaw/{NAME}#install")


HELP = f'''Usage: {NAME} [options]

Without options in a terminal it prints how to connect an AI app. An AI app starts it as an MCP server.

  --native          let the AI use MapGIS 6.7 itself, not just the files (remembered)
  --no-native       files only again
  --mapgis FOLDER   MapGIS 6.7 installation, if it is not found by itself (remembered)
  --root FOLDER     where results and records are kept (default: %LOCALAPPDATA%\\{NAME})
  --version         print the version'''


def main():
    args = sys.argv[1:]
    from . import __version__

    if args in (['--version'], ['-V']):
        print(NAME, __version__)
        return
    if args in (['--help'], ['-h']):
        print(HELP)
        return
    place = take(args, '--root')
    root = Path(place or default_root()).absolute()
    chosen = take(args, '--mapgis') or os.environ.get('MAPGIS_HOME')
    native = False if '--no-native' in args else True if '--native' in args else None
    args = [arg for arg in args if arg not in ('--native', '--no-native')]
    root.mkdir(parents=True, exist_ok=True)
    config = configure(root, chosen, native)
    if not args and sys.stdin is not None and sys.stdin.isatty():
        _welcome(__version__, config, *(['--root', str(root)] if place else []))
        return
    if '--surface' not in args and not os.environ.get('MAPGIS_MCP_SURFACE'):
        args += ['--surface', 'hybrid']
    sys.argv[1:] = args
    from . import _mcp_main

    _mcp_main(default_root=root)
