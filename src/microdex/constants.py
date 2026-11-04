"""Fixed limits for the phase-1 subprocess tool.

Phase 2 decides how these limits are chosen and shown to the user. Phase 1
only needs values that keep one command from hanging the exercise. Read the
attributes on each call (`constants.EXEC_TIMEOUT_SECONDS`); do not copy them
into another module at import time.
"""

import sys

EXEC_TIMEOUT_SECONDS = 30
EXEC_OUTPUT_CAP_BYTES = 100_000
TRUNCATION_MARKER = "\n...[truncated]"

# LangGraph stops after this many super-steps and rejects a missing or
# non-positive value; omitting it uses its own default of 10007. Microdex
# does not cap the model-tool loop. A turn ends when the model stops, the
# user interrupts, or a model or tool call fails.
RECURSION_LIMIT = sys.maxsize
