"""
Free tries and bring-your-own-key (byok.py)

- FreeQuota:      generations on the server's own model key, per client IP and for everyone, per UTC day
- user_llm():     reads a visitor's own key from the request headers (never from the body, never from the URL)
- scrub():        removes a key from any JSON-like value before it leaves the server

Headers a client may send with a generation request:
  X-CP-LLM-Key       the visitor's own API key (used for that one request / job only, never stored or logged)
  X-CP-LLM-Provider  nvidia | google   (optional: guessed from the key's prefix)
  X-CP-LLM-Model     optional model id at that provider (letters, digits and . _ : / - only)
The base URL is fixed per provider. A client can never point the server at another host (no SSRF).
"""

import re
import threading
import time

from fastapi import HTTPException

import settings
from llm_client import PRESET_URLS, LLMClient, redact_secrets

KEY_HEADER = "x-cp-llm-key"
PROVIDER_HEADER = "x-cp-llm-provider"
MODEL_HEADER = "x-cp-llm-model"
# Headers some clients might try for a custom endpoint: refused outright instead of silently ignored.
ENDPOINT_HEADERS = ("x-cp-llm-base-url", "x-cp-llm-baseurl", "x-cp-llm-url", "x-cp-llm-endpoint")

PROVIDERS = {
    "nvidia": {"label": "NVIDIA", "base_url": PRESET_URLS["nvidia"], "model": settings.BYOK_NVIDIA_MODEL,
               "key_url": "https://build.nvidia.com/", "prefix": "nvapi-"},
    "google": {"label": "Google Gemini", "base_url": PRESET_URLS["google"], "model": settings.BYOK_GOOGLE_MODEL,
               "key_url": "https://aistudio.google.com/apikey", "prefix": "AIza"},
}
KEY_CHARS = re.compile(r"^[A-Za-z0-9._\-]{20,200}$")
MODEL_CHARS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,99}$")


def _bad(message, code="bad_user_key"):
    return HTTPException(400, {"code": code, "message": message})


class UserLLM:
    """A visitor's provider + model + key for one request. Its repr never shows the key."""
    __slots__ = ("provider", "model", "key")

    def __init__(self, provider, model, key):
        self.provider, self.model, self.key = provider, model, key

    @property
    def label(self):
        return PROVIDERS[self.provider]["label"]

    def client(self):
        """A fresh LLMClient for this request only (the shared server client is never touched)."""
        c = LLMClient(provider=self.provider, model=self.model, api_key=self.key)
        assert c.base_url == PROVIDERS[self.provider]["base_url"]
        return c

    def __repr__(self):
        return f"UserLLM({self.provider}, {self.model})"


def user_llm(request):
    """The visitor's own model settings from the headers, or None when no key was sent. 400 on bad input."""
    h = request.headers
    if any(h.get(name) for name in ENDPOINT_HEADERS):
        raise _bad("Custom model endpoints are not accepted. Choose NVIDIA or Google Gemini and paste your key.",
                   "provider_not_allowed")
    key = (h.get(KEY_HEADER) or "").strip()
    if not key:
        return None
    if not settings.BYOK_ENABLED:
        raise _bad("This server does not accept personal API keys. Remove the key to use the server's model.",
                   "byok_disabled")
    provider = (h.get(PROVIDER_HEADER) or "").strip().lower()
    if not provider:
        provider = next((p for p, v in PROVIDERS.items() if key.startswith(v["prefix"])), "")
        if not provider:
            raise _bad("Choose the provider of your key (NVIDIA or Google Gemini).", "provider_not_allowed")
    if provider not in PROVIDERS:
        raise _bad("Unsupported AI provider. Supported: " + ", ".join(f"{p} ({v['label']})" for p, v in PROVIDERS.items())
                   + ".", "provider_not_allowed")
    label = PROVIDERS[provider]["label"]
    if not KEY_CHARS.match(key):
        raise _bad(f"That does not look like a {label} API key (expected 20-200 letters, digits, '-', '_' or '.', "
                   "with no spaces). Copy the whole key again.")
    other = next((v for p, v in PROVIDERS.items() if p != provider and key.startswith(v["prefix"])), None)
    if other:
        raise _bad(f"That looks like a {other['label']} key, but {label} is selected. Pick {other['label']} "
                   "as the provider.")
    if key.startswith("sk-"):
        raise _bad("That looks like an OpenAI-style key. Only NVIDIA and Google Gemini keys are supported.")
    if provider == "nvidia" and not key.startswith("nvapi-"):
        raise _bad("NVIDIA API keys start with 'nvapi-'. Create one at build.nvidia.com.")
    model = (h.get(MODEL_HEADER) or "").strip() if settings.BYOK_ALLOW_MODEL else ""
    if model and not MODEL_CHARS.match(model):
        raise _bad("Invalid model id (letters, digits and . _ : / - only, at most 100 characters).", "bad_model")
    return UserLLM(provider, model or PROVIDERS[provider]["model"], key)


def provider_label(provider):
    return PROVIDERS.get(provider, {}).get("label", provider)


def providers_info():
    return [{"id": p, "label": v["label"], "default_model": v["model"], "key_url": v["key_url"]}
            for p, v in PROVIDERS.items()]


def scrub(value, *secrets):
    """Copy of a JSON-like value (dict / list / str) with the secrets and key-shaped strings replaced."""
    if isinstance(value, str):
        return redact_secrets(value, *secrets)
    if isinstance(value, dict):
        return {k: scrub(v, *secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, *secrets) for v in value]
    return value


class FreeQuota:
    """Generations on the server's key per UTC day: `per_ip` per client and `total` for everyone (negative =
    unlimited). In memory: a restart resets the counts. Entries exist only for clients that used a try, so the
    table is bounded by the daily total (or reset every day when that is unlimited)."""

    def __init__(self, per_ip, total, clock=time.time):
        self.per_ip, self.total, self.clock = int(per_ip), int(total), clock
        self._lock = threading.Lock()
        self._day, self._used, self._by_ip = None, 0, {}

    @property
    def limited(self):
        return self.per_ip >= 0 or self.total >= 0

    def _roll(self):
        day = int(self.clock() // 86400)
        if day != self._day:
            self._day, self._used, self._by_ip = day, 0, {}
        return day

    def _resets_in(self):
        return int(86400 - self.clock() % 86400) + 1

    def _remaining(self, ip):
        left = []
        if self.per_ip >= 0:
            left.append(max(0, self.per_ip - self._by_ip.get(ip, 0)))
        if self.total >= 0:
            left.append(max(0, self.total - self._used))
        return min(left) if left else None

    def status(self, ip):
        with self._lock:
            self._roll()
            return {"limited": self.limited, "remaining": self._remaining(ip),
                    "per_ip_day": self.per_ip if self.per_ip >= 0 else None,
                    "per_day": self.total if self.total >= 0 else None,
                    "resets_in_s": self._resets_in() if self.limited else None}

    def _refusal(self, ip):
        per_ip_out = self.per_ip >= 0 and self._by_ip.get(ip, 0) >= self.per_ip
        if per_ip_out:
            text = (f"You have used your {self.per_ip} free design{'s' if self.per_ip != 1 else ''} for today. "
                    if self.per_ip else "This server has no free designs. ")
        else:
            text = "Today's free designs on this server are all used up. "
        text += ("Add your own free API key (NVIDIA: build.nvidia.com, or Google Gemini: aistudio.google.com) "
                 "under 'AI key' to keep designing.")
        resets = self._resets_in()
        return HTTPException(402, {"code": "free_limit_reached", "message": text,
                                   "free": {"remaining": 0, "resets_in_s": resets}},
                             headers={"Retry-After": str(resets)})

    def check(self, ip):
        """402 when the caller has no free try left. Does not use one."""
        with self._lock:
            self._roll()
            if self._remaining(ip) == 0:
                raise self._refusal(ip)

    def take(self, ip):
        """Uses one free try (402 when none is left). Returns a ticket for refund()."""
        with self._lock:
            day = self._roll()
            if self._remaining(ip) == 0:
                raise self._refusal(ip)
            self._used += 1
            self._by_ip[ip] = self._by_ip.get(ip, 0) + 1
            return (day, ip)

    def refund(self, ticket):
        """Gives a try back (the run failed on the server's side). Ignored after the day has rolled over."""
        if not ticket:
            return
        with self._lock:
            day, ip = ticket
            if self._roll() != day:
                return
            self._used = max(0, self._used - 1)
            if self._by_ip.get(ip, 0) > 0:
                self._by_ip[ip] -= 1


free_quota = FreeQuota(settings.FREE_PER_IP_DAY, settings.FREE_PER_DAY)

# A run that fails for these reasons did not give the visitor a design through no fault of theirs: refund the try.
REFUND_STATUS = {500, 502, 503}
