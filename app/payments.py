"""Payment provider client. A timeout is NOT a failure: it maps to TIMEOUT ("unknown")."""
import requests
from requests.adapters import HTTPAdapter

CHARGED, DECLINED, TIMEOUT = "CHARGED", "DECLINED", "TIMEOUT"
NOT_CHARGED, PENDING, NOT_FOUND = "NOT_CHARGED", "PENDING", "NOT_FOUND"


class HttpPaymentClient:
    """Every call carries our payment_id, which the provider treats as its idempotency key,
    so re-sending a charge after a crash can never charge twice."""

    def __init__(self, base_url, timeout_s=2.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout_s
        self.http = requests.Session()
        self.http.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=256))

    def charge(self, payment_id, amount_minor):
        try:
            r = self.http.post(self.base + "/charges", json={"payment_id": payment_id, "amount_minor": amount_minor},
                               timeout=self.timeout)
        except requests.RequestException:
            return TIMEOUT
        if r.status_code != 200:
            return TIMEOUT
        status = r.json().get("status")
        if status == CHARGED:
            return CHARGED
        if status in (DECLINED, NOT_CHARGED):
            return DECLINED
        return TIMEOUT

    def lookup(self, payment_id):
        try:
            r = self.http.get(self.base + "/charges/" + payment_id, timeout=self.timeout)
        except requests.RequestException:
            return PENDING
        if r.status_code == 404:
            return NOT_FOUND
        if r.status_code != 200:
            return PENDING
        status = r.json().get("status")
        return status if status in (CHARGED, NOT_CHARGED, PENDING) else PENDING

    def refund(self, payment_id):
        try:
            r = self.http.post(self.base + "/refunds", json={"payment_id": payment_id}, timeout=self.timeout)
        except requests.RequestException:
            return False
        return r.status_code == 200
