import time


class Clock:
    """Wall clock in epoch milliseconds. Tests swap in a controllable one."""

    def now_ms(self):
        return int(time.time() * 1000)
