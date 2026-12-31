#!/usr/bin/env python3
"""Check whether LDD versions are fully loaded in node registry -dd indexes (read-only).

Harvest decides "this LDD is already loaded" from a sentinel document (class_name = LDD_Info), then
looks fields up with _mget. This script compares the things that can disagree:

  1. the sentinel for the LDD file (e.g. PDS4_IMG_1G00_1940.JSON)
  2. every field the LDD defines for the namespace, looked up by _mget (what Harvest uses)
  3. the same fields looked up by _search (a different visibility path on AOSS)

Verdicts:
  OK               sentinel present, all fields found
  STALE_SENTINEL   sentinel present but fields are missing everywhere (partial load, bad sentinel).
                   Harvest will never reload. Delete that one sentinel doc and re-run Harvest.
  NOT_LOADED       no sentinel and fields missing. Harvest should (re)load on the next run.
  LAG              fields exist via search but not mget (or the reverse). Index propagation delay.
  UNCHECKED        (--all only) the LDD JSON for a sentinel could not be fetched or parsed. This is most
                   likely a problem, so the script asks yes/no whether it is expected. 'yes' reports it as
                   UNCHECKED_EXPECTED; otherwise (or when not interactive) it stays UNCHECKED and the exit
                   code is non-zero. Unchecked sentinels are never deleted.

Single LDD:
  check_ldd_load.py --index img-registry-dd \
      --ldd https://pds.nasa.gov/pds4/img/v1/PDS4_IMG_1G00_1940.JSON

Sweep every sentinel in every node (LDD JSON is fetched from https://pds.nasa.gov/pds4/<ns>/v1/<file>):
  check_ldd_load.py --all [--index-pattern '*-registry-dd'] [--json-out report.json]

Cleanup (adds an interactive confirmation; deletes only the stale sentinel docs, then re-run Harvest):
  check_ldd_load.py --all --delete

Env vars / .env lookup and pds-registry-client usage are the same as detect_stale_ldd_sentinels.py.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_PDS_CLIENT = str(Path(sys.executable).parent / "pds-registry-client")
_CHUNK = 200
_PAGE = 1000
_LDD_URL_TEMPLATE = "https://pds.nasa.gov/pds4/{ns}/v1/{file}"
_BAD = ("STALE_SENTINEL",)


def load_env_file(env_file: Path) -> None:
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:]
            if "=" in line:
                key, value = line.split("=", 1)
                os.environ[key.strip()] = value.strip().strip('"').strip("'")


def run_query(body: dict[str, Any], endpoint: str) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(body, f)
        tmp = Path(f.name)
    try:
        result = subprocess.run(
            [_PDS_CLIENT, "-d", f"@{tmp}", endpoint], capture_output=True, text=True, check=True
        )
        return json.loads(result.stdout)
    finally:
        tmp.unlink(missing_ok=True)


def read_ldd(source: str) -> dict[str, Any]:
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=60) as resp:  # noqa: S310 - PDS LDD URL
            data = json.load(resp)
    else:
        with open(source) as f:
            data = json.load(f)
    return data[0] if isinstance(data, list) else data


def expected_field_ids(ldd: dict[str, Any], namespace: str) -> list[str]:
    """Return es_field_name ids (classNs:className/attrNs:attrName) for classes in `namespace`."""
    ids: set[str] = set()
    for item in ldd["dataDictionary"]["classDictionary"]:
        cls = item["class"]
        parts = cls["identifier"].split(".")
        class_ns, class_name = parts[-2], parts[-1]
        if class_ns != namespace:
            continue
        for assoc_item in cls.get("associationList", []):
            assoc = assoc_item["association"]
            if str(assoc.get("isAttribute")).lower() != "true":
                continue
            attr_ids = assoc.get("attributeId") or [assoc.get("identifier")]
            for attr_id in attr_ids:
                if not isinstance(attr_id, str):
                    continue
                a = attr_id.split(".")
                ids.add(f"{class_ns}:{class_name}/{a[-2]}:{a[-1]}")
                if a[-2] != class_ns:
                    # registry-common (LddEsJsonWriter.writeRecord) also writes a second doc for attributes
                    # whose namespace differs from the class namespace, re-keyed under the class namespace.
                    ids.add(f"{class_ns}:{class_name}/{class_ns}:{a[-1]}")
    return sorted(ids)


def mget_found(index: str, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(ids), _CHUNK):
        resp = run_query({"ids": ids[i : i + _CHUNK]}, f"/{index}/_mget")
        found.update(d["_id"] for d in resp.get("docs", []) if d.get("found"))
    return found


def search_found(index: str, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(ids), _CHUNK):
        chunk = ids[i : i + _CHUNK]
        resp = run_query(
            {"size": len(chunk), "_source": False, "query": {"ids": {"values": chunk}}},
            f"/{index}/_search",
        )
        found.update(h["_id"] for h in resp.get("hits", {}).get("hits", []))
    return found


def sentinels(index: str, namespace: str) -> list[dict[str, Any]]:
    resp = run_query(
        {
            "size": 100,
            "_source": ["attr_ns", "attr_name", "date", "ldd_version", "im_version"],
            "query": {
                "bool": {
                    "must": [
                        {"term": {"class_name": "LDD_Info"}},
                        {"term": {"attr_ns": namespace}},
                    ]
                }
            },
        },
        f"/{index}/_search",
    )
    return resp.get("hits", {}).get("hits", [])


def all_sentinels(index_pattern: str) -> list[dict[str, Any]]:
    """Every LDD_Info sentinel across matching -dd indexes (search_after pagination)."""
    base: dict[str, Any] = {
        "size": _PAGE,
        "_source": ["attr_ns", "attr_name", "date", "ldd_version"],
        "query": {"term": {"class_name": "LDD_Info"}},
        "sort": [{"_id": "asc"}],
    }
    hits: list[dict[str, Any]] = []
    query = base
    while True:
        page = run_query(query, f"/{index_pattern}/_search").get("hits", {}).get("hits", [])
        hits.extend(page)
        if len(page) < _PAGE or not page[-1].get("sort"):
            return hits
        query = {**base, "search_after": page[-1]["sort"]}


def evaluate(index: str, ids: list[str], has_sentinel: bool) -> dict[str, Any]:
    """Look up `ids` in `index` and classify. Falls back to _search only when mget misses something."""
    via_mget = mget_found(index, ids)
    missing_mget = [i for i in ids if i not in via_mget]
    via_search = search_found(index, missing_mget) if missing_mget else set()
    missing_both = [i for i in missing_mget if i not in via_search]
    lag = [i for i in missing_mget if i in via_search]

    if missing_both and has_sentinel:
        verdict = "STALE_SENTINEL"
    elif missing_both:
        verdict = "NOT_LOADED"
    elif lag:
        verdict = "LAG"
    elif not has_sentinel:
        verdict = "FIELDS_OK_NO_SENTINEL"
    else:
        verdict = "OK"
    return {
        "verdict": verdict,
        "expected": len(ids),
        "found_mget": len(via_mget),
        "missing_both": missing_both,
        "mget_only_missing": lag,
    }


def delete_hint(index: str, sentinel_id: str) -> str:
    body = json.dumps({"query": {"ids": {"values": [sentinel_id]}}})
    return f"POST /{index}/_delete_by_query\n  {body}"


def cleanup_stale(stale: list[dict[str, Any]], ldd_by_row: dict[str, list[str]]) -> int:
    """Delete ONLY the sentinel doc of each confirmed-stale LDD, after an interactive 'yes'.

    Field docs are never touched. Each sentinel is re-verified immediately before deletion, so a
    sentinel whose fields have since appeared (e.g. a Harvest run completed) is left alone.
    Returns the number of failures.
    """
    print("\n=== Cleanup ===")
    print("About to delete these sentinel documents (field docs are NOT deleted):")
    for r in stale:
        print(f"  [{r['index']}]  {r['sentinel_id']}  (missing {r['missing_count']}/{r['expected']})")
    if input("\nType 'yes' to delete these sentinels (anything else cancels): ").strip() != "yes":
        print("Cancelled; nothing deleted.")
        return 0

    failures = 0
    for r in stale:
        key = r["sentinel_id"] + "|" + r["index"]
        recheck = evaluate(r["index"], ldd_by_row[key], True)
        if recheck["verdict"] != "STALE_SENTINEL":
            print(f"  SKIP {r['index']} {r['sentinel_id']}: now {recheck['verdict']}, not deleting")
            continue
        try:
            resp = run_query(
                {"query": {"ids": {"values": [r["sentinel_id"]]}}},
                f"/{r['index']}/_delete_by_query",
            )
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            print(f"  FAIL {r['index']} {r['sentinel_id']}: {getattr(e, 'stderr', e)}")
            failures += 1
            continue
        if resp.get("failures") or resp.get("deleted", 0) != 1:
            print(f"  FAIL {r['index']} {r['sentinel_id']}: unexpected response {resp}")
            failures += 1
        else:
            print(f"  DELETED {r['index']} {r['sentinel_id']}")
    if failures:
        print(f"{failures} deletion(s) failed.")
    else:
        print("Done. Re-run Harvest for the affected nodes to reload these LDDs, then re-run this script.")
    return failures


def run_single(args: argparse.Namespace) -> int:
    ldd_file = args.ldd.rstrip("/").split("/")[-1]
    ldd = read_ldd(args.ldd)
    namespace = args.namespace or ldd_file.split("_")[1].lower()
    ids = expected_field_ids(ldd, namespace)
    print(f"LDD file:   {ldd_file}  (namespace '{namespace}', LDD version {ldd['dataDictionary'].get('LDD Version')})")
    print(f"Index:      {args.index}")
    print(f"Fields defined by this LDD for '{namespace}': {len(ids)}\n")

    hits = sentinels(args.index, namespace)
    print(f"Sentinels for '{namespace}' in index ({len(hits)}):")
    target = None
    for h in hits:
        s = h.get("_source", {})
        mark = ""
        if s.get("attr_name") == ldd_file:
            target = h
            mark = "   <-- this LDD"
        print(f"  _id={h['_id']}  file={s.get('attr_name')}  ldd_version={s.get('ldd_version')}  date={s.get('date')}{mark}")
    print()

    r = evaluate(args.index, ids, target is not None)
    print(f"Found via _mget: {r['found_mget']}/{r['expected']}")
    for label, lst in (("MISSING in both", r["missing_both"]), ("Missing via mget only (lag)", r["mget_only_missing"])):
        if lst:
            print(f"\n{label} ({len(lst)}):")
            for i in lst:
                print(f"  {i}")
    print(f"\nVERDICT: {r['verdict']}")

    if r["verdict"] == "STALE_SENTINEL":
        print("\nSentinel claims this LDD is loaded but fields are missing. Harvest will not reload it.")
        print("Delete only this sentinel doc, then re-run Harvest (OpenSearch Dev Tools; the _id contains '/'):")
        print("  " + delete_hint(args.index, target["_id"]))
        if args.delete:
            row = {"index": args.index, "sentinel_id": target["_id"],
                   "missing_count": len(r["missing_both"]), "expected": r["expected"]}
            if cleanup_stale([row], {target["_id"] + "|" + args.index: ids}):
                return 1
    elif r["verdict"] == "NOT_LOADED":
        print("\nNo sentinel. Harvest should load this LDD on its next run.")
    elif r["verdict"] == "LAG":
        print("\nDocuments exist but are not visible on every path yet. Wait, re-run this script, then Harvest.")
    return 0 if r["verdict"] in ("OK", "FIELDS_OK_NO_SENTINEL") else 2


def run_all(args: argparse.Namespace) -> int:
    print(f"Fetching all LDD_Info sentinels from /{args.index_pattern} ...")
    hits = all_sentinels(args.index_pattern)
    print(f"Found {len(hits)} sentinel(s).\n")

    ldd_cache: dict[str, dict[str, Any] | None] = {}
    results: list[dict[str, Any]] = []
    for n, h in enumerate(hits, 1):
        s = h.get("_source", {})
        index, ns, ldd_file = h["_index"], s.get("attr_ns"), s.get("attr_name")
        row: dict[str, Any] = {
            "index": index, "namespace": ns, "file": ldd_file, "date": s.get("date"), "sentinel_id": h["_id"],
        }
        if not ns or not ldd_file:
            row.update(verdict="UNCHECKED", reason="sentinel missing attr_ns/attr_name")
        else:
            url = _LDD_URL_TEMPLATE.format(ns=ns, file=ldd_file)
            if url not in ldd_cache:
                try:
                    ldd_cache[url] = read_ldd(url)
                except (urllib.error.URLError, ValueError, OSError) as e:
                    print(f"  WARN cannot fetch {url}: {e}")
                    ldd_cache[url] = None
            ldd = ldd_cache[url]
            if ldd is None:
                row.update(verdict="UNCHECKED", reason=f"could not fetch {url}")
            else:
                try:
                    ids = expected_field_ids(ldd, ns)
                except (KeyError, IndexError, TypeError) as e:
                    row.update(verdict="UNCHECKED", reason=f"could not parse {url}: {e!r}")
                else:
                    if not ids:
                        row.update(verdict="UNCHECKED", reason=f"no fields for ns '{ns}' in {url}")
                    else:
                        r = evaluate(index, ids, True)
                        row.update(r)
                        row["missing_count"] = len(r["missing_both"])
        results.append(row)
        flag = " <--" if row["verdict"] in _BAD else ""
        extra = ""
        if "expected" in row:
            extra = f"  {row['found_mget']}/{row['expected']} fields"
        print(f"[{n}/{len(hits)}] {row['verdict']:<16} {index}  {ns}  {ldd_file}  ({row.get('date')}){extra}{flag}")

    confirm_unchecked(results)

    stale = [r for r in results if r["verdict"] in _BAD]
    other = [r for r in results if r["verdict"] not in _BAD and r["verdict"] not in ("OK", "UNCHECKED_EXPECTED")]
    print(f"\n=== Summary: {len(results)} sentinels, {len(stale)} STALE_SENTINEL, "
          f"{len(other)} other non-OK, {len(results) - len(stale) - len(other)} OK ===")
    if stale:
        print("\nStale sentinels (delete each, then re-run Harvest for that node):")
        for r in stale:
            print(f"\n  {r['index']}  ns={r['namespace']}  file={r['file']}  date={r['date']}  "
                  f"missing {r['missing_count']}/{r['expected']}")
            print("  " + delete_hint(r["index"], r["sentinel_id"]))
    if other:
        print("\nNeeds a look (not stale):")
        for r in other:
            print(f"  {r['verdict']}  {r['index']}  {r['namespace']}  {r['file']}  {r.get('reason', '')}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2))
        print(f"\nFull report written to {args.json_out}")
    if stale and args.delete:
        ldd_by_row = {
            r["sentinel_id"] + "|" + r["index"]: expected_field_ids(
                ldd_cache[_LDD_URL_TEMPLATE.format(ns=r["namespace"], file=r["file"])], r["namespace"]
            )
            for r in stale
        }
        if cleanup_stale(stale, ldd_by_row):
            return 1
    return 2 if stale or other else 0


def confirm_unchecked(results: list[dict[str, Any]]) -> None:
    """Ask yes/no for each UNCHECKED sentinel group. An unchecked LDD is most likely a problem.

    Answering 'yes' (expected) marks the rows UNCHECKED_EXPECTED. Anything else, or a non-interactive
    run, leaves them UNCHECKED so the summary lists them and the exit code is non-zero.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        if r["verdict"] == "UNCHECKED":
            groups.setdefault(r.get("reason", "unknown"), []).append(r)
    if not groups:
        return
    print("\n=== Unchecked sentinels ===")
    print("These LDDs could not be compared against the index. This is most likely a problem.")
    interactive = sys.stdin.isatty()
    for reason, rows in groups.items():
        print(f"\n  {reason}")
        for r in rows:
            print(f"    [{r['index']}]  ns={r['namespace']}  file={r['file']}  date={r['date']}")
        if not interactive:
            print("  (non-interactive: left as UNCHECKED)")
            continue
        answer = input("  Is it expected that this cannot be checked? [yes/no]: ").strip().lower()
        if answer in ("y", "yes"):
            for r in rows:
                r["verdict"] = "UNCHECKED_EXPECTED"
        else:
            print("  Left as UNCHECKED; it will be listed in the summary and the exit code will be non-zero.")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--all", action="store_true", help="sweep every sentinel in every matching -dd index")
    p.add_argument("--index-pattern", default="*-registry-dd", help="index pattern for --all (default: %(default)s)")
    p.add_argument("--json-out", help="with --all, write the full per-sentinel report to this file")
    p.add_argument("--delete", action="store_true",
                   help="after reporting, delete the sentinel doc of each STALE_SENTINEL (only the sentinel, "
                        "never field docs). Re-verifies each one and requires typing 'yes'. Without this flag "
                        "the script is read-only.")
    p.add_argument("--index", help="single mode: -dd index, e.g. img-registry-dd")
    p.add_argument("--ldd", help="single mode: LDD JSON URL or local path")
    p.add_argument("--namespace", help="single mode: LDD namespace (default: derived from the LDD file name)")
    args = p.parse_args()

    if not args.all and not (args.index and args.ldd):
        p.error("give --all, or both --index and --ldd")

    for env_file in (Path.home() / ".pds" / ".registry-client", Path(__file__).resolve().parent.parent / ".env"):
        if env_file.exists():
            load_env_file(env_file)
            break

    return run_all(args) if args.all else run_single(args)


if __name__ == "__main__":
    sys.exit(main())
