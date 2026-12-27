"""stop_signals.py — end a program cleanly however it is told to stop."""

import os
import signal
import sys


def raise_on_stop():
    """Make Ctrl-C, kill and a closed terminal all raise KeyboardInterrupt.

    Once only: a second signal must not cut short the cleanup or the summary.
    """
    def on_signal(signum, _frame):
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        if signum == signal.SIGHUP and sys.stdout.isatty():
            # The terminal is gone, and a print that fails would end the
            # cleanup half way.
            sys.stdout = sys.stderr = open(os.devnull, "w")
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_signal)
    # Ignored already: a script starts background jobs with SIGINT ignored, so
    # that it alone decides what stops first, and nohup ignores SIGHUP.
    for s in (signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(s) != signal.SIG_IGN:
            signal.signal(s, on_signal)
