"""Load only StratHive's worker package into the isolated component interpreter."""
import importlib.util
from pathlib import Path
import runpy
import sys


def die_with_parent():
    # A killed parent must not leave this interpreter computing on its own (Linux).
    try:
        import ctypes
        import signal
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    except Exception:
        pass


die_with_parent()

package = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('strathive', package / '__init__.py',
                                            submodule_search_locations=[str(package)])
module = importlib.util.module_from_spec(spec)
sys.modules['strathive'] = module
spec.loader.exec_module(module)
if sys.argv[1:2] == ['--baostock']:
    from strathive.data.history.daily_sources import _child
    _child(*sys.argv[2:])
else:
    runpy.run_module('strathive.data.history.worker', run_name='__main__', alter_sys=True)
