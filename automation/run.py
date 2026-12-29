#!/usr/bin/env python3
"""Maia social pipeline.

Reads automation/queue.json, runs every job that is not finished yet, and
writes what happened to automation/results.json (plus a stats file when a
stats job runs). It talks only to official APIs: Pinterest v5, Gumroad v2
and the Search Console API. Secrets come from environment variables that
GitHub Actions fills from the repository's secrets; none are ever printed.

Job types (field "type" in queue.json):
  check_url        url, contains?                    -> ok / failed
  pinterest_pin    title, description, link, image_url, board,
                   requires? [{url, contains?}]      -> posted / waiting / failed
  gumroad_offer    product, code, percent, start, end (YYYY-MM-DD, Madrid)
                                                     -> waiting / active / ended
  gumroad_product  product (permalink), expect?{price_cents, published}
                                                     -> ok / missing
  sc_sitemap       sitemap                           -> submitted
  stats            (none)  -> appends a row to the private stats sheet, every run
Statuses posted / skipped / ended / submitted are final: the job never runs
again. Anything else is retried on the next run.
"""
import base64
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
QUEUE = os.path.join(HERE, "queue.json")
RESULTS = os.path.join(HERE, "results.json")
STATS_DIR = os.path.join(HERE, "stats")
SITE = os.environ.get("SC_SITE", "https://maia-ent.github.io/")
MADRID = ZoneInfo("Europe/Madrid")
FINAL = {"posted", "skipped", "ended", "submitted"}
UA = {"User-Agent": "maia-pipeline/1.0"}
TODAY = dt.datetime.now(MADRID).date()
if os.environ.get("MAIA_TODAY"):  # for tests
    TODAY = dt.date.fromisoformat(os.environ["MAIA_TODAY"])


class Skip(Exception):
    """A job can't run yet; status and note say why."""

    def __init__(self, status, note):
        super().__init__(note)
        self.status, self.note = status, note


def http(method, url, data=None, headers=None, form=False, timeout=60):
    h = dict(UA)
    h.update(headers or {})
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def http_json(method, url, **kw):
    status, raw = http(method, url, **kw)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        payload = {"_raw": raw[:300].decode("utf-8", "replace")}
    return status, payload


def short_error(status, payload):
    msg = payload.get("message") or payload.get("error") or payload.get("_raw") or ""
    if isinstance(msg, dict):
        msg = msg.get("message", str(msg))
    return f"HTTP {status}: {str(msg)[:200]}"


# ---------------------------------------------------------------- check_url

def page_check(url, contains=None):
    status, raw = http("GET", url, timeout=30)
    if status != 200:
        return False, f"{url} returned HTTP {status}"
    if contains and contains not in raw.decode("utf-8", "replace"):
        return False, f"{url} loads but doesn't contain {contains!r} yet"
    return True, f"{url} loads" + (f" and contains {contains!r}" if contains else "")


def job_check_url(job):
    ok, note = page_check(job["url"], job.get("contains"))
    return {"status": "ok" if ok else "failed", "note": note}


# ---------------------------------------------------------------- Pinterest

_pin_token = None
RESULTS_NOW = {}


def pinterest_base():
    return "https://api.pinterest.com/v5"


def pinterest_token():
    global _pin_token
    if _pin_token:
        return _pin_token
    app_id = os.environ.get("PINTEREST_APP_ID")
    secret = os.environ.get("PINTEREST_APP_SECRET")
    refresh = os.environ.get("PINTEREST_REFRESH_TOKEN")
    if not (app_id and secret and refresh):
        raise Skip("waiting", "Pinterest isn't connected yet (setup guide, step 4)")
    basic = base64.b64encode(f"{app_id}:{secret}".encode()).decode()
    status, p = http_json(
        "POST", "https://api.pinterest.com/v5/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh},
        headers={"Authorization": f"Basic {basic}"}, form=True)
    if status != 200 or "access_token" not in p:
        raise Skip("waiting", "Pinterest sign-in expired; run 'Connect Pinterest' again "
                   f"(setup guide, step 4). {short_error(status, p)}")
    new_refresh = p.get("refresh_token")
    if new_refresh and new_refresh != refresh:
        # Handed to the workflow, which stores it as the new secret.
        out = os.environ.get("PINTEREST_NEW_REFRESH_FILE")
        if out:
            with open(out, "w") as f:
                f.write(new_refresh)
    _pin_token = p["access_token"]
    return _pin_token


_boards = None


def pinterest_board_id(name):
    global _boards
    tok = pinterest_token()
    if _boards is None:
        _boards, bookmark = {}, None
        while True:
            q = "?page_size=100" + (f"&bookmark={bookmark}" if bookmark else "")
            status, p = http_json("GET", f"{pinterest_base()}/boards{q}",
                                  headers={"Authorization": f"Bearer {tok}"})
            if status != 200:
                raise Skip("failed", f"couldn't list boards: {short_error(status, p)}")
            for b in p.get("items", []):
                _boards[b["name"].strip().lower()] = b["id"]
            bookmark = p.get("bookmark")
            if not bookmark:
                break
    bid = _boards.get(name.strip().lower())
    if not bid:
        raise Skip("failed", f"board {name!r} not found on the Pinterest account")
    return bid


def job_pinterest_pin(job):
    for dep in job.get("requires_jobs", []):
        if RESULTS_NOW.get(dep, {}).get("status") not in ("ok", "posted", "active"):
            raise Skip("waiting", f"waiting for job {dep} to finish first")
    if os.environ.get("PINTEREST_ACCESS", "").lower() != "standard":
        raise Skip("waiting", "Pinterest app is on Trial access, where pins stay private; "
                   "waiting for Standard access (setup guide, step 5)")
    for req in job.get("requires", []):
        ok, note = page_check(req["url"], req.get("contains"))
        if not ok:
            raise Skip("waiting", f"condition not met: {note}")
    ok, note = page_check(job["link"])
    if not ok:
        raise Skip("waiting", f"destination not live: {note}")
    ok, note = page_check(job["image_url"])
    if not ok:
        raise Skip("waiting", f"image not live: {note}")
    body = {
        "board_id": pinterest_board_id(job.get("board", "Spain freelancer taxes")),
        "title": job["title"][:100],
        "description": job["description"][:500],
        "link": job["link"],
        "alt_text": job.get("alt_text", job["title"])[:500],
        "media_source": {"source_type": "image_url", "url": job["image_url"]},
    }
    status, p = http_json("POST", f"{pinterest_base()}/pins", data=body,
                          headers={"Authorization": f"Bearer {pinterest_token()}"})
    if status not in (200, 201) or "id" not in p:
        return {"status": "failed", "note": short_error(status, p)}
    return {"status": "posted", "url": f"https://www.pinterest.com/pin/{p['id']}/"}


# ---------------------------------------------------------------- Gumroad

GUMROAD = "https://api.gumroad.com/v2"
_products = None


def gumroad_token():
    tok = os.environ.get("GUMROAD_TOKEN")
    if not tok:
        raise Skip("waiting", "Gumroad isn't connected yet (setup guide, step 3)")
    return tok


def gumroad_products():
    global _products
    if _products is None:
        status, p = http_json("GET", f"{GUMROAD}/products",
                              headers={"Authorization": f"Bearer {gumroad_token()}"})
        if status != 200 or not p.get("success"):
            raise Skip("failed", f"Gumroad products: {short_error(status, p)}")
        _products = p.get("products", [])
    return _products


def gumroad_find(permalink):
    for pr in gumroad_products():
        urls = {pr.get("custom_permalink"), (pr.get("short_url") or "").rstrip("/").split("/")[-1],
                pr.get("id")}
        if permalink in urls:
            return pr
    return None


def job_gumroad_product(job):
    pr = gumroad_find(job["product"])
    if not pr:
        return {"status": "missing", "note": f"no Gumroad product with link /l/{job['product']} yet"}
    info = {"name": pr.get("name"), "published": pr.get("published"),
            "price_cents": pr.get("price"), "url": pr.get("short_url")}
    problems = []
    want_text = job.get("description_contains")
    if want_text and want_text not in (pr.get("description") or ""):
        problems.append(f"description doesn't contain {want_text!r} yet")
    for k, want in (job.get("expect") or {}).items():
        if info.get(k) != want:
            problems.append(f"{k} is {info.get(k)!r}, expected {want!r}")
    return {"status": "ok" if not problems else "check", "url": info["url"],
            "note": "; ".join(problems) or f"{info['name']}: published={info['published']}"}


def job_gumroad_offer(job):
    start = dt.date.fromisoformat(job["start"])
    end = dt.date.fromisoformat(job["end"])
    pr = gumroad_find(job["product"])
    if not pr:
        return {"status": "failed", "note": f"product /l/{job['product']} not found"}
    auth = {"Authorization": f"Bearer {gumroad_token()}"}
    base = f"{GUMROAD}/products/{pr['id']}/offer_codes"
    status, p = http_json("GET", base, headers=auth)
    if status != 200:
        return {"status": "failed", "note": short_error(status, p)}
    existing = [c for c in p.get("offer_codes", []) if c.get("name", "").upper() == job["code"].upper()]
    if TODAY > end:
        for c in existing:
            http_json("DELETE", f"{base}/{c['id']}", headers=auth)
        return {"status": "ended", "note": f"{job['code']} removed after {job['end']}"}
    if TODAY < start:
        raise Skip("waiting", f"{job['code']} will be created on the first run from {job['start']} "
                   "(Gumroad's API can't set a start date)")
    if existing:
        return {"status": "active", "note": f"{job['code']} live until {job['end']}, removed on the first run after"}
    status, p = http_json("POST", base, headers=auth, form=True, data={
        "name": job["code"], "offer_type": "percent", "amount_off": job["percent"], "universal": "false"})
    if status != 200 or not p.get("success"):
        return {"status": "failed", "note": short_error(status, p)}
    return {"status": "active", "note": f"{job['code']} created ({job['percent']}% off), removed on the first run after {job['end']}"}


def gumroad_stats(since):
    auth = {"Authorization": f"Bearer {gumroad_token()}"}
    per = {pr["id"]: {"name": pr.get("name"), "sales": 0, "gross_cents": 0} for pr in gumroad_products()}
    page_key = None
    while True:
        q = f"?after={since.isoformat()}" + (f"&page_key={page_key}" if page_key else "")
        status, p = http_json("GET", f"{GUMROAD}/sales{q}", headers=auth)
        if status != 200:
            return {"error": short_error(status, p)}
        for s in p.get("sales", []):
            row = per.setdefault(s.get("product_id"), {"name": s.get("product_name"), "sales": 0, "gross_cents": 0})
            row["sales"] += 1
            row["gross_cents"] += int(s.get("price") or 0)
        page_key = p.get("next_page_key")
        if not page_key:
            break
    return {"since": since.isoformat(), "products": list(per.values()),
            "note": "Gumroad's API has no view counts; views stay in the Gumroad dashboard"}


# ---------------------------------------------------------------- Search Console

_gtokens = {}
SC_SCOPE = ["https://www.googleapis.com/auth/webmasters"]


def google_token(scopes=SC_SCOPE):
    key = tuple(scopes)
    if key in _gtokens:
        return _gtokens[key]
    raw = os.environ.get("GOOGLE_SA_JSON")
    if not raw:
        raise Skip("waiting", "Search Console isn't connected yet (setup guide, step 6)")
    from google.oauth2 import service_account
    import google.auth.transport.requests
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=list(scopes))
    creds.refresh(google.auth.transport.requests.Request())
    _gtokens[key] = creds.token
    return creds.token


def sc_url(path):
    return "https://www.googleapis.com/webmasters/v3/sites/" + urllib.parse.quote(SITE, safe="") + path


def job_sc_sitemap(job):
    tok = google_token()
    feed = urllib.parse.quote(job["sitemap"], safe="")
    status, p = http_json("PUT", sc_url(f"/sitemaps/{feed}"), headers={"Authorization": f"Bearer {tok}"})
    if status not in (200, 204):
        return {"status": "failed", "note": short_error(status, p)}
    return {"status": "submitted", "note": f"{job['sitemap']} submitted"}


def sc_stats():
    tok = google_token()
    # Search Console data lags 2-3 days: take the latest 7 full days with data.
    end = TODAY - dt.timedelta(days=3)
    start = end - dt.timedelta(days=6)
    out = {"from": start.isoformat(), "to": end.isoformat()}
    for key, dims in (("totals", []), ("top_queries", ["query"]), ("top_pages", ["page"])):
        status, p = http_json("POST", sc_url("/searchAnalytics/query"),
                              headers={"Authorization": f"Bearer {tok}"},
                              data={"startDate": out["from"], "endDate": out["to"],
                                    "dimensions": dims, "rowLimit": 5})
        if status != 200:
            return {"error": short_error(status, p)}
        rows = [{"keys": r.get("keys", []), "clicks": r.get("clicks", 0),
                 "impressions": r.get("impressions", 0)} for r in p.get("rows", [])]
        if key == "totals":
            out[key] = rows[0] if rows else {"clicks": 0, "impressions": 0}
        else:
            out[key] = rows[:3]
    return out


def job_stats(job):
    stats = {"date": TODAY.isoformat()}
    for name, fn in (("gumroad", lambda: gumroad_stats(TODAY - dt.timedelta(days=7))),
                     ("search_console", sc_stats)):
        try:
            stats[name] = fn()
        except Skip as s:
            stats[name] = {"error": s.note}
        except Exception as e:  # keep going; report it
            stats[name] = {"error": f"{type(e).__name__}: {e}"[:200]}
    # The repository is public, so stats never go into it: they are appended
    # to a private Google Sheet in the owner's Drive, shared with the same
    # service account that reads Search Console.
    sheet = os.environ.get("STATS_SHEET_ID")
    if not sheet:
        return {"status": "failed", "note": "STATS_SHEET_ID not set"}
    try:
        append_stats_row(sheet, stats)
    except Skip as s:
        return {"status": s.status, "note": f"stats not saved: {s.note}"}
    except Exception as e:
        return {"status": "failed", "note": f"stats not saved: {type(e).__name__}: {e}"[:300]}
    return {"status": "done", "note": "stats row added to the Maia stats sheet"}


HEADER = ["Date", "Gumroad sales (7 days)", "Gumroad gross (cents)", "Gumroad per product",
          "SC clicks", "SC impressions", "SC period", "SC top queries", "SC top pages", "Errors"]


def stats_row(st):
    g, sc = st.get("gumroad", {}), st.get("search_console", {})
    prods = g.get("products", [])
    keys = lambda rows: "; ".join(f"{(r['keys'] or ['?'])[0]} ({r['clicks']}/{r['impressions']})" for r in rows)
    errors = "; ".join(f"{k}: {v['error']}" for k, v in (("Gumroad", g), ("Search Console", sc)) if "error" in v)
    return [st["date"],
            sum(p["sales"] for p in prods) if prods else "",
            sum(p["gross_cents"] for p in prods) if prods else "",
            "; ".join(f"{p['name']}: {p['sales']}" for p in prods),
            sc.get("totals", {}).get("clicks", ""), sc.get("totals", {}).get("impressions", ""),
            f"{sc['from']} to {sc['to']}" if "from" in sc else "",
            keys(sc.get("top_queries", [])), keys(sc.get("top_pages", [])), errors]


def append_stats_row(sheet, st):
    tok = google_token(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet}/values"
    auth = {"Authorization": f"Bearer {tok}"}
    status, p = http_json("GET", f"{base}/A1:A1", headers=auth)
    if status == 403 or status == 404:
        raise Skip("waiting", "the Maia stats sheet isn't shared with the service account yet (setup guide, step 6)")
    if status != 200:
        raise Skip("failed", short_error(status, p))
    rows = [stats_row(st)] if p.get("values") else [HEADER, stats_row(st)]
    status, p = http_json("POST", f"{base}/A1:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS",
                          headers=auth, data={"values": rows})
    if status != 200:
        raise Skip("failed", short_error(status, p))


# ---------------------------------------------------------------- main

JOBS = {"check_url": job_check_url, "pinterest_pin": job_pinterest_pin,
        "gumroad_offer": job_gumroad_offer, "gumroad_product": job_gumroad_product,
        "sc_sitemap": job_sc_sitemap, "stats": job_stats}


def main():
    with open(QUEUE) as f:
        queue = json.load(f)
    results = RESULTS_NOW
    if os.path.exists(RESULTS):
        with open(RESULTS) as f:
            results.update(json.load(f))
    now = dt.datetime.now(MADRID).isoformat(timespec="minutes")
    for job in queue.get("jobs", []):
        jid = job["id"]
        if results.get(jid, {}).get("status") in FINAL:
            continue
        fn = JOBS.get(job.get("type"))
        try:
            res = fn(job) if fn else {"status": "failed", "note": f"unknown job type {job.get('type')!r}"}
        except Skip as s:
            res = {"status": s.status, "note": s.note}
        except Exception as e:
            res = {"status": "failed", "note": f"{type(e).__name__}: {e}"[:300]}
        res["at"] = now
        results[jid] = res
        print(f"{jid}: {res['status']} {res.get('url', '')} {res.get('note', '')}".rstrip())
        with open(RESULTS, "w") as f:  # save after every job
            json.dump(results, f, indent=2, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
