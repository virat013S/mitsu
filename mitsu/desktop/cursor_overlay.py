"""Pilot cursor marker: a brief ring at the click point before acting.

Best-effort X11 overlay (tkinter, transparent-key window). On Wayland
or headless sessions it quietly does nothing — the click still runs.
"""
from __future__ import annotations

import threading


def show_marker(x: int, y: int, ms: int = 1200) -> bool:
    try:
        import tkinter as tk
    except Exception:
        return False
    try:
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", "#ff00ff")
        except Exception:
            pass
        size = 44
        canvas = tk.Canvas(root, width=size, height=size,
                           bg="#ff00ff", highlightthickness=0)
        canvas.pack()
        canvas.create_oval(4, 4, size - 4, size - 4, outline="#4c9aff",
                           width=3)
        canvas.create_oval(size // 2 - 3, size // 2 - 3,
                           size // 2 + 3, size // 2 + 3, fill="#4c9aff",
                           outline="")
        root.geometry(f"{size}x{size}+{int(x) - size // 2}+{int(y) - size // 2}")
        root.after(max(200, int(ms)), root.destroy)
        root.mainloop()
        return True
    except Exception:
        return False


def pulse(x: int, y: int, ms: int = 1200) -> bool:
    """Show the marker without blocking the caller."""
    t = threading.Thread(target=show_marker, args=(x, y, ms), daemon=True)
    t.start()
    return True
