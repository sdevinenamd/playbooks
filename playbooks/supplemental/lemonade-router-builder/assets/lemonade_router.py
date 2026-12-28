#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""
lemonade_router.py - a tiny, dependency-free helper for the
"Build Smart Model Routers with Lemonade" playbook.

It wraps the handful of Lemonade Server endpoints the playbook uses, so the
same commands work in PowerShell, cmd and bash without JSON-quoting pain.

  validate  POLICY "prompt"      Dry-run a policy file: which rule fires? (no model answers)
  register  POLICY               Register (or update) a router policy with /v1/pull
  ask       MODEL "prompt"       Send one chat request and print the routing decision
  suite     MODEL SUITE.json     Run a prompt suite, print a routing table + cost report
  twin      MODEL user.NAME      Register a priced copy of a local model (same files, no download)
  decide    MODEL "text"         Ask a decision model a yes/no question (/v1/systemone)

Set LEMONADE_URL to point at another server (default http://localhost:13305).
"""
import argparse
import base64
import json
import mimetypes
import os
import shlex
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("LEMONADE_URL", "http://localhost:13305").rstrip("/") + "/api/v1"

# ANSI colours (Windows Terminal and modern PowerShell support them)
GREEN, RED, YELLOW, CYAN, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[2m", "\033[1m", "\033[0m")
if os.environ.get("NO_COLOR"):
    GREEN = RED = YELLOW = CYAN = DIM = BOLD = RESET = ""


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
# A cloud provider can briefly answer 503 while it starts a model, or 429 when you go over
# its rate limit; retry those a few times instead of failing a whole suite.
RETRY_STATUS = (429, 502, 503, 504)


def call(method, path, body=None, timeout=600, retries=4):
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(retries + 1):
        req = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode() or "{}"
                return json.loads(raw), dict(r.headers)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            if e.code in RETRY_STATUS and attempt < retries:
                wait = 2 ** (attempt + 1)
                print(f"{DIM}  HTTP {e.code} from {path}, retrying in {wait}s{RESET}", file=sys.stderr)
                time.sleep(wait)
                continue
            sys.exit(f"{RED}HTTP {e.code} from {path}:{RESET} {detail[:800]}")
        except urllib.error.URLError as e:
            sys.exit(f"{RED}Cannot reach Lemonade at {BASE}: {e.reason}{RESET}\n"
                     "Is the server running? Try: lemonade status")


def load_policy(path, swaps):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    for s in swaps or []:
        old, new = s.split("=", 1)
        text = text.replace(f'"{old}"', f'"{new}"')
    return json.loads(text)


def parse_meta(items):
    meta = {}
    for kv in items or []:
        k, v = kv.split("=", 1)
        meta[k] = v  # OpenAI metadata values are always strings
    return meta


def image_part(path):
    mime = mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


# --------------------------------------------------------------------------- #
# Pretty printing of a routing decision
# --------------------------------------------------------------------------- #
_RECIPES = {}


def is_cloud(model):
    """A model is 'cloud' when its registry entry uses the cloud recipe."""
    if model not in _RECIPES:
        try:
            with urllib.request.urlopen(BASE + f"/models/{model}", timeout=10) as r:
                _RECIPES[model] = json.loads(r.read()).get("recipe", "")
        except Exception:
            _RECIPES[model] = ""
    return _RECIPES[model] == "cloud"


def where(model):
    return f"{YELLOW}CLOUD{RESET}" if is_cloud(model) else f"{GREEN}LOCAL{RESET}"


def print_decision(d, show_trace=True):
    if not d:
        print(f"  route_to     : {DIM}(not a router: the model answered directly){RESET}")
        return
    route = d.get("route_to", "?")
    rule = d.get("matched_rule") or "-"
    tag = f"{DIM}(default_model){RESET}" if d.get("default_used") else ""
    print(f"  route_to     : {BOLD}{route}{RESET}  [{where(route)}] {tag}")
    print(f"  matched_rule : {rule}")
    if d.get("outputs"):
        print(f"  outputs      : {json.dumps(d['outputs'])}")
    if show_trace and d.get("trace"):
        print("  trace:")
        for t in d["trace"]:
            cond = t.get("condition", "?")
            res = t.get("result")
            mark = f"{GREEN}true{RESET}" if res else f"{DIM}false{RESET}"
            extra = []
            for key in ("classifier", "label", "score", "truncated", "error", "rule"):
                if key in t:
                    val = t[key]
                    if key == "score" and isinstance(val, (int, float)):
                        val = f"{val:.3f}"
                    extra.append(f"{key}={val}")
            print(f"    - {cond:<22} {mark}  {DIM}{' '.join(extra)}{RESET}")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_validate(a):
    body = {"policy": load_policy(a.policy, a.swap), "prompt": a.prompt,
            "has_images": a.images, "has_tools": a.tools}
    if a.meta:
        body["metadata"] = parse_meta(a.meta)
    t0 = time.time()
    resp, _ = call("POST", "/routing/validate", body)
    print(f"{CYAN}validate{RESET} {a.policy}  ({time.time() - t0:.2f}s)")
    print(f"  prompt       : {a.prompt[:90]}")
    print_decision(resp["decision"])


def cmd_register(a):
    policy = load_policy(a.policy, a.swap)
    if a.name:
        policy["model_name"] = a.name
    # Without do_not_upgrade, Lemonade re-pulls every component with --force, which makes
    # FastFlowLM re-download NPU models that are already on disk.
    body = dict(policy, do_not_upgrade=not a.upgrade)
    resp, _ = call("POST", "/pull", body)
    if "routing" in policy:
        print(f"{GREEN}Registered{RESET} {policy['model_name']} "
              f"({len(policy['routing']['candidates'])} candidates). "
              f"Call it like any other model.")
    else:
        print(f"{GREEN}Registered{RESET} {policy['model_name']} ({policy.get('recipe')}).")
    if a.verbose:
        print(json.dumps(resp, indent=2))


def chat(model, prompt, image=None, meta=None, turns=1, max_tokens=512,
         system=None, tools=False, think=False):
    content = prompt if not image else [image_part(image), {"type": "text", "text": prompt}]
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    # Simulate an earlier conversation so min_turns rules can be demonstrated.
    for i in range(max(0, turns - 1)):
        messages.append({"role": "user", "content": f"(earlier turn {i + 1})"})
        messages.append({"role": "assistant", "content": "ok"})
    messages.append({"role": "user", "content": content})
    body = {"model": model, "messages": messages, "max_tokens": max_tokens,
            "route_trace": True, "stream": False}
    if not think:
        # Reasoning models (Qwen3.5) otherwise spend the whole token budget thinking.
        # Lemonade translates this for every backend, local or cloud.
        body["enable_thinking"] = False
    if meta:
        body["metadata"] = meta
    if tools:
        body["tools"] = [{"type": "function", "function": {
            "name": "noop", "description": "placeholder tool",
            "parameters": {"type": "object", "properties": {}}}}]
    t0 = time.time()
    resp, headers = call("POST", "/chat/completions", body)
    return resp, headers, time.time() - t0


def answer_text(resp):
    try:
        msg = resp["choices"][0]["message"]
    except (KeyError, IndexError):
        return ""
    return (msg.get("content") or msg.get("reasoning_content") or "").strip()


def cmd_ask(a):
    resp, headers, dt = chat(a.model, a.prompt, a.image, parse_meta(a.meta), a.turns,
                             a.max_tokens, tools=a.tools, think=a.think)
    d = resp.get("x_lemonade_route", {})
    usage = resp.get("usage", {})
    print(f"{CYAN}ask{RESET} {a.model}  ({dt:.1f}s, "
          f"{usage.get('prompt_tokens', 0)} in / {usage.get('completion_tokens', 0)} out tokens)")
    print(f"  header x-lemonade-route: {headers.get('x-lemonade-route') or headers.get('X-Lemonade-Route')}")
    print_decision(d, show_trace=not a.quiet)
    text = answer_text(resp)
    print(f"  answer       : {text[:a.chars]}{'...' if len(text) > a.chars else ''}")


def rate_for(model, prices, default_cloud, default_local):
    if model in prices:
        return prices[model]
    return default_cloud if is_cloud(model) else default_local


def cmd_suite(a):
    with open(a.suite, encoding="utf-8") as f:
        suite = json.load(f)
    prices = {}
    for p in a.price or []:  # MODEL=IN,OUT  ($ per 1M tokens)
        m, rates = p.split("=", 1)
        i, o = rates.split(",")
        prices[m] = (float(i), float(o))
    cloud = (a.cloud_in, a.cloud_out)
    local = (a.local_in, a.local_out)

    rows, routed_cost, baseline_cost, passed = [], 0.0, 0.0, 0
    print(f"{CYAN}suite{RESET} {a.suite} -> {a.model}\n")
    hdr = f"{'#':>2}  {'expect':<7} {'got':<28} {'rule':<24} {'ok':<4} {'sec':>5}  {'$ routed':>10} {'$ cloud':>10}  prompt"
    print(BOLD + hdr + RESET)
    for i, case in enumerate(suite, 1):
        img = case.get("image")
        if img and not os.path.isabs(img):
            img = os.path.join(os.path.dirname(os.path.abspath(a.suite)), img)
        resp, _, dt = chat(a.model, case["prompt"], img, case.get("metadata"),
                           case.get("turns", 1), a.max_tokens, tools=case.get("tools", False),
                           think=a.think)
        d = resp.get("x_lemonade_route", {})
        route = d.get("route_to", "?")
        u = resp.get("usage", {})
        tin, tout = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
        est = (d.get("outputs") or {}).get("estimated_cost") or {}
        if route not in prices and "cost_input_per_million" in est and "cost_output_per_million" in est:
            ri, ro = est["cost_input_per_million"], est["cost_output_per_million"]  # the model's own price
        else:
            ri, ro = rate_for(route, prices, cloud, local)
        c_routed = (tin * ri + tout * ro) / 1e6
        c_cloud = (tin * cloud[0] + tout * cloud[1]) / 1e6
        routed_cost += c_routed
        baseline_cost += c_cloud
        expect = case.get("expect", "")
        ok = (expect == "") or (expect == "cloud" and is_cloud(route)) or \
             (expect == "local" and not is_cloud(route)) or (expect == route)
        passed += ok
        mark = f"{GREEN}yes{RESET} " if ok else f"{RED}NO{RESET}  "
        rule = (d.get("matched_rule") or "default")[:24]
        print(f"{i:>2}  {expect:<7} {route[:28]:<28} {rule:<24} {mark} {dt:>5.1f}  "
              f"{c_routed:>10.6f} {c_cloud:>10.6f}  {case['prompt'][:48]}")
        rows.append({"prompt": case["prompt"], "route": route, "rule": d.get("matched_rule"),
                     "seconds": round(dt, 2), "prompt_tokens": tin, "completion_tokens": tout})

    saved = baseline_cost - routed_cost
    pct = (saved / baseline_cost * 100) if baseline_cost else 0
    local_n = sum(1 for r in rows if not is_cloud(r["route"]))
    print(f"\n{BOLD}Routing{RESET}: {local_n}/{len(rows)} requests stayed on this PC, "
          f"{len(rows) - local_n} went to the cloud.  Expectations met: {passed}/{len(rows)}")
    print(f"{BOLD}Tokenomics{RESET} (cloud ${cloud[0]}/{cloud[1]} per 1M in/out, local ${local[0]}/{local[1]}):")
    print(f"  all-cloud baseline : ${baseline_cost:.6f}")
    print(f"  with this router   : ${routed_cost:.6f}")
    print(f"  saved              : {GREEN}${saved:.6f} ({pct:.1f}%){RESET}")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
        print(f"  details written to {a.out}")


def config_dirs(override):
    """Where Lemonade Server keeps user_models.json (first match wins)."""
    dirs = [override] if override else []
    if os.environ.get("USERPROFILE"):
        dirs.append(os.path.join(os.environ["USERPROFILE"], ".config", "lemonade"))
    if os.environ.get("XDG_CONFIG_HOME"):
        dirs.append(os.path.join(os.environ["XDG_CONFIG_HOME"], "lemonade"))
    dirs += [os.path.expanduser("~/.config/lemonade"), "/var/lib/lemonade"]
    return dirs


def add_cloud_provider(name, provider, override):
    """/v1/pull does not store cloud_provider on user cloud entries (Lemonade 2026.51), so a
    priced cloud twin cannot be loaded until the field is added to user_models.json."""
    bare = name[len("user."):] if name.startswith("user.") else name
    unreadable = []
    for d in config_dirs(override):
        path = os.path.join(d, "user_models.json")
        if os.path.isdir(d) and not os.access(d, os.R_OK | os.X_OK):
            unreadable.append(d)  # e.g. /var/lib/lemonade, owned by the Linux service
            continue
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            models = json.load(f)
        if bare not in models:
            continue
        if models[bare].get("cloud_provider") == provider:
            print(f"{GREEN}{name}{RESET} already has cloud_provider={provider} in {path}")
            return
        models[bare]["cloud_provider"] = provider
        try:
            with open(path + ".bak", "w", encoding="utf-8") as f:
                json.dump(json.load(open(path, encoding="utf-8")), f, indent=2)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(models, f, indent=2)
        except PermissionError:
            sys.exit(f"{YELLOW}No write access to {path}.{RESET} Add \"cloud_provider\": \"{provider}\" "
                     f"to the \"{bare}\" entry with sudo, then restart Lemonade Server.")
        print(f"{GREEN}Registered{RESET} {name} and set cloud_provider={provider} in {path} "
              f"(backup: user_models.json.bak).")
        print(f"{YELLOW}Restart Lemonade Server{RESET} so it reloads the entry, then check it with:\n"
              f"  python lemonade_router.py ask {name} \"Say hi in three words\" --max-tokens 300")
        return
    if unreadable:
        sys.exit(f"{YELLOW}{name} is registered, but {', '.join(unreadable)} is only readable by the "
                 f"Lemonade service.{RESET} Run the same command with sudo:\n"
                 f"  sudo {shlex.join([os.path.basename(sys.executable)] + sys.argv)}")
    sys.exit(f"{RED}Could not find {bare} in any user_models.json{RESET} (looked in: "
             f"{', '.join(config_dirs(override))}). Pass --config-dir.")


def cmd_twin(a):
    """Register a priced user.* copy of an existing model (same files, no re-download)."""
    src, _ = call("GET", f"/models/{a.source}")
    if src.get("recipe") == "cloud" and not a.allow_cloud:
        sys.exit(f"{RED}{a.source} is a cloud model.{RESET} Providers that report prices need no twin; "
                 "for one that does not (such as AMD Token Lab), add --allow-cloud.")
    checkpoints = src.get("checkpoints") or {"main": src.get("checkpoint")}
    body = {"model_name": a.name, "checkpoints": checkpoints, "recipe": src["recipe"],
            "labels": [l for l in src.get("labels", []) if l not in ("custom", "hot", "cloud")]}
    if src.get("recipe") == "cloud":
        body["cloud_provider"] = src.get("cloud_provider") or a.source.split(".")[0]
    if a.tier:
        body["cost_tier"] = a.tier
    if a.input is not None:
        body["cost_input_per_million"] = a.input
    if a.output is not None:
        body["cost_output_per_million"] = a.output
    if a.latency is not None:
        body["latency_ms_hint"] = a.latency
    if a.no_think:
        if src.get("recipe") != "llamacpp":
            sys.exit(f"{RED}--no-think only applies to llamacpp models{RESET} ({a.source} uses {src.get('recipe')}).")
        # Saved with the model, so the twin answers without reasoning for every client,
        # including agents that do not send enable_thinking=false themselves.
        body["recipe_options"] = {"llamacpp_args": "--chat-template-kwargs '{\"enable_thinking\": false}'"}
    call("POST", "/pull", body)
    if src.get("recipe") == "cloud":
        add_cloud_provider(a.name, body["cloud_provider"], a.config_dir)
        return
    after, _ = call("GET", f"/models/{a.name}")
    shown = {k: after.get(k) for k in ("cost_tier", "cost_input_per_million",
                                       "cost_output_per_million", "latency_ms_hint")
             if after.get(k) is not None}
    print(f"{GREEN}Registered{RESET} {a.name} (files of {a.source}) "
          f"cost={json.dumps(shown) if shown else '(none)'}"
          f"{' thinking=off' if a.no_think else ''}")


def cmd_decide(a):
    q = {"type": "noul", "instructions": a.question}
    body = {"model": a.model, "state": a.text, "questions": {"q": q}}
    t0 = time.time()
    resp, _ = call("POST", "/systemone", body)
    ans = resp["answers"]["q"]
    p = ans.get("noul")
    bar = "#" * int(round((p or 0) * 20))
    print(f"{CYAN}{a.model}{RESET} ({time.time() - t0:.2f}s)  p(yes)={p:.3f} |{bar:<20}|  {a.text[:70]}")


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="dry-run a policy file against a prompt")
    v.add_argument("policy")
    v.add_argument("prompt")
    v.add_argument("--images", action="store_true", help="simulate a request that carries an image")
    v.add_argument("--tools", action="store_true", help="simulate a request that carries tools")
    v.add_argument("--meta", nargs="*", help="metadata key=value pairs")
    v.add_argument("--swap", nargs="*", help="replace model names: OLD=NEW")
    v.set_defaults(fn=cmd_validate)

    r = sub.add_parser("register", help="register / update a router policy (or any model JSON)")
    r.add_argument("policy")
    r.add_argument("--name", help="override model_name")
    r.add_argument("--swap", nargs="*", help="replace model names: OLD=NEW")
    r.add_argument("--upgrade", action="store_true",
                   help="also re-check component models for upstream updates (slow for NPU models)")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_register)

    k = sub.add_parser("ask", help="send one chat request through a model or router")
    k.add_argument("model")
    k.add_argument("prompt")
    k.add_argument("--image", help="attach a local image file")
    k.add_argument("--meta", nargs="*", help="metadata key=value pairs")
    k.add_argument("--turns", type=int, default=1, help="pretend the chat already has N user turns")
    k.add_argument("--tools", action="store_true", help="attach a placeholder tool definition")
    k.add_argument("--max-tokens", type=int, default=512)
    k.add_argument("--chars", type=int, default=300, help="answer characters to print")
    k.add_argument("-q", "--quiet", action="store_true", help="hide the per-condition trace")
    k.add_argument("--think", action="store_true", help="let reasoning models think (off by default)")
    k.set_defaults(fn=cmd_ask)

    s = sub.add_parser("suite", help="run a prompt suite and report routing + cost")
    s.add_argument("model")
    s.add_argument("suite")
    s.add_argument("--cloud-in", type=float, default=float(os.environ.get("CLOUD_INPUT_PER_M", 0.95)))
    s.add_argument("--cloud-out", type=float, default=float(os.environ.get("CLOUD_OUTPUT_PER_M", 4.00)))
    s.add_argument("--local-in", type=float, default=float(os.environ.get("LOCAL_INPUT_PER_M", 0.0)))
    s.add_argument("--local-out", type=float, default=float(os.environ.get("LOCAL_OUTPUT_PER_M", 0.0)))
    s.add_argument("--price", nargs="*", help="per-model rates MODEL=IN,OUT ($/1M tokens)")
    s.add_argument("--max-tokens", type=int, default=400)
    s.add_argument("--out", help="write per-request details to a JSON file")
    s.add_argument("--think", action="store_true", help="let reasoning models think (off by default)")
    s.set_defaults(fn=cmd_suite)

    t = sub.add_parser("twin", help="register a priced user.* copy of a local model")
    t.add_argument("source", help="existing model id, e.g. Qwen3.5-9B-GGUF")
    t.add_argument("name", help="new model id, must start with user.")
    t.add_argument("--tier", choices=["free", "low", "medium", "high"])
    t.add_argument("--input", type=float, help="$ per 1M input tokens")
    t.add_argument("--output", type=float, help="$ per 1M output tokens")
    t.add_argument("--latency", type=float, help="latency hint in ms (reported only)")
    t.add_argument("--no-think", action="store_true",
                   help="save the twin with reasoning turned off (llamacpp models such as Qwen3.5)")
    t.add_argument("--allow-cloud", action="store_true",
                   help="price a cloud model whose provider reports no prices (edits user_models.json)")
    t.add_argument("--config-dir", help="Lemonade config folder holding user_models.json")
    t.set_defaults(fn=cmd_twin)

    d = sub.add_parser("decide", help="ask a decision model a yes/no question")
    d.add_argument("model")
    d.add_argument("text")
    d.add_argument("--question", default="Does this text contain personal information about a "
                   "specific, named person, such as their salary, compensation, equity, email, SSN, "
                   "bank details, health or performance?",
                   help="yes/no question (default: the PII question used by routers 02, 06, 08 and 10)")
    d.set_defaults(fn=cmd_decide)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
