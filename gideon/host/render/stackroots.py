"""The three stacks' words and the two siblings' roots.

The CI sibling's and the drill's documents are built in ``render/ci.py`` and
``render/drill.py``; their words and roots stand here, importing nothing, so
``stack.py``'s logs fix reads them without loading the render registry, which
reaches ``stack.py`` itself.
"""

from typing import Final

PRODUCTION_STACK: Final[str] = "production"
CI_STACK: Final[str] = "ci"
CI_ROOT: Final[str] = "/data/ci"
DRILL_STACK: Final[str] = "drill"
DRILL_ROOT: Final[str] = "/data/drill"
