"""Language-server-backed code intelligence for Mitsu.

Real LSP clients (JSON-RPC over stdio) for diagnostics, definitions,
references, hover, document/workspace symbols, completion, and rename.
Servers are discovered from PATH (or MITSU_LSP_<LANG> overrides) and started
lazily per workspace root, then kept warm for the life of the server process.
"""
from .lsp import (
    CodeIntelError,
    ServerSpec,
    ServerUnavailable,
    detect_servers,
    language_for_path,
    resolve_server,
)
from . import service

diagnostics = service.diagnostics
definition = service.definition
references = service.references
hover = service.hover
document_symbols = service.document_symbols
workspace_symbols = service.workspace_symbols
completion = service.completion
rename = service.rename
apply_workspace_edit = service.apply_workspace_edit
shutdown_all = service.shutdown_all

__all__ = [
    "CodeIntelError", "ServerSpec", "ServerUnavailable",
    "detect_servers", "language_for_path", "resolve_server",
    "diagnostics", "definition", "references", "hover",
    "document_symbols", "workspace_symbols", "completion", "rename",
    "apply_workspace_edit", "shutdown_all",
]
