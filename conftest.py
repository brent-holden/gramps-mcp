"""Test bootstrap: make the repository root importable.

Running ``pytest`` as an executable does not put the working directory on
``sys.path`` in this environment.  The benchmark package and the eval
package live at the repository root, so add it explicitly.  This keeps
``pytest -q`` and ``python -m pytest -q`` equivalent.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
