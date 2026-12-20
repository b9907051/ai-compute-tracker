#!/usr/bin/env python3
"""Collect third-party GPU rental price *indices* into data/indices.json.

Sources are configured in data/index_sources.json (endpoints editable without code changes):
  cgi   Computable GPU Index      – open REST API (day files as fallback), no key
  ocpi  Ornn Compute Price Index  – free tier (latest + 3 months, 5 GPUs), no key
  sdh   Silicon Data indices      – paid API; needs SILICONDATA_USERNAME / SILICONDATA_PASSWORD
  gci   AxonIndex                 – no public API; values come from data/index_manual.json
Manual entries in data/index_manual.json are always merged in.

Run:  python3 scripts/collect_indices.py [--only cgi,ocpi] [--days 90] [--dry-run]
Rows: [date, index_id, gpu_id, value_usd_per_gpu_hour, source]
"""
from __future__ import annotations
import argparse, datetime as dt, json, os, pathlib, re, sys, urllib.error, urllib.parse, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CFG = json.loads((DATA / "index_sources.json").read_text())
SOURCES = {s["id"]: s for s in CFG["indices"]}
GPUS = {g["id"] for g in json.loads((DATA / "catalog.json").read_text())["gpus"]}
UA = "ai-compute-price-tracker/1.0 (+https://github.com)"
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def http_json(url, *, method="GET", body=None, headers=None, form=None, timeout=30):
    data = None
    hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if form is not None:
        data = urllib.parse.urlencode(form).encode(); hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode(); hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ----------------------------------------------------------------- tolerant record extraction
NUM_KEYS = ("value", "index_value", "indexPerGpuHour", "indexPerHour", "index_per_gpu_hour", "price", "settlement", "settle", "close", "usd_per_gpu_hour", "index")
TS_KEYS = ("date", "day", "ts", "timestamp", "time", "observed_at", "as_of", "settled_at", "fixing_date")


def walk(obj):
    """yield every dict anywhere inside a JSON document"""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values(): yield from walk(v)
    elif isinstance(obj, list):
        for v in obj: yield from walk(v)


def extract_points(doc, default_date=None):
    """Return {date: value} from any JSON shape that has (numeric value, date-like) pairs.
    Later points on the same day overwrite earlier ones (= closing value)."""
    pts = {}
    for d in walk(doc):
        val = next((d[k] for k in NUM_KEYS if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool)), None)
        if val is None or val <= 0:
            continue
        ts = next((d[k] for k in TS_KEYS if isinstance(d.get(k), (str, int, float))), None)
        date = None
        if isinstance(ts, str):
            m = DATE_RE.match(ts); date = m.group(1) if m else None
        elif isinstance(ts, (int, float)):
            date = dt.datetime.fromtimestamp(ts / (1000 if ts > 1e11 else 1), dt.timezone.utc).date().isoformat()
        date = date or default_date
        if date:
            pts[date] = round(float(val), 4)
    return pts


# ----------------------------------------------------------------- adapters
def collect_cgi(days):
    """Computable GPU Index (CGI). Anonymous REST API: GET {api_base}/{SKU}/history?limit=2976[&cursor=...]
    -> {"data": {"values": [{"observed_at", "value_usd_gpu_hr", "status", "unit", ...}, ... newest first], "next_cursor"}}
    One value per 15 minutes as published, last 90 days. We keep the last value of each UTC day.

    `value_usd_gpu_hr` is the index and the only field read here. A full record also lists the panel's receipts, i.e. every
    provider's own list price; until 2026-12-20 the generic extract_points() took the last receipt (Verda for B300, B200
    and H200, Voltage Park for H100), so what we stored as "CGI" was one provider's price. Do not use it for this source."""
    src = SOURCES["cgi"]; ep = src["endpoint"]
    api = ep.get("api_base", "https://api.getcomputable.com/v1/index").rstrip("/"); flat = ep["flat_base"].rstrip("/")
    today = dt.datetime.now(dt.timezone.utc).date(); since = (today - dt.timedelta(days=days)).isoformat()

    def keep(day, rows):
        for r in rows:
            t, v = str(r.get("observed_at") or ""), r.get("value_usd_gpu_hr")
            if r.get("status") != "ok" or r.get("unit") != "USD/GPU/hour" or isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                continue
            if DATE_RE.match(t) and t[:10] >= since and t > day.get(t[:10], ("", 0))[0]:
                day[t[:10]] = (t, round(float(v), 4))

    out = []
    for gpu_id, sku in src["gpus"].items():
        sku = sku.upper(); day, cursor, via = {}, None, "history API"
        try:
            for _ in range(8):                         # 2976 rows = 31 days per page
                q = {"limit": 2976, **({"cursor": cursor} if cursor else {})}
                data = http_json(f"{api}/{sku}/history?" + urllib.parse.urlencode(q)).get("data") or {}
                rows = data.get("values") or []
                keep(day, rows); cursor = data.get("next_cursor")
                if not rows or not cursor or str(rows[-1].get("observed_at"))[:10] < since: break
        except Exception as e:  # noqa: BLE001
            print(f"  [cgi] {sku}: history API failed: {e}", file=sys.stderr)
        if not day:                                    # same values, one file per day (large): only the last two weeks
            via = "day files"
            for i in range(min(days, 14)):
                d = today - dt.timedelta(days=i)
                try: doc = http_json(f"{flat}/{sku}/published/observations/{d:%Y}/{d:%m}/{d:%d}.json")
                except Exception as e:  # noqa: BLE001
                    print(f"  [cgi] {sku} {d}: {e}", file=sys.stderr); continue
                keep(day, (doc.get("data") or {}).get("observations") or [])
        if not day:
            print(f"  [cgi] {sku}: no index values", file=sys.stderr); continue
        last = max(day); print(f"  [cgi] {sku}: {len(day)} days via {via}; {last} = {day[last][1]}")
        out += [(d, "cgi", gpu_id, v) for d, (_, v) in sorted(day.items())]
    return out


def collect_ocpi(days):
    src = SOURCES["ocpi"]; ep = src["endpoint"]; base = ep["api_base"].rstrip("/")
    key = os.environ.get("ORNN_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        types = http_json(base + ep["types_path"], headers=headers)
        items = types if isinstance(types, list) else types.get("data", types.get("gpuTypes", types.get("gpu_types", [])))
        names = {str((x.get("gpu_name") or x.get("gpuName") or x.get("name") or x.get("id")) if isinstance(x, dict) else x) for x in items}
        print(f"  [ocpi] free-tier GPUs: {sorted(names)}")
    except Exception as e:  # noqa: BLE001
        names = set(); print(f"  [ocpi] gpu-types-free failed: {e}", file=sys.stderr)
    end = dt.date.today(); start = end - dt.timedelta(days=days)
    out = []
    for gpu_id, gpu_name in src["gpus"].items():
        if names and gpu_name not in names and not key:
            continue
        pts = None; tried = []
        for param in dict.fromkeys([ep.get("gpu_param", "gpu_name"), "gpu_name", "gpuName"]):
            for path in ep["price_paths"]:
                doc = None
                # free tier caps the range; a range the tier does not allow can come back as 401/403 -> retry without dates
                for qs in ({param: gpu_name, "startDate": start.isoformat(), "endDate": end.isoformat()}, {param: gpu_name}):
                    url = f"{base}{path}?" + urllib.parse.urlencode(qs); tried.append(url)
                    try:
                        doc = http_json(url, headers=headers); break
                    except urllib.error.HTTPError as e:
                        try: body = e.read().decode()[:160]
                        except Exception: body = ""
                        if e.code != 404:   # 404 = route does not exist (HTML page); only routes that exist are worth logging
                            print(f"  [ocpi] {path}?{param}=... -> {e.code} {body.strip()[:120]}", file=sys.stderr)
                        if e.code in (400, 401, 403, 404, 405, 422): continue
                        raise
                if doc is None: continue
                pts = extract_points(doc)
                if pts:
                    print(f"  [ocpi] {gpu_name}: {len(pts)} days via {path}?{param}="); break
                print(f"  [ocpi] {gpu_name}: {path} answered but no (date,value) pairs found; head={json.dumps(doc)[:300]}", file=sys.stderr)
            if pts: break
        if not pts:
            print(f"  [ocpi] {gpu_name}: no data. tried: {tried[:3]} ... – check data.ornn.com/docs and update price_paths", file=sys.stderr); continue
        out += [(d, "ocpi", gpu_id, v) for d, v in pts.items()]
    return out


def collect_sdh(days):
    user, pw = os.environ.get("SILICONDATA_USERNAME"), os.environ.get("SILICONDATA_PASSWORD")
    if not (user and pw):
        raise RuntimeError("SILICONDATA_USERNAME / SILICONDATA_PASSWORD not set (Plus/Professional plan required)")
    src = SOURCES["sdh"]; ep = src["endpoint"]
    tok = http_json(ep["token_url"], method="POST", form={"username": user, "password": pw, "grant_type": "password"})
    headers = {"Authorization": f"Bearer {tok.get('access_token') or tok.get('token')}"}
    end = dt.date.today(); out = []
    for gpu_id, gpu in src["gpus"].items():
        cursor = end - dt.timedelta(days=days)
        while cursor <= end:  # API caps each request at 7 days
            chunk_end = min(cursor + dt.timedelta(days=6), end)
            doc = http_json(ep["index_url"], method="POST", headers=headers,
                            body={"gpu": gpu, "starting_date": cursor.isoformat(), "ending_date": chunk_end.isoformat()})
            out += [(d, "sdh", gpu_id, v) for d, v in extract_points(doc).items() if v > 0]  # negative = not generated yet
            cursor = chunk_end + dt.timedelta(days=1)
    return out


def collect_manual(days):
    doc = json.loads((DATA / "index_manual.json").read_text())
    return [(e["date"], e["index"], e["gpu"], float(e["value"]), "manual") for e in doc.get("entries", []) if e.get("value")]


ADAPTERS = {"cgi": collect_cgi, "ocpi": collect_ocpi, "sdh": collect_sdh}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=",".join(ADAPTERS))
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    path = DATA / "indices.json"
    doc = json.loads(path.read_text()) if path.exists() else {"meta": {}, "rows": []}
    rows = doc.get("rows", [])
    new = []
    for name in [n.strip() for n in a.only.split(",") if n.strip()]:
        try:
            got = ADAPTERS[name](a.days)
            print(f"[{name}] {len(got)} points")
            new += [[d, idx, g, v, name] for d, idx, g, v in got if g in GPUS]
        except Exception as e:  # noqa: BLE001
            print(f"[{name}] FAILED: {e}", file=sys.stderr)
    manual = [[d, idx, g, v, s] for d, idx, g, v, s in collect_manual(a.days) if g in GPUS and idx in SOURCES]
    print(f"[manual] {len(manual)} points")
    new += manual

    live = [r for r in new]
    if doc.get("meta", {}).get("demo") and any(r[4] != "manual" for r in live):
        print("indices.json holds DEMO data; dropping synthetic rows now that live data arrived.")
        rows = [r for r in rows if r[4] != "demo"]
    keyed = {tuple(r[:3]): r for r in rows}
    for r in new: keyed[tuple(r[:3])] = r
    rows = sorted(keyed.values())
    doc["rows"] = rows
    doc["meta"] = {**doc.get("meta", {}), "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "demo": bool(rows) and all(r[4] == "demo" for r in rows), "unit": "USD per GPU-hour",
                   "columns": ["date", "index", "gpu", "value", "source"]}
    doc["meta"].pop("note", None)
    if a.dry_run:
        print(json.dumps(new[:20], indent=1)); return
    path.write_text(json.dumps(doc, separators=(",", ":")))
    print(f"wrote {len(rows)} rows ({len(new)} new/updated) -> {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
