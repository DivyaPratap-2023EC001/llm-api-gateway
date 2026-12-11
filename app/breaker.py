import time

class CircuitBreaker:
    """Opens after `threshold` consecutive failures; retries after `cooldown` seconds."""
    def __init__(self, threshold=3, cooldown=30):
        self.threshold, self.cooldown = threshold, cooldown
        self.failures: dict[str, int] = {}
        self.opened_at: dict[str, float] = {}

    def allow(self, name: str) -> bool:
        opened = self.opened_at.get(name)
        if opened is None:
            return True
        if time.monotonic() - opened >= self.cooldown:
            return True  # half-open: let one request probe
        return False

    def record_success(self, name: str):
        self.failures[name] = 0
        self.opened_at.pop(name, None)

    def record_failure(self, name: str):
        self.failures[name] = self.failures.get(name, 0) + 1
        if self.failures[name] >= self.threshold:
            self.opened_at[name] = time.monotonic()