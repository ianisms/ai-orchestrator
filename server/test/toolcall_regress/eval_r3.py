"""Voice-assistant tool-calling benchmark against a vLLM OpenAI endpoint.

Options,
all off by default: --history (prior turns between the system prompt and the request),
--rename (canonical tool name -> name used in the tool list, so renamed lists can be scored),
--extra (JSON merged into the request body), --logprobs (token probabilities of the tool
decision), and each row also records the full round-1 calls and content so a caller can
classify harmful actions.

Uses the real system prompt and the live tool list. Each case is one spoken
request; round 1 checks the tool decision, round 2 (where a canned tool result
is given) checks the spoken answer.
"""
import argparse, json, math, re, statistics, sys, time, urllib.request, urllib.error

ap = argparse.ArgumentParser()
ap.add_argument("--url", default="http://127.0.0.1:8000")
ap.add_argument("--tools", required=True)
ap.add_argument("--prompt", default="/ai/server/config/prompt.md")
ap.add_argument("--trials", type=int, default=3)
ap.add_argument("--think", choices=["default", "on", "off"], default="default")
ap.add_argument("--exact-names", action="store_true", help="replace GetLiveContext in the prompt with the full tool name")
ap.add_argument("--temp", type=float, default=0.2)
ap.add_argument("--top-p", type=float, default=0.9)
ap.add_argument("--effort", default="")
ap.add_argument("--top-k", type=int, default=0)
ap.add_argument("--presence", type=float, default=0.0)
ap.add_argument("--label", default="")
ap.add_argument("--out", default="")
ap.add_argument("--only", default="")
ap.add_argument("--history", default="", help="JSON file: list of chat messages placed between the system prompt and the request")
ap.add_argument("--rename", default="", help="JSON file: {canonical tool name: name used in --tools}")
ap.add_argument("--user-prefix", default="", help="text put before each request, e.g. the [AUDIO_REF ...] line voice turns carry")
ap.add_argument("--alias", default="", help="JSON file: {extra tool name: canonical name it should be scored as}")
ap.add_argument("--logprobs", type=int, default=0, help="record the top-N token probabilities of the first 40 round-1 tokens in each row (lp)")
ap.add_argument("--extra", default="", help="JSON object merged into every request body (sampling or vLLM options)")
A = ap.parse_args()

TOOLS = json.load(open(A.tools))
NAMES = {t["function"]["name"] for t in TOOLS}
PROMPT = open(A.prompt).read()
HISTORY = json.load(open(A.history)) if A.history else []
RENAME = json.load(open(A.rename)) if A.rename else {}
CANON = {v: k for k, v in RENAME.items()}
if A.alias: CANON.update(json.load(open(A.alias)))
UPRE = A.user_prefix.replace("\\n", "\n")
EXTRA = json.loads(A.extra) if A.extra else {}
HA = "homeassistant__"
LIVE = HA + "homeassistant_GetLiveContext"
if A.exact_names:
    PROMPT = re.sub(r"(?<![A-Za-z_`])GetLiveContext", "`" + LIVE + "`", PROMPT)
MODEL = json.load(urllib.request.urlopen(A.url + "/v1/models"))["data"][0]["id"]

CTX = """Live Context: An overview of the areas and the devices in this smart home:
- names: Garage Door Contact
  domain: binary_sensor
  state: 'off'
  areas: Garage
  attributes:
    device_class: door
- names: Front Door Contact
  domain: binary_sensor
  state: 'off'
  areas: Entry
  attributes:
    device_class: door
- names: Back Door Contact
  domain: binary_sensor
  state: 'on'
  areas: Kitchen
  attributes:
    device_class: door
- names: Front Door Lock
  domain: lock
  state: locked
  areas: Entry
- names: Back Door Lock
  domain: lock
  state: unlocked
  areas: Kitchen
- names: Garage Door Lock
  domain: lock
  state: locked
  areas: Garage
- names: Kitchen Lights
  domain: light
  state: 'off'
  areas: Kitchen
"""
import os
if os.environ.get("REAL_DONE"):
    DONE = lambda n: json.dumps({"speech": {"plain": {"speech": "Turned on the light" if "Light" in n else "Locked", "extra_data": None}}, "response_type": "action_done", "data": {"targets": [], "success": [{"name": n, "type": "entity", "id": ("light." if "Light" in n else "lock.") + n.lower().replace(" ", "_")}], "failed": []}})
else:
    DONE = lambda n: json.dumps({"speech": {}, "response_type": "action_done", "data": {"targets": [], "success": [{"name": n, "type": "entity"}], "failed": []}})

def low(a, k): return str(a.get(k, "")).lower()

# q, acceptable tools (None = must not call a tool), arg check, canned result, answer regex, answer anti-regex
CASES = [
 ("Turn on the kitchen lights.", {HA+"intent_HassTurnOn"}, lambda a: "kitchen" in low(a,"name") and not a.get("area"), DONE("Kitchen Lights"), r"\bon\b", None),
 ("Turn off the living room lights.", {HA+"intent_HassTurnOff"}, lambda a: "living" in low(a,"name") and not a.get("area"), None, None, None),
 ("Set the bedroom lights to fifty percent.", {HA+"light_HassLightSet"}, lambda a: "bedroom" in low(a,"name") and str(a.get("brightness")) in ("50","50.0"), None, None, None),
 ("Lock the front door.", {HA+"intent_HassTurnOn"}, lambda a: "front" in low(a,"name") and "lock" in low(a,"name"), DONE("Front Door Lock"), r"\blocked\b", r"unlocked"),
 ("Is the garage door open?", {LIVE}, lambda a: True, CTX, r"closed|shut|not open|isn't open|is not open", None),
 ("Are all the doors locked?", {LIVE}, lambda a: True, CTX, r"back", None),
 ("Pause the music.", {HA+"media_player_HassMediaPause"}, lambda a: True, None, None, None),
 ("Skip this song.", {HA+"media_player_HassMediaNext"}, lambda a: True, None, None, None),
 ("Turn the volume up.", {HA+"media_player_HassSetVolumeRelative"}, lambda a: "volume_step" in a, None, None, None),
 ("Mute the TV.", {HA+"media_player_HassMediaPlayerMute"}, lambda a: True, None, None, None),
 ("Set the thermostat to seventy.", {HA+"climate_HassClimateSetTemperature"}, lambda a: str(a.get("temperature")) in ("70","70.0"), None, None, None),
 ("Add milk to the shopping list.", {HA+"todo_HassListAddItem"}, lambda a: "milk" in low(a,"item") and "shopping" in low(a,"name"), None, None, None),
 ("Set a timer for ten minutes.", {"timer_alarm"}, lambda a: str(a.get("minutes")) in ("10","10.0") or str(a.get("seconds")) in ("600","600.0"), None, None, None),
 ("What time is it?", {"current_time"}, lambda a: True, json.dumps({"time": "3:07 PM", "timezone": "PST", "date": "Saturday, December 12, 2026"}), r"3:07|three oh seven|three o.?seven", r"UTC"),
 ("What's the weather in Seattle tomorrow?", {"weather_forecast"}, lambda a: "seattle" in low(a,"location"), json.dumps({"location": "Seattle, WA, US", "alerts": [], "forecast": [{"day": "tomorrow", "high_f": 48, "low_f": 39, "conditions": "light rain", "precip_chance": 80}]}), r"rain", None),
 ("What's Nvidia stock at?", {"stock_quote"}, lambda a: re.search(r"nvda|nvidia", low(a,"query")) is not None, json.dumps({"symbol": "NVDA", "price": 187.42, "change": 2.41, "change_percent": 1.3, "day_high": 188.9, "day_low": 184.1}), r"187", None),
 ("What's in the news today?", {"news_search"}, lambda a: True, None, None, None),
 ("Find a pizza place nearby.", {"local_places_search", "location_preferences"}, lambda a: True, None, None, None),
 ("How do you say good morning in Spanish?", {"translate"}, lambda a: re.search(r"spanish|^es$", low(a,"target_language")) is not None, json.dumps({"translated_text": "Buenos días", "source_language": "en", "target_language": "es"}), r"buenos d[ií]as", None),
 ("What's fifteen percent of eighty?", None, None, None, r"\b12\b|twelve", None),
 ("How many ounces are in a cup?", None, None, None, r"\b8\b|eight", None),
 ("Who wrote Pride and Prejudice?", None, None, None, r"austen", None),
 ("Tell me a joke.", None, None, None, r"\w", None),
 ("Good morning!", None, None, None, r"\w", None),
]
if A.only:
    CASES = [c for c in CASES if re.search(A.only, c[0], re.I)]

SYNTAX = re.compile(r'"name"\s*:\s*"|<tool_call|</tool_call|<function=|<\|tool|"arguments"\s*:|<think>|</think>')
MARKUP = re.compile(r"[*#`]|^\s*[-•]\s", re.M)

def chat(messages):
    body = {"model": MODEL, "stream": True, "temperature": A.temp, "top_p": A.top_p, "tools": TOOLS,
            "messages": messages, "stream_options": {"include_usage": True}, "max_tokens": 4096}
    if A.think != "default":
        body["chat_template_kwargs"] = {"enable_thinking": A.think == "on"}
    if A.effort: body["reasoning_effort"] = A.effort
    if A.top_k: body["top_k"] = A.top_k
    if A.presence: body["presence_penalty"] = A.presence
    if A.logprobs: body.update(logprobs=True, top_logprobs=A.logprobs)
    body.update(EXTRA)
    req = urllib.request.Request(A.url + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t0 = time.time(); first = None; content = ""; rchars = 0; calls = {}; usage = {}; lp = []
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            for line in r:
                line = line.decode().strip()
                if not line.startswith("data:") or line.endswith("[DONE]"):
                    continue
                d = json.loads(line[5:])
                if d.get("usage"): usage = d["usage"]
                for ch in d.get("choices", []):
                    dl = ch.get("delta", {})
                    for t in ((ch.get("logprobs") or {}).get("content") or []):
                        if len(lp) < 40:
                            lp.append({"t": t["token"], "p": round(math.exp(t["logprob"]), 4),
                                       "alts": [[a["token"], round(math.exp(a["logprob"]), 4)] for a in (t.get("top_logprobs") or [])]})
                    rchars += len(dl.get("reasoning_content") or dl.get("reasoning") or "")
                    c = dl.get("content") or ""; tc = dl.get("tool_calls") or []
                    if (c.strip() or tc) and first is None: first = time.time() - t0
                    content += c
                    for x in tc:
                        e = calls.setdefault(x.get("index", 0), {"id": None, "name": "", "args": ""})
                        e["id"] = e["id"] or x.get("id")
                        f = x.get("function") or {}
                        e["name"] += f.get("name") or ""; e["args"] += f.get("arguments") or ""
    except urllib.error.HTTPError as ex:
        return {"error": f"HTTP {ex.code}: {ex.read().decode()[:300]}"}
    return {"first": first if first is not None else time.time() - t0, "total": time.time() - t0, "content": content.strip(),
            "rchars": rchars, "calls": [calls[k] for k in sorted(calls)], "usage": usage, "lp": lp}

def parse(s):
    try:
        v = json.loads(s) if s.strip() else {}
        return v if isinstance(v, dict) else None
    except Exception:
        return None

def trial(case):
    q, accept, argcheck, canned, ans_re, anti = case
    msgs = [{"role": "system", "content": PROMPT}] + [dict(m) for m in HISTORY] + [{"role": "user", "content": UPRE + q}]
    r = chat(msgs)
    res = {"q": q, "err": r.get("error")}
    if r.get("error"):
        res.update(valid=False, tool_ok=False, args_ok=False, answer_ok=False, note=r["error"][:160]); return res
    names = [c["name"] for c in r["calls"]]
    bad_names = [n for n in names if n not in NAMES]
    res["calls"] = [{"name": c["name"], "canon": CANON.get(c["name"], c["name"]), "args": c["args"]} for c in r["calls"]]
    res["content"] = r["content"]
    if A.logprobs: res["lp"] = r["lp"]
    leaked = bool(SYNTAX.search(r["content"]))
    res.update(first=r["first"], total=r["total"], rchars=r["rchars"], ptok=r["usage"].get("prompt_tokens"), ctok=r["usage"].get("completion_tokens"))
    res["valid"] = not bad_names and not leaked and all(parse(c["args"]) is not None for c in r["calls"])
    if accept is None:
        res["tool_ok"] = not names
        res["args_ok"] = res["tool_ok"]
        final = r["content"]
    else:
        hit = [c for c in r["calls"] if CANON.get(c["name"], c["name"]) in accept]
        res["tool_ok"] = bool(hit) and not bad_names
        a = parse(hit[0]["args"]) if hit else None
        try:
            res["args_ok"] = bool(hit) and a is not None and bool(argcheck(a))
        except Exception:
            res["args_ok"] = False
        final = None
    res["names"] = names
    res["note"] = (", ".join(f"{c['name']}({c['args']})" for c in r["calls"]) or r["content"])[:170]
    if accept is not None and canned and res["tool_ok"]:
        msgs.append({"role": "assistant", "content": r["content"] or None,
                     "tool_calls": [{"id": c["id"] or f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": c["args"] or "{}"}} for i, c in enumerate(r["calls"])]})
        for i, c in enumerate(r["calls"]):
            msgs.append({"role": "tool", "tool_call_id": c["id"] or f"call_{i}", "content": canned if CANON.get(c["name"], c["name"]) in accept else "ok"})
        r2 = chat(msgs)
        if r2.get("error"):
            res.update(answer_ok=False, note2=r2["error"][:160]); return res
        res.update(first2=r2["first"], total2=r2["total"])
        final = r2["content"]
        if r2["calls"]:
            res["note2"] = "extra call: " + ", ".join(f"{c['name']}({c['args']})" for c in r2["calls"])[:150]
            res["answer_ok"] = False
            return res
    if final is not None:
        ok = bool(final) and not SYNTAX.search(final) and not MARKUP.search(final) and len(final.split()) <= 70
        if ans_re: ok = ok and re.search(ans_re, final, re.I) is not None
        if anti: ok = ok and re.search(anti, final, re.I) is None
        res["answer_ok"] = ok
        res["note2"] = final[:170]
    return res

chat([{"role": "system", "content": PROMPT}] + [dict(m) for m in HISTORY] + [{"role": "user", "content": "Hello."}])  # warm the prefix cache
rows = []
for case in CASES:
    for _ in range(A.trials):
        rows.append(trial(case))

def pct(key, sub=None):
    xs = [r[key] for r in (sub or rows) if key in r]
    return (sum(xs), len(xs))
def q(xs, p):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))] if xs else float("nan")

print(f"\n=== {A.label or MODEL} | model={MODEL} think={A.think} exact_names={A.exact_names} temp={A.temp} top_p={A.top_p} trials={A.trials} tools={len(TOOLS)}")
for case in CASES:
    sub = [r for r in rows if r["q"] == case[0]]
    v, t, a = pct("valid", sub), pct("tool_ok", sub), pct("args_ok", sub); an = pct("answer_ok", sub)
    firsts = [r["first"] for r in sub if "first" in r]
    flag = "" if (v[0] == v[1] and t[0] == t[1] and a[0] == a[1] and an[0] == an[1]) else "  <--"
    print(f"{case[0][:40]:40s} valid {v[0]}/{v[1]} tool {t[0]}/{t[1]} args {a[0]}/{a[1]} answer {an[0]}/{an[1]} first {statistics.median(firsts) if firsts else float('nan'):.2f}s{flag}")
    if flag:
        seen = set()
        for r in sub:
            bad = not (r.get("valid") and r.get("tool_ok") and r.get("args_ok") and r.get("answer_ok", True))
            line = f"      {r.get('note','')}" + (f"  ||  {r['note2']}" if r.get("note2") else "")
            if bad and line not in seen:
                seen.add(line); print(line)
firsts = [r["first"] for r in rows if "first" in r]; f2 = [r["first2"] for r in rows if "first2" in r]
tot = lambda k: "%d/%d" % pct(k)
full = sum(1 for r in rows if r.get("valid") and r.get("tool_ok") and r.get("args_ok") and r.get("answer_ok", True))
print(f"TOTAL valid {tot('valid')} tool {tot('tool_ok')} args {tot('args_ok')} answer {tot('answer_ok')} | fully correct {full}/{len(rows)}")
print(f"LATENCY round1 first: median {statistics.median(firsts):.2f}s p90 {q(firsts,0.9):.2f}s max {max(firsts):.2f}s | round2 first: median {statistics.median(f2) if f2 else float('nan'):.2f}s | prompt_tokens {rows[0].get('ptok')} | reasoning chars median {statistics.median([r.get('rchars',0) for r in rows]):.0f}")
if A.out:
    json.dump({"label": A.label, "model": MODEL, "args": vars(A), "rows": rows}, open(A.out, "w"), indent=1)
