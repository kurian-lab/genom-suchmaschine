---
name: scienceskillscommon
description: "Shared Python dependency; not an invocable skill."
---

# Science Skills Common

Shared Python package, not an invocable skill. The launcher must put the absolute
project `src/skills` directory on `PYTHONPATH`. Installed scripts use:

```python
from scienceskillscommon import http_client
```

No package installation is needed for this local import. The upstream packaging
metadata is preserved, but its wheel layout uses a different namespace. Do not
use its inline `uv` installation path for the installed launcher. `http_client`
uses only the standard library, including Unix-only `fcntl`.

Read `src/skills/README.md` for lock-file writes, network behavior, and dependencies.
