#!/usr/bin/env python3
"""Ask SubQ (subq-savant-1.4) a question with the full Flagsmith source bundle in context.

Usage:
  python3 -I tools/subq.py --question q.md [--attach file ...] [--no-bundle] [--out answer.md]
The bundle (Flagsmith API + CLI + engine source, ~1.2M tokens) is at vendor/flagsmith_bundle.txt.
Attachments (our own code, plans) are appended after the bundle. Answers are cached by content hash
in .subq_cache/. The API key is read from ~/.config/subq/api_key and never printed.
"""
import argparse, hashlib, json, os, pathlib, sys, urllib.request, urllib.error

ROOT = pathlib.Path(__file__).resolve().parent.parent
BUNDLE = ROOT / "vendor" / "flagsmith_bundle.txt"
CACHE = ROOT / ".subq_cache"

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", required=True)
    ap.add_argument("--attach", nargs="*", default=[])
    ap.add_argument("--no-bundle", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--max-tokens", type=int, default=64000)
    a = ap.parse_args()
    parts = []
    if not a.no_bundle:
        parts.append(BUNDLE.read_text())
    for f in a.attach:
        p = pathlib.Path(f)
        parts.append(f"\n\n=== ATTACHED FILE: {p} ===\n{p.read_text()}")
    parts.append("\n\n=== QUESTION ===\n" + pathlib.Path(a.question).read_text())
    content = "".join(parts)
    h = hashlib.sha256(content.encode()).hexdigest()[:16]
    CACHE.mkdir(exist_ok=True)
    cached = CACHE / f"{h}.md"
    if cached.exists():
        ans = cached.read_text()
    else:
        key = pathlib.Path(os.path.expanduser("~/.config/subq/api_key")).read_text().strip()
        body = json.dumps({"model": "subq-savant-1.4", "max_tokens": a.max_tokens,
                           "messages": [{"role": "user", "content": content}]}).encode()
        req = urllib.request.Request("https://api.subq.ai/v1/chat/completions", data=body,
              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            resp = json.loads(urllib.request.urlopen(req, timeout=1700).read())
        except urllib.error.HTTPError as e:
            print(f"SubQ HTTP {e.code}: {e.read()[:500]!r}", file=sys.stderr); return 1
        msg = resp["choices"][0]["message"]
        ans = msg.get("content") or ""
        if not ans:
            fr = resp["choices"][0].get("finish_reason")
            print(f"SubQ returned no content (finish_reason={fr}, usage={resp.get('usage')})", file=sys.stderr); return 1
        cached.write_text(ans)
        print(f"usage: {resp.get('usage')}", file=sys.stderr)
    if a.out:
        pathlib.Path(a.out).write_text(ans)
        print(f"answer written to {a.out} ({len(ans)} chars)")
    else:
        print(ans)
    return 0

if __name__ == "__main__":
    sys.exit(main())
