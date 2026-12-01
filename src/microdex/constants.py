"""Limits for foreground tool processes and retained output.

Read limits on each call rather than copying them into other modules at
import time. Recoverable tool failures are returned to the model.
"""

import sys

EXEC_TIMEOUT_SECONDS = 30
EXEC_OUTPUT_CAP_BYTES = 100_000
TRUNCATION_MARKER = "\n...[truncated]"

# LangGraph stops after this many super-steps and rejects a missing or
# non-positive value; omitting it uses its own default of 10007. Microdex
# does not cap the model-tool loop. A turn ends when the model stops, the
# user interrupts, or a terminal model error occurs.
RECURSION_LIMIT = sys.maxsize
