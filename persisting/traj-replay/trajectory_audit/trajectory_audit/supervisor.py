"""Compatibility module alias for :mod:`trajectory_audit.runtime.supervisor`.

The alias preserves module-level monkeypatching used by older integrations and
fixture runners, which a simple ``import *`` re-export would not preserve.
"""

import sys

from .runtime import supervisor as _implementation

sys.modules[__name__] = _implementation
