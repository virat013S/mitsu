"""Mitsu terminal UI: a full-screen curses client for a running server.

Launch with ``mitsu tui [--url http://127.0.0.1:8765]`` (start the server
first with ``mitsu serve``). The TUI reuses the server's sessions, chat
stream, approvals, git and undo endpoints — no agent logic is duplicated.
"""
