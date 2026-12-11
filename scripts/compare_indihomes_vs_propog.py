"""Compare IndiHomes' live API with propOG's copy of it, before cutover.

  python scripts/compare_indihomes_vs_propog.py \
      --old https://api.indihomes.co.in/api/v1 \
      --new http://172.16.0.4:3001/compat/indihomes/api/v1 \
      --token "$INDIHOMES_API_KEY"

Run it while IndiHomes still answers. It reads only; nothing is written.

Projects must be identical: 10 codes (fetchProjectByName), 10 ids
(fetchProject), and a set of list queries. The list queries cover the
filters and sorts the export's fixtures could not prove: budget in rupees,
flatType "2BHK", area, possession, searchText, price/possession sort and
the default page size. `fromCache` is ignored (IndiHomes' own cache flag).
Any project difference -> exit 1.

get-new-leads is compared by SHAPE only: propOG answers from its own Lead
Capture, so the leads themselves differ by design. It fails only if
propOG's response would not parse the way Phase 2 reads it.

Prints check names, JSON paths and counts, never a value: the raw project
documents carry staff phone numbers, the leads customer ones. Standard
library only. The same file is in Indihomes-chatbot-V1 and
Indiihomes-chatbot-phase2.
"""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

IGNORED_KEYS = {"fromCache"}
LEAD_KEYS = ("name", "phone", "leadSource", "projectCode", "projectName", "leadDate")


def get(base, path, params=None, token=None, timeout=30):
    url = base.rstrip("/") + path + ("?" + urllib.parse.urlencode(params) if params else "")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "null")
        except Exception:
            return e.code, None


def rewrite(v, frm, to):
    if not frm:
        return v
    if isinstance(v, str):
        return v.replace(frm, to)
    if isinstance(v, list):
        return [rewrite(x, frm, to) for x in v]
    if isinstance(v, dict):
        return {k: rewrite(x, frm, to) for k, x in v.items()}
    return v


def diff(a, b, path="$"):
    """JSON paths where a and b differ (top-level IGNORED_KEYS skipped). No values."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if path == "$" and k in IGNORED_KEYS:
                continue
            if k not in a:
                out.append(f"{path}.{k} (only in new)")
            elif k not in b:
                out.append(f"{path}.{k} (only in old)")
            else:
                out += diff(a[k], b[k], f"{path}.{k}")
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{path} (length {len(a)} vs {len(b)})"]
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [f"{path} ({type(a).__name__} vs {type(b).__name__})" if type(a) is not type(b) else path]


def spread(items, n):
    if len(items) <= n:
        return list(items)
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def check_lead_shape(body):
    """Problems with a get-new-leads body, as Phase 2 reads it (models.Lead:
    `_id` or `id`, the fields below, optional `status`)."""
    if not isinstance(body, dict):
        return ["body is not an object"]
    problems = [f"missing top-level '{k}'" for k in ("success", "data", "count") if k not in body]
    data = body.get("data")
    if not isinstance(data, list):
        return problems + ["data is not a list"]
    if body.get("count") != len(data):
        problems.append("count != len(data)")
    for i, lead in enumerate(data):
        if not isinstance(lead, dict):
            problems.append(f"data[{i}] is not an object")
            continue
        if "_id" not in lead and "id" not in lead:
            problems.append(f"data[{i}] has neither _id nor id")
        problems += [f"data[{i}].{k} missing" for k in LEAD_KEYS if k not in lead]
        if "status" in lead and not isinstance(lead["status"], str):
            problems.append(f"data[{i}].status is not a string")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", required=True, help="IndiHomes API base, e.g. https://api.indihomes.co.in/api/v1")
    ap.add_argument("--new", required=True, help="propOG compat base, e.g. http://172.16.0.4:3001/compat/indihomes/api/v1")
    ap.add_argument("--token", required=True, help="propOG INDIHOMES_COMPAT_TOKEN (sent to --new only)")
    ap.add_argument("--media-from", default="", help="if propOG rewrites media URLs: the prefix to replace in OLD responses")
    ap.add_argument("--media-to", default="")
    args = ap.parse_args(argv)

    failures = 0

    def report(name, problems, fatal=True):
        nonlocal failures
        if problems:
            failures += 1 if fatal else 0
            print(f"{'DIFF' if fatal else 'NOTE'} {name}: {len(problems)}")
            for p in problems[:15]:
                print(f"     {p}")
            if len(problems) > 15:
                print(f"     ... {len(problems) - 15} more")
        else:
            print(f"OK   {name}")

    def both(path, params):
        so, old = get(args.old, path, params)
        sn, new = get(args.new, path, params, token=args.token)
        return so, rewrite(old, args.media_from, args.media_to), sn, new

    # Auth: propOG must refuse a request without the token.
    status, _ = get(args.new, "/fetchPaginatedFilteredProjectList", {"limit": 1})
    report("propOG refuses a request with no token", [] if status in (401, 503) else [f"HTTP {status}"])

    # The whole catalog from IndiHomes, to pick codes and ids from.
    projects, page = [], 1
    while True:
        status, body = get(args.old, "/fetchPaginatedFilteredProjectList", {"limit": 100, "page": page, "sortBy": "date"})
        if status != 200 or not isinstance(body, dict):
            print(f"FAIL could not list IndiHomes projects (HTTP {status})")
            return 2
        projects += body.get("projects") or []
        if page >= (body.get("totalPages") or 1):
            break
        page += 1
    print(f"IndiHomes lists {len(projects)} projects")
    sample = spread(projects, 10)
    codes = [p.get("projectName") for p in sample if p.get("projectName")]
    ids = [p.get("id") for p in spread(list(reversed(projects)), 10) if p.get("id")]

    for code in codes:
        so, old, sn, new = both("/fetchProjectByName", {"projectName": code})
        report(f"fetchProjectByName {code}", [f"HTTP {so} vs {sn}"] if so != sn else diff(old, new))
    for pid in ids:
        so, old, sn, new = both("/fetchProject", {"id": pid})
        report(f"fetchProject id #{ids.index(pid) + 1}", [f"HTTP {so} vs {sn}"] if so != sn else diff(old, new))
    for code in ("INV_DOES_NOT_EXIST_0",):
        so, _, sn, _ = both("/fetchProjectByName", {"projectName": code})
        report("unknown code answers the same status", [f"HTTP {so} vs {sn}"] if so != sn else [])

    area = next((p.get("location", {}).get("value") for p in projects if isinstance(p.get("location"), dict) and p["location"].get("value")), "")
    word = next((str(p.get("displayName", "")).split()[0] for p in projects if p.get("displayName")), "")
    lists = {
        "list: 2BHK, budget 50 L-2 Cr in rupees": {"flatType": "2BHK", "budgetMin": 5000000, "budgetMax": 20000000, "limit": 100, "page": 1, "sortBy": "date"},
        "list: default page size (no limit/page)": {},
        "list: sortBy=price": {"sortBy": "price", "limit": 100, "page": 1},
        "list: sortBy=possession": {"sortBy": "possession", "limit": 100, "page": 1},
        "list: area (first project's)": {"area": area, "limit": 100, "page": 1, "sortBy": "date"},
        "list: possessionDate=2027-12": {"possessionDate": "2027-12", "limit": 100, "page": 1, "sortBy": "date"},
        "list: searchText (a display-name word)": {"searchText": word, "limit": 300, "page": 1},
        "list: flatType '3 bhk' (spaced, lower case)": {"flatType": "3 bhk", "limit": 100, "page": 1, "sortBy": "date"},
    }
    for name, params in lists.items():
        so, old, sn, new = both("/fetchPaginatedFilteredProjectList", params)
        report(name, [f"HTTP {so} vs {sn}"] if so != sn else diff(old, new))

    # Leads: shape only.
    after = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    so, old, sn, new = both("/get-new-leads", {"afterDate": after})
    report("get-new-leads: propOG shape as Phase 2 reads it", [f"HTTP {sn}"] if sn != 200 else check_lead_shape(new))
    if so == 200 and sn == 200 and isinstance(old, dict) and isinstance(new, dict):
        o_keys = sorted({k for x in old.get("data") or [] if isinstance(x, dict) for k in x})
        n_keys = sorted({k for x in new.get("data") or [] if isinstance(x, dict) for k in x})
        print(f"     last 7 days: IndiHomes {len(old.get('data') or [])} leads, propOG {len(new.get('data') or [])} (differ by design)")
        print(f"     IndiHomes lead keys: {', '.join(o_keys) or '-'}")
        print(f"     propOG lead keys:    {', '.join(n_keys) or '-'}")

    print(f"\n{'FAILED: ' + str(failures) + ' check(s) differ' if failures else 'All project checks identical.'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
