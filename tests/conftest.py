"""Settings that make the suite mean the same thing on Linux, macOS and Windows.

- Pages are written with LF. Path.write_text writes the platform's line ending (CRLF on Windows), so fixture
  pages would differ by OS; a test that wants CRLF writes bytes.
- git never prompts and ignores the system config: Git for Windows' system config turns on core.autocrlf and a
  credential manager that can open a window and wait. The service's own clones set what they need.
"""
import os
from pathlib import Path

os.environ.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_CONFIG_NOSYSTEM="1",
                  GIT_MERGE_AUTOEDIT="no")

_write_text = Path.write_text


def _write_lf(self, data, encoding="utf-8", errors=None, newline="\n"):
    return _write_text(self, data, encoding=encoding, errors=errors, newline=newline)


Path.write_text = _write_lf
