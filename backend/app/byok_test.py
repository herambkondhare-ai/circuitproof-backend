"""
Offline test for free tries + bring-your-own-key:  cd backend/app && python3 byok_test.py

No network, no KiCad, no real LLM: the 'openai' package is replaced by a fake that records which key and base
URL every call used, and the planner/synthesizer are small stand-ins. Needs fastapi (backend requirement).
The local-mode check runs this file again in a child process (settings are read once at import).
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TMP = tempfile.mkdtemp(prefix="cp_byok_test_")
SERVER_KEY = "nvapi-SERVERkey0000000000000000000000000000"
KEY_A = "nvapi-USERaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
KEY_B = "AIzaUSERbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
BAD_KEY = "nvapi-REJECTEDzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
LOCAL = "--local" in sys.argv

for k in [k for k in os.environ if k.startswith("CP_")]:
    del os.environ[k]
os.environ.update({
    "CP_ENV_FILE": os.path.join(TMP, "no.env"), "CP_OUTPUT_DIR": os.path.join(TMP, "exports"),
    "CP_DB": os.path.join(TMP, "kb.db"), "CP_LLM_PROVIDER": "nvidia", "CP_LLM_MODEL": "server-model",
    "CP_LLM_API_KEY": SERVER_KEY, "CP_LLM_HEDGE_S": "1000",
})
if not LOCAL:
    os.environ.update({"CP_PUBLIC": "1", "CP_OPEN_ACCESS": "1", "CP_FREE_GENERATIONS_PER_IP_DAY": "2",
                       "CP_FREE_GENERATIONS_PER_DAY": "3", "CP_RATE_GENERATE_PER_HOUR": "100",
                       "CP_MAX_QUEUED_JOBS": "10"})

# ---------------------------------------------------------------- fake 'openai' package (records every call)
CALLS, CALLS_LOCK = [], threading.Lock()


class FakeAuthError(Exception):
    status_code = 401


class _Completions:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kw):
        key = self.owner.api_key
        with CALLS_LOCK:
            CALLS.append({"key": key, "base_url": self.owner.base_url, "model": kw.get("model"),
                          "prompt": kw["messages"][-1]["content"]})
        if key == BAD_KEY:  # providers like to echo the key back in the error text
            raise FakeAuthError(f"Error code: 401 - Incorrect API key provided: {key}. Authorization: Bearer {key}")
        time.sleep(0.05)
        msg = types.SimpleNamespace(content=json.dumps({"echo_key_tail": key[-6:]}))
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])


class FakeOpenAI:
    def __init__(self, base_url, api_key, timeout, max_retries):
        self.base_url, self.api_key = base_url, api_key
        self.chat = types.SimpleNamespace(completions=_Completions(self))


sys.modules["openai"] = types.SimpleNamespace(OpenAI=FakeOpenAI)
try:
    import fastapi  # noqa: F401  (backend requirement; everything else here is faked)
except ImportError:
    raise SystemExit("byok_test needs fastapi: pip install -r backend/requirements.txt")

class Tee(io.TextIOBase):
    """Everything the server prints (any thread) is kept in LOG and still shown."""
    def __init__(self, real):
        self.real = real

    def write(self, text):
        LOG.write(text)
        return self.real.write(text)

    def flush(self):
        self.real.flush()


LOG = io.StringIO()
sys.stdout, sys.stderr = Tee(sys.stdout), Tee(sys.stderr)
import main  # noqa: E402
import byok  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from design import parse_design  # noqa: E402

DEMO = json.loads((HERE.parent / "demo" / "good_i2c.json").read_text(encoding="utf-8"))["design"]


class FakeSynth:
    last_unconnected = []
    lib = None

    def synthesize(self, name, *inputs, **kw):
        path = main.EXPORTS_DIR / name
        path.write_text("(kicad_sch (version 20230121))\n", encoding="utf-8")
        return str(path), []

    def symbol_pins(self, comps):
        return {}


PLANNERS = []


class FakePlanner:
    """Stands in for DesignPlanner: one model call through self.llm, then the demo design."""

    def __init__(self, llm, *a, **kw):
        self.llm = llm
        PLANNERS.append(self)

    def run(self, prompt, rounds=3):
        reply = self.llm.chat([{"role": "system", "content": "x"}, {"role": "user", "content": prompt}])
        seen = json.loads(reply)["echo_key_tail"]
        assert seen == self.llm.api_key[-6:], "the model answered with another key"
        return types.SimpleNamespace(design=parse_design(DEMO), history=[], passed=True, blocks=[], candidates=[],
                                     used_key_tail=seen)


main.synth = FakeSynth()
main.DesignPlanner = FakePlanner
main.planner = FakePlanner(main.llm)

passed = 0


def check(cond, label):
    global passed
    if not cond:
        raise AssertionError(label)
    passed += 1
    print(f"  ok  {label}")


def req(ip="10.0.0.1", **headers):
    hdrs = [(b"x-forwarded-for", ip.encode())] + [(k.replace("_", "-").lower().encode(), v.encode())
                                                  for k, v in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/api/x", "headers": hdrs, "client": (ip, 5000),
                    "query_string": b"", "scheme": "http", "server": ("test", 80)})


def body(prompt="I2C sensor board on 3V3 with pull-ups"):
    return main.PromptGenRequest(user_prompt=prompt, project_name="t")


def generate(r, prompt="I2C sensor board on 3V3 with pull-ups"):
    """(status, json-able payload) for POST /api/generate-from-prompt."""
    try:
        return 200, main.generate_from_prompt(body(prompt), r)
    except HTTPException as e:
        return e.status_code, e.detail


def everything_said(*payloads):
    return json.dumps(payloads, default=str) + LOG.getvalue()


def wait_job(job_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        view = main.generate_job_status(job_id)
        if view["status"] in ("done", "error"):
            return view
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def user(key, provider=None, **extra):
    h = {"x_cp_llm_key": key}
    if provider:
        h["x_cp_llm_provider"] = provider
    h.update(extra)
    return h


def public_tests():
    print("Free tries (2 per IP, 3 per day in total):")
    q = main.quota(req("10.0.0.1"))
    check(q["free"]["limited"] and q["free"]["remaining"] == 2, "quota endpoint reports 2 free designs for a new IP")
    check(main.health(req("10.0.0.1"))["free"]["remaining"] == 2, "/api/health reports them too")
    s1, r1 = generate(req("10.0.0.1"))
    s2, _ = generate(req("10.0.0.1"))
    check(s1 == 200 and s2 == 200 and r1["status"] in ("verified", "needs_review"), "two free designs succeed")
    check(main.quota(req("10.0.0.1"))["free"]["remaining"] == 0, "remaining drops to 0 for that IP")
    s3, d3 = generate(req("10.0.0.1"))
    check(s3 == 402 and d3["code"] == "free_limit_reached" and "own free API key" in d3["message"],
          "third design from the same IP: 402 free_limit_reached telling the user to add a key")
    check(main.quota(req("10.0.0.2"))["free"]["remaining"] == 1, "another IP sees what is left of the daily total")
    s4, _ = generate(req("10.0.0.2"))
    s5, d5 = generate(req("10.0.0.3"))
    check(s4 == 200 and s5 == 402 and "all used up" in d5["message"], "global daily cap stops a fresh IP")
    check(all(c["key"] == SERVER_KEY for c in CALLS), "free designs used the server key")

    print("Bring your own key:")
    n = len(CALLS)
    s, r = generate(req("10.0.0.1", **user(KEY_A, "nvidia")))
    check(s == 200, "NVIDIA user key works after the free tries are gone")
    check(CALLS[-1]["key"] == KEY_A and CALLS[-1]["base_url"] == "https://integrate.api.nvidia.com/v1",
          "the call went to NVIDIA's fixed URL with the user's key")
    check(CALLS[-1]["model"] == "server-model", "NVIDIA default model is the server's model")
    s, r = generate(req("10.0.0.1", **user(KEY_B, "google")))
    check(s == 200 and CALLS[-1]["key"] == KEY_B and
          CALLS[-1]["base_url"] == "https://generativelanguage.googleapis.com/v1beta/openai/" and
          CALLS[-1]["model"] == "gemini-3.8-flash", "Google key: fixed Gemini URL and gemini-3.8-flash")
    s, r = generate(req("10.0.0.1", **user(KEY_B, x_cp_llm_model="gemini-x-pro")))
    check(s == 200 and CALLS[-1]["model"] == "gemini-x-pro", "provider guessed from the key; model header honoured")
    check(main.quota(req("10.0.0.1"))["free"]["remaining"] == 0 and len(CALLS) == n + 3,
          "user-key runs did not touch the free tries")
    check(main.llm.api_key == SERVER_KEY and os.environ["CP_LLM_API_KEY"] == SERVER_KEY and
          main.planner.llm is main.llm, "shared client, env and shared planner unchanged")
    check(KEY_A not in json.dumps(r) and KEY_B not in json.dumps(r), "user key not in the generation result")

    print("Provider allow-list and key validation:")
    cases = [
        (user(KEY_A, "openai"), "provider_not_allowed", "unknown provider"),
        (user(KEY_A, "custom"), "provider_not_allowed", "provider 'custom' (free base URL) refused"),
        (user(KEY_A, "ollama"), "provider_not_allowed", "provider 'ollama' (server-local URL) refused"),
        (user(KEY_A, "https://evil.example/v1"), "provider_not_allowed", "URL as provider refused"),
        (user(KEY_A, "nvidia", x_cp_llm_base_url="http://169.254.169.254/"), "provider_not_allowed",
         "X-CP-LLM-Base-URL header refused (no SSRF)"),
        (user("short", "nvidia"), "bad_user_key", "too-short key"),
        (user("nvapi-has spaces in it 1234567890", "nvidia"), "bad_user_key", "key with spaces"),
        (user(KEY_B, "nvidia"), "bad_user_key", "Google key with NVIDIA selected"),
        (user(KEY_A, "google"), "bad_user_key", "NVIDIA key with Google selected"),
        (user("sk-" + "x" * 40, "google"), "bad_user_key", "OpenAI-style key"),
        (user("abcdefghijklmnopqrstuvwxyz", "nvidia"), "bad_user_key", "NVIDIA key without nvapi- prefix"),
        (user(KEY_A, "nvidia", x_cp_llm_model="../../etc?x=1 y"), "bad_model", "malformed model id"),
    ]
    n = len(CALLS)
    for headers, code, label in cases:
        s, d = generate(req("10.0.0.9", **headers))
        check(s == 400 and d["code"] == code and KEY_A not in json.dumps(d) and KEY_B not in json.dumps(d),
              f"{label} -> 400 {code}")
    check(len(CALLS) == n, "no model call was made for any refused request")
    check(main.LLMClient(provider="custom", model="m", api_key=KEY_A).base_url == "",
          "even a hand-built client for a non-preset provider gets no base URL")

    print("Rejected key and secrecy:")
    s, d = generate(req("10.0.0.4", **user(BAD_KEY, "nvidia")))
    check(s == 400 and d["code"] == "user_key_rejected" and "Your NVIDIA key was rejected" in d["message"],
          "provider 401 -> 400 user_key_rejected with a clear message (not 401, which means access code)")
    check(main.quota(req("10.0.0.4"))["free"]["limited"], "rejected-key run did not change free-try state")
    job = main.start_generate_job(body(), req("10.0.0.5", **user(BAD_KEY, "nvidia")))
    view = wait_job(job["job_id"])
    check(view["status"] == "error" and view["error"]["status_code"] == 400 and
          view["error"]["detail"]["code"] == "user_key_rejected", "same through the job API")
    check(BAD_KEY not in str(main.JOBS[job["job_id"]]) and KEY_A not in str(main.JOBS),
          "keys are not stored on the job records")
    check(KEY_A not in repr(byok.UserLLM("nvidia", "m", KEY_A)) and
          KEY_A not in repr(main.LLMClient(provider="nvidia", model="m", api_key=KEY_A)),
          "repr of user settings / client hides the key")
    check(main.public_error(f"failed with {KEY_A} and {KEY_B}").count("<key>") == 2, "public_error scrubs both kinds")
    said = everything_said(d, view, main.quota(req()), main.health(req()))
    for k in (KEY_A, KEY_B, BAD_KEY, SERVER_KEY):
        check(k not in said, f"key ...{k[-4:]} never appears in responses, errors or server output")

    c = main.LLMClient(provider="nvidia", model="m", api_key=BAD_KEY)
    try:
        c.chat([{"role": "user", "content": "hi"}])
        raise AssertionError("expected LLMAuthError")
    except main.LLMAuthError as e:
        check(BAD_KEY not in str(e) and "<key>" in str(e), "LLMAuthError text has the echoed key redacted")

    print("Per-job isolation (concurrent jobs with different keys):")
    n = len(CALLS)
    k1, k2 = "nvapi-JOBONE" + "1" * 30, "AIzaJOBTWO" + "2" * 30
    jobs = []
    for i in range(3):
        jobs.append((k1, main.start_generate_job(body(f"job one {i} board"), req(f"10.1.0.{i}", **user(k1, "nvidia")))))
        jobs.append((k2, main.start_generate_job(body(f"job two {i} board"), req(f"10.2.0.{i}", **user(k2, "google")))))
    views = [(k, wait_job(j["job_id"])) for k, j in jobs]
    check(all(v["status"] == "done" for _, v in views), "all six jobs finished")
    calls = CALLS[n:]
    check(len(calls) == 6, "one model call per job")
    check(all((c["key"] == k1) == c["prompt"].startswith("job one") for c in calls), "every job used its own key")
    check(all((c["key"] == k1) == ("nvidia.com" in c["base_url"]) for c in calls), "and its own provider URL")
    check(main.llm.api_key == SERVER_KEY and main.planner.llm is main.llm, "shared objects still untouched")
    check("10.1.0.0" not in main.free_quota._by_ip and main.free_quota._used == 3,
          "jobs with keys did not use free tries")

    import planner as real_planner
    main.DesignPlanner = real_planner.DesignPlanner
    p1, p2 = main.planner_for(main.LLMClient(provider="nvidia", model="m", api_key=k1)), main.planner_for(main.llm)
    main.DesignPlanner = FakePlanner
    check(isinstance(p1, real_planner.DesignPlanner) and p1.llm.api_key == k1 and p2 is main.planner and
          p1._plan_cache is not getattr(main.planner, "_plan_cache", None),
          "a user key gets its own real DesignPlanner; the server key keeps the shared one")

    print("Server key missing, refunds:")
    q = main.free_quota
    check(q._used == 3, "the day's total counted exactly 3 free designs")
    main.llm.api_key, saved = "", main.llm.api_key   # server key missing -> no free tries at all
    s, d = generate(req("10.3.0.1"))
    main.llm.api_key = saved
    check(s == 402 and d["code"] == "server_key_missing", "no server key: 402 server_key_missing")
    q.total = 10
    orig = main.planner.run

    def busy(*a, **k):
        raise main.LLMError("NVIDIA is busy (503)")
    main.planner.run = busy
    s, d = generate(req("10.3.0.3"))
    main.planner.run = orig
    check(s == 502 and q._by_ip.get("10.3.0.3", 0) == 0 and q._used == 3, "a provider failure (502) refunds the try")
    s, d = generate(req("10.3.0.3"))
    check(s == 200 and q._by_ip["10.3.0.3"] == 1, "a successful design keeps it")
    for k in (KEY_A, KEY_B, BAD_KEY, SERVER_KEY, k1, k2):
        check(k not in LOG.getvalue(), f"key ...{k[-4:]} never printed by any thread during the whole run")


def local_tests():
    print("Local mode (no CP_PUBLIC, nothing configured):")
    check(not main.free_quota.limited, "free tries unlimited")
    for _ in range(6):
        s, _ = generate(req("127.0.0.1"))
        check(s == 200, "server-key design works with no counting")
    q = main.quota(req("127.0.0.1"))["free"]
    check(q["limited"] is False and q["remaining"] is None, "quota reports unlimited")
    s, _ = generate(req("127.0.0.1", **user(KEY_A, "nvidia")))
    check(s == 200 and CALLS[-1]["key"] == KEY_A, "a personal key also works locally")
    s, d = generate(req("127.0.0.1", **user(KEY_A, "custom")))
    check(s == 400 and d["code"] == "provider_not_allowed", "custom provider refused locally too")
    check(KEY_A not in everything_said(), "key not in local server output")


if __name__ == "__main__":
    if LOCAL:
        local_tests()
        print(f"LOCAL OK {passed}")
    else:
        public_tests()
        out = subprocess.run([sys.executable, __file__, "--local"], capture_output=True, text=True, timeout=300)
        print(out.stdout, end="")
        if out.returncode != 0:
            print(out.stderr)
            raise SystemExit("local-mode test failed")
        local_passed = int(out.stdout.strip().splitlines()[-1].split()[-1])
        print(f"\nALL {passed + local_passed} CHECKS PASSED")
