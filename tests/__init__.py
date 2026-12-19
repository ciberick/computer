"""Run with: python -m unittest discover -s tests -t ."""

import os
import tempfile

# cptr reads its data directory on import; tests must not touch the real one.
os.environ.setdefault("CPTR_DATA_DIR", tempfile.mkdtemp(prefix="cptr-tests-"))
