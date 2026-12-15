"""Bundle the standard-library target package for one in-memory invocation.

The bundle recreates the shared records and runtime as in-memory
modules inside an isolated (`-I -S`) interpreter on the target, so
the runtime's own imports resolve without installing anything there.
"""

import functools
import pathlib

from dotfleet import contract, target_runtime

_VERSION_CHECK = (
    "if sys.version_info < (3, 12):\n"
    "    raise SystemExit('dotfleet target runtime requires Python 3.12 or newer; '"
    "                       + sys.executable + ' is Python '"
    "                       + '.'.join(map(str, sys.version_info[:3])))\n"
)
RUNTIME_LOADER = (
    "import sys\n"
    + _VERSION_CHECK
    + "exec(sys.stdin.buffer.read(int(sys.argv[1])), {'__name__': '__main__'})\n"
)
_BOOTSTRAP_SOURCE = (
    "import os, sys\n"
    + _VERSION_CHECK
    + "os.execve(sys.executable, "
    + f"[sys.executable, '-I', '-S', '-c', {RUNTIME_LOADER!r}, sys.argv[1]], "
    + "{'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})\n"
)
RUNTIME_BOOTSTRAP = f"exec({_BOOTSTRAP_SOURCE!r})"


# Let Python resolve relative imports and decide module order. The finder
# only handles the bundled names while the private package is imported.
_IMPORT = """
import sys
from importlib.machinery import ModuleSpec

class Bundle:
    def find_spec(self, name, path, target=None):
        if name in sources:
            return ModuleSpec(name, self, is_package=name in packages)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = module.__name__
        exec(compile(sources[name], '<' + name + '>', 'exec'), module.__dict__)

bundle = Bundle()
sys.meta_path.insert(0, bundle)
try:
    from dotfleet import target_runtime as engine
finally:
    sys.meta_path.remove(bundle)
"""


@functools.cache
def runtime_library() -> bytes:
    """Stream a self-contained package with `engine` for a driver."""
    sources = {"dotfleet": ""}
    packages = ["dotfleet"]
    for package in (contract, target_runtime):
        packages.append(package.__name__)
        root = pathlib.Path(package.__file__).parent
        for path in sorted(root.glob("*.py")):
            suffix = "" if path.stem == "__init__" else f".{path.stem}"
            sources[package.__name__ + suffix] = path.read_text(encoding="utf-8")
    return (f"packages = {packages!r}\nsources = {sources!r}\n" + _IMPORT).encode()


def runtime_content() -> bytes:
    return runtime_library() + b"raise SystemExit(engine.main())\n"
