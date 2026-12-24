"""Stand-in for the Telegram bot: never talks to Telegram, only logs that it is alive."""
import signal
import sys
import time

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    print("stand-in bot alive", flush=True)
    time.sleep(5)
