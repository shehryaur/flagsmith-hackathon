"""Bootstrap the local self-hosted Flagsmith for Condition (idempotent).

    uv run python scripts/infra/bootstrap.py [-v]

Creates (or finds) and records in .env:
  admin user (superuser, via `manage.py shell` in the API container) + its API token
  organisation "condition" + an Organisation (master) API key for the flagsmith CLI
  project "hillstrom-replay", environment "Production" (client key + a server-side key)
  multivariate feature `email_campaign`: control value "none", variants with keys
      mens / womens (string values "mens" / "womens"), env-default weights 33.33/33.33
  the Flagsmith-database warehouse connection (so POST /api/v1/events/ is accepted)

Secrets are never printed in full. Requires scripts/infra/up.sh to have been run.
"""

from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
import time

import requests

from _fs import DEFAULT_API_URL, APIError, Client, read_env, redact, write_env

ORG_NAME = "condition"
PROJECT_NAME = "hillstrom-replay"
ENV_NAME = "Production"
FEATURE = "email_campaign"
CONTROL_VALUE = "none"
VARIANTS = [("mens", "mens"), ("womens", "womens")]  # (key, string value)
DEFAULT_WEIGHT = 33.33  # env-default allocation per variant; control = remainder
ADMIN_EMAIL = "admin@condition.local"
API_CONTAINER = "condition-flagsmith-1"
PG_DSN = "postgresql://postgres:password@localhost:5432/flagsmith"


def log(msg: str) -> None:
    print(f"==> {msg}")


def wait_health(base: str) -> None:
    for _ in range(90):
        try:
            if requests.get(f"{base}/health/", timeout=3).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    sys.exit(f"Flagsmith not healthy at {base}; run scripts/infra/up.sh")


def ensure_admin_user(email: str, password: str) -> None:
    """Create/refresh a superuser inside the API container. The script (which
    contains the password) goes over stdin, so it never appears in `ps`."""
    script = f"""
from users.models import FFAdminUser
u = FFAdminUser.objects.filter(email__iexact={email!r}).first()
created = u is None
if created:
    u = FFAdminUser.objects.create_superuser(email={email!r}, password={password!r},
        first_name="Condition", last_name="Admin", sign_up_type="NO_INVITE")
else:
    u.set_password({password!r}); u.is_active = True; u.save()
print("ADMIN_USER", "created" if created else "exists", u.id)
"""
    r = subprocess.run(
        ["docker", "exec", "-i", API_CONTAINER, "python", "manage.py", "shell"],
        input=script, capture_output=True, text=True,
    )
    line = next((l for l in r.stdout.splitlines() if l.startswith("ADMIN_USER")), None)
    if r.returncode != 0 or not line:
        sys.exit(f"admin user creation failed:\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    log(f"admin user {email}: {line.split()[1]} (id {line.split()[2]})")


def login(base: str, email: str, password: str) -> str:
    r = requests.post(f"{base}/api/v1/auth/login/", json={"email": email, "password": password}, timeout=30)
    if not r.ok:
        sys.exit(f"login failed: HTTP {r.status_code} {r.text[:300]}")
    return r.json()["key"]


def find(items: list[dict], **kv) -> dict | None:
    return next((i for i in items if all(i.get(k) == v for k, v in kv.items())), None)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--rotate-org-key", action="store_true", help="mint a new Organisation API key even if .env has a working one")
    args = ap.parse_args()

    env = read_env()
    base = env.get("FLAGSMITH_API_URL", DEFAULT_API_URL).rstrip("/")
    wait_health(base)
    ver = requests.get(f"{base}/version/", timeout=10).json()
    log(f"server {ver.get('image_tag')} experimentation_enabled={ver.get('experimentation_enabled')} is_saas={ver.get('is_saas')}")
    if not ver.get("experimentation_enabled"):
        sys.exit("EXPERIMENTATION_ENABLED is not true on the server")

    # 1. admin user + token -------------------------------------------------
    email = env.get("FLAGSMITH_ADMIN_EMAIL", ADMIN_EMAIL)
    password = env.get("FLAGSMITH_ADMIN_PASSWORD") or secrets.token_urlsafe(18)
    ensure_admin_user(email, password)
    token = login(base, email, password)
    write_env({"FLAGSMITH_API_URL": base, "FLAGSMITH_ADMIN_EMAIL": email,
               "FLAGSMITH_ADMIN_PASSWORD": password, "FLAGSMITH_ADMIN_TOKEN": token})
    log(f"admin token {redact(token)}")
    c = Client(base, f"Token {token}", verbose=args.verbose)

    # 2. organisation ---------------------------------------------------------
    org = find(c.list_all("/api/v1/organisations/"), name=ORG_NAME)
    if org is None:
        org = c.post("/api/v1/organisations/", {"name": ORG_NAME})
        log(f"organisation {ORG_NAME!r} created (id {org['id']})")
    else:
        log(f"organisation {ORG_NAME!r} exists (id {org['id']})")
    org_id = org["id"]

    # 3. organisation API key for the CLI -------------------------------------
    host_var = "FLAGSMITH_API_KEY_" + base.split("://", 1)[-1].replace("-", "__").replace(".", "_").replace(":", "_")
    org_key = env.get(host_var)
    if org_key and not args.rotate_org_key:
        ok = requests.get(f"{base}/api/v1/projects/", headers={"Authorization": f"Api-Key {org_key}"}, timeout=10).ok
        if not ok:
            org_key = None
    else:
        org_key = None
    if org_key is None:
        k = c.post(f"/api/v1/organisations/{org_id}/master-api-keys/", {"name": f"condition-cli-{int(time.time())}", "is_admin": True})
        org_key = k["key"]
        log(f"organisation API key created ({k['prefix']}…) -> {host_var}")
    else:
        log(f"organisation API key in .env still valid ({redact(org_key)})")

    # 4. project ----------------------------------------------------------------
    proj = find(c.list_all(f"/api/v1/projects/?organisation={org_id}"), name=PROJECT_NAME)
    if proj is None:
        proj = c.post("/api/v1/projects/", {"name": PROJECT_NAME, "organisation": org_id})
        log(f"project {PROJECT_NAME!r} created (id {proj['id']})")
    else:
        log(f"project {PROJECT_NAME!r} exists (id {proj['id']})")
    pid = proj["id"]

    # 5. environment ------------------------------------------------------------
    envs = c.list_all(f"/api/v1/environments/?project={pid}")
    e = find(envs, name=ENV_NAME)
    if e is None:
        e = c.post("/api/v1/environments/", {"name": ENV_NAME, "project": pid})
        log(f"environment {ENV_NAME!r} created (id {e['id']})")
    else:
        log(f"environment {ENV_NAME!r} exists (id {e['id']})")
    env_key, env_id = e["api_key"], e["id"]
    if e.get("minimum_change_request_approvals"):
        c.patch(f"/api/v1/environments/{env_key}/", {"name": ENV_NAME, "minimum_change_request_approvals": None})
        log("change requests disabled on environment")

    # 6. server-side key ---------------------------------------------------------
    ser_keys = c.get(f"/api/v1/environments/{env_key}/api-keys/")
    ser = find(ser_keys, name="condition-server", active=True)
    if ser is None:
        ser = c.post(f"/api/v1/environments/{env_key}/api-keys/", {"name": "condition-server"})
        log(f"server-side key created ({redact(ser['key'], 6)})")
    else:
        log(f"server-side key exists ({redact(ser['key'], 6)})")

    # 7. multivariate feature ------------------------------------------------------
    feats = c.list_all(f"/api/v1/projects/{pid}/features/?search={FEATURE}")
    f = find(feats, name=FEATURE)
    if f is None:
        f = c.post(f"/api/v1/projects/{pid}/features/", {
            "name": FEATURE, "type": "MULTIVARIATE", "initial_value": CONTROL_VALUE,
            "default_enabled": True,
            "description": "Hillstrom replay: control=none (no email), variants mens/womens",
        })
        log(f"feature {FEATURE!r} created (id {f['id']})")
    else:
        log(f"feature {FEATURE!r} exists (id {f['id']}, type {f.get('type')})")
    fid = f["id"]
    opts = c.list_all(f"/api/v1/projects/{pid}/features/{fid}/mv-options/")
    for key, value in VARIANTS:
        o = find(opts, key=key) or find(opts, string_value=value)
        if o is None:
            o = c.post(f"/api/v1/projects/{pid}/features/{fid}/mv-options/", {
                "feature": fid, "type": "unicode", "string_value": value, "key": key,
                "default_percentage_allocation": DEFAULT_WEIGHT,
            })
            log(f"variant {key!r} created (option id {o['id']})")
        elif o.get("key") != key:
            o = c.patch(f"/api/v1/projects/{pid}/features/{fid}/mv-options/{o['id']}/", {"key": key, "feature": fid})
            log(f"variant {key!r} key set (option id {o['id']})")
        else:
            log(f"variant {key!r} exists (option id {o['id']})")
    opts = c.list_all(f"/api/v1/projects/{pid}/features/{fid}/mv-options/")
    f = c.get(f"/api/v1/projects/{pid}/features/{fid}/")
    if f.get("type") != "MULTIVARIATE":
        sys.exit(f"feature type is {f.get('type')!r}, expected MULTIVARIATE")

    # 8. warehouse connection to the Flagsmith database -----------------------------
    wh = c.get(f"/api/v1/environments/{env_key}/warehouse-connections/")
    conn = next((w for w in wh if w.get("config") == {"source": "flagsmith_database"}), None)
    if conn is None and wh:
        sys.exit(f"environment already has a non-Flagsmith warehouse connection: {wh}")
    if conn is None:
        try:
            conn = c.post(f"/api/v1/environments/{env_key}/warehouse-connections/",
                          {"warehouse_type": "postgres", "config": {"source": "flagsmith_database"}})
            log(f"warehouse connection created (id {conn['id']}, status {conn.get('status')})")
        except APIError as exc:
            sys.exit(f"warehouse connection failed: {exc}")
    else:
        log(f"warehouse connection exists (id {conn['id']}, status {conn.get('status')})")

    # 9. write .env -----------------------------------------------------------------
    sdk_host_var = "FLAGSMITH_ENVIRONMENT_KEY_" + base.split("://", 1)[-1].replace("-", "__").replace(".", "_").replace(":", "_")
    updates = {
        "FLAGSMITH_API_URL": base,
        host_var: org_key,                                # CLI Admin API credential (Api-Key)
        "FLAGSMITH_ORGANISATION": str(org_id),
        "FLAGSMITH_PROJECT": str(pid),
        "FLAGSMITH_ENVIRONMENT": env_key,                 # CLI environment context (client-side key)
        sdk_host_var: ser["key"],                         # CLI SDK credential (server-side key: env document, evaluate)
        "FLAGSMITH_CLIENT_ENVIRONMENT_KEY": env_key,
        "FLAGSMITH_SERVER_KEY": ser["key"],
        "FLAGSMITH_ORG_ID": str(org_id),
        "FLAGSMITH_PROJECT_ID": str(pid),
        "FLAGSMITH_ENVIRONMENT_ID": str(env_id),
        "FLAGSMITH_FEATURE_NAME": FEATURE,
        "FLAGSMITH_FEATURE_ID": str(fid),
        "FLAGSMITH_VARIANT_OPTION_IDS": ",".join(f"{o['key']}:{o['id']}" for o in opts),
        "FLAGSMITH_WAREHOUSE_CONNECTION_ID": str(conn["id"]),
        "CONDITION_PG_DSN": PG_DSN,
        "CONDITION_EVENTS_TABLE": "experimentation_sdkexperimentationevent",
    }
    write_env(updates)
    log(f"wrote {len(updates)} keys to .env (mode 600)")
    for k, v in updates.items():
        secret = "KEY" in k and "ID" not in k or k == "FLAGSMITH_ENVIRONMENT"
        print(f"    {k}={redact(v) if secret else v}")


if __name__ == "__main__":
    main()
