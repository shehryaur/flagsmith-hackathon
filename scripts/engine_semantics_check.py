from flag_engine.engine import get_evaluation_result
def seg(key, name, rules, value, prio):
    return {"key": key, "name": name, "rules": rules,
            "overrides": [{"key": f"o{key}", "name": "support_tier", "enabled": True, "value": value, "priority": prio}]}
def cond(p, op, v): return {"property": p, "operator": op, "value": v}
ctx_base = {
  "environment": {"key": "env", "name": "dev"},
  "features": {"support_tier": {"key": "f1", "name": "support_tier", "enabled": True, "value": "none"}},
  "segments": {
    # standard at priority 0 (inverted), premium at 1; DNF: ANY[ALL[ltv>=500], ALL[plan IN pro,enterprise; tickets>=3]]
    "1": seg("1", "standard", [{"type": "ANY", "rules": [{"type": "ALL", "conditions": [cond("plan", "IN", "pro,enterprise")]}]}], "standard", 0),
    "2": seg("2", "premium", [{"type": "ANY", "rules": [
        {"type": "ALL", "conditions": [cond("ltv_usd", "GREATER_THAN_INCLUSIVE", "500")]},
        {"type": "ALL", "conditions": [cond("plan", "IN", "pro,enterprise"), cond("tickets", "GREATER_THAN_INCLUSIVE", "3")]}]}], "premium", 1),
    "3": seg("3", "beta_in", [{"type": "ALL", "conditions": [cond("is_beta_tester", "IN", "true,True")]}], "standard", 2),
    "4": seg("4", "ver_nosemver", [{"type": "ALL", "conditions": [cond("app_version", "GREATER_THAN_INCLUSIVE", "3.2.0")]}], "standard", 3),
    "5": seg("5", "ver_semver", [{"type": "ALL", "conditions": [cond("app_version", "GREATER_THAN_INCLUSIVE", "3.2.0:semver")]}], "standard", 4),
  }}
def run(traits):
    ctx = {**ctx_base, "identity": {"identifier": "u", "traits": traits}}
    r = get_evaluation_result(ctx)
    f = r["flags"]["support_tier"]
    return f["value"], f["reason"], [s["name"] for s in r["segments"]]
print("pro+3 tickets:", run({"plan": "pro", "tickets": 4}))
print("ltv 500.0 free:", run({"plan": "free", "ltv_usd": 500.0}))
print("beta bool True:", run({"is_beta_tester": True}))
print("app 3.10.0:", run({"app_version": "3.10.0"}))
print("app 3.1.0:", run({"app_version": "3.1.0"}))
