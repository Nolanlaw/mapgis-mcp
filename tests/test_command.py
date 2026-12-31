"""The mapgis-mcp command: what it finds, remembers and prints."""
import json
import sys

import pytest

from mapgis_agent import command


@pytest.fixture
def installed(tmp_path):
    folder = tmp_path / 'MapGIS 6.7'
    (folder / 'program').mkdir(parents=True)
    (folder / command.EDITOR).write_bytes(b'')
    return folder


def by_hand(monkeypatch, capsys, root, *options):
    """Run the command the way a person does in a terminal."""
    monkeypatch.setenv('MAPGIS_MCP_ROOT', str(root))
    monkeypatch.delenv('MAPGIS_HOME', raising=False)
    monkeypatch.setattr(command, 'find_mapgis', lambda: None)
    monkeypatch.setattr(sys, 'argv', ['mapgis-mcp', *map(str, options)])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, 'reconfigure', lambda **_: None, raising=False)
    command.main()
    return capsys.readouterr().out


def test_folder_and_permission_are_remembered(monkeypatch, capsys, tmp_path, installed):
    root = tmp_path / 'work'
    assert '--mapgis' in by_hand(monkeypatch, capsys, root, '--native')
    assert 'may use MapGIS' in by_hand(monkeypatch, capsys, root, '--mapgis', installed)
    assert 'may use MapGIS' in by_hand(monkeypatch, capsys, root)
    config = json.loads((root / 'config.local.json').read_text(encoding='utf-8'))
    assert config['mapgis_installation'] == str(installed)
    assert all(config[key] is True for key in command.NATIVE)
    assert 'may use MapGIS' not in by_hand(monkeypatch, capsys, root, '--no-native')
    config = json.loads((root / 'config.local.json').read_text(encoding='utf-8'))
    assert not any(config[key] for key in command.NATIVE)


def test_another_results_folder_is_part_of_the_printed_command(monkeypatch, capsys, tmp_path):
    chosen = tmp_path / '我的 地图'
    shown = by_hand(monkeypatch, capsys, tmp_path / 'work', '--root', chosen)
    assert f'--root "{chosen}"' in shown
    server = json.loads(shown[shown.index('{'):shown.rindex('}') + 1])['mcpServers']['mapgis']
    assert server['args'][-2:] == ['--root', str(chosen)]


def test_a_moved_installation_is_searched_again(monkeypatch, tmp_path, installed):
    command.configure(tmp_path, installed)
    installed.rename(tmp_path / 'moved')
    monkeypatch.setattr(command, 'find_mapgis', lambda: tmp_path / 'moved')
    assert command.configure(tmp_path)['mapgis_installation'] == str(tmp_path / 'moved')
