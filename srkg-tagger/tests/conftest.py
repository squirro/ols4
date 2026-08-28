"""Put `srkg-tagger/` on the import path.

The service is not a package and is never installed — the image copies `app.py`
and `fetch_dictionary.py` into `/app` and runs them from there. So the tests
import them the same way the container does: by directory.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
