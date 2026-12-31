"""Guard descriptor 1 before importing the MCP SDK or any native libraries."""
from contextlib import contextmanager
import os
import sys

os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')


def run_with_stdio_guard(main, *, default_root=None):
    """Run the supplied entry point with fd 1 reserved exclusively for stdio MCP."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    options, _ = parser.parse_known_args()
    if options.transport == "streamable-http" or any(arg in {"-h", "--help"} for arg in sys.argv[1:]):
        return main(default_root=default_root)

    with protected_stdout() as protocol_output:
        return main(default_root=default_root, protocol_output=protocol_output)


@contextmanager
def protected_stdout():
    """Reserve the original pipe for JSON-RPC, including during deferred imports."""
    original_stdout = sys.stdout
    original_stdout.flush()
    with os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n") as protocol_output:
        os.dup2(sys.stderr.fileno(), 1)
        sys.stdout = sys.stderr
        try:
            yield protocol_output
        finally:
            original_stdout.flush()
            os.dup2(protocol_output.fileno(), 1)
            sys.stdout = original_stdout
