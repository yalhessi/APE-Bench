"""HTTP servers hosted inside an execution worker."""

from contextlib import nullcontext

import uvicorn


class EmbeddedHTTPServer(uvicorn.Server):
    def capture_signals(self):
        # The worker owns process signals. A relay handler would make the SSE
        # transport interpret closure of that relay as shutdown of every MCP server.
        return nullcontext()
