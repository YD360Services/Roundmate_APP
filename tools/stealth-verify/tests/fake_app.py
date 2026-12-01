"""A stand-in overlay used to prove the verifier catches leaks.

  python tests/fake_app.py none|monitor|exclude [seconds]

Opens a dark always-on-top 600x400 window titled FAKE-RM with the given display affinity.
"""
import sys
import tkinter as tk

sys.path.insert(0, __file__.rsplit("tests", 1)[0])
from stealth_verify import winapi  # noqa: E402

MODES = {"none": winapi.WDA_NONE, "monitor": winapi.WDA_MONITOR, "exclude": winapi.WDA_EXCLUDEFROMCAPTURE}

mode = sys.argv[1]
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 120
winapi.set_dpi_aware()
root = tk.Tk()
root.title("FAKE-RM")
root.attributes("-topmost", True)
root.geometry("600x400+900+300")
root.configure(bg="#14161c")
tk.Label(root, text="Q: Tell me about a time...\n\n• Situation\n• Task\n• Action\n• Result", fg="#e8eaee", bg="#14161c",
         font=("Segoe UI", 20), justify="left").pack(padx=30, pady=30, anchor="w")
root.update()
ok = winapi.set_affinity(winapi.root_hwnd(root.winfo_id()), MODES[mode])
print("affinity set:", mode, ok, flush=True)
root.after(int(secs * 1000), root.destroy)
root.mainloop()
