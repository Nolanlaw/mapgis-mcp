"""Absolute curve PostScript destinations for the two native renderers."""
from pathlib import Path
import tempfile

from ..foundation import BridgeError


def postscript_path(alias, name):
    # The DLL can switch cwd to its installation's sample directory. Keep the
    # destination absolute. A mapped TEMP drive may be much shorter than the
    # canonical directory used to create and verify the owned junction.
    if not alias.path.is_absolute() or Path(name).name != name or name in ('', '.', '..'):
        raise BridgeError('PLOT_OUTPUT_PATH: an absolute owned directory and a filename are required')
    target = alias.path / name
    parent = Path(tempfile.gettempdir())
    shorter = parent / alias.path.name
    if (parent.is_absolute() and len(str(shorter)) < len(str(alias.path))
            and shorter.is_dir() and shorter.samefile(alias.path)):
        target = shorter / name
    return str(target)
