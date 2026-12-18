#!/usr/bin/env python3
"""Audit local AFU gateway and host evidence. No network or state writes."""
import sys
sys.dont_write_bytecode = True

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from afu_context.observability import calibrate_savings
from verification_history import breakdown, compactions, stamp, transcript_index


def finding(code, row, detail, **values):
    return dict(code=code, time=row["time"], evidence=row.get("evidence"), detail=detail, **values)


def segment(rows, path=None, index=None):
    issues = []
    ready, started, unused = {}, {}, {}
    failed, overdue = [], []
    ongoing, used, over = set(), set(), []
    savings = calibrate_savings(rows)
    thresholds, observed = {}, {}
    threshold = raw = last_request = None
    reported_overdue = False
    for r in rows:
        event, aid, rid = r["event"], r.get("artifact_id"), r.get("request_id")
        if event == "request_observed":
            threshold = r.get("threshold", threshold)
            thresholds[rid] = threshold
            observed[rid] = stamp(r["time"])
        elif event == "summary_started":
            started[aid] = last_request if last_request is not None else stamp(r["time"])
            ongoing.add(aid)
            overdue.clear()
        elif event == "summary_ready":
            legacy = r.get("version") == "0.1.28" and not r.get("phase")
            total = r.get("input_tokens")
            if ready and (r.get("phase") == "full" or legacy) and raw and total and (legacy or total >= raw * .75):
                issues.append(finding("C7", r, "重复全量摘要", input_tokens=total, recent_input=raw,
                                      method="full (0.1.28 implementation)" if legacy else "full"))
            ready[aid] = r
            unused[aid] = 0
            ongoing.discard(aid)
            failed.clear()
            overdue.clear()
        elif event == "summary_discarded":
            unused.pop(aid, None)
        elif event == "summary_failed":
            ongoing.discard(aid)
            failed.append([r.get("reason"), r.get("http_status")])
            if len(failed) == 2:
                issues.append(finding("C6", r, "连续两次摘要失败", failures=failed.copy()))
        elif event == "summary_skipped":
            ongoing.discard(aid)
            overdue.clear()
        elif event == "host_compacted":
            if over:
                issues.append(finding("C8", r, "宿主自行压缩，之前的成功回执已越线", prior=over[-1]))
            over.clear()
        elif event == "request_receipt" and r.get("upstream_success"):
            last_request = observed.get(rid)
            actual = r.get("input_tokens")
            limit = thresholds.get(rid, threshold)
            applied = r.get("applied")
            if applied:
                unused.pop(aid, None)
            else:
                for key in unused:
                    if last_request is None or last_request >= stamp(ready[key]["time"]):
                        unused[key] += 1
            if actual is None:
                continue
            saved = savings.get(rid)
            raw = actual + (saved or 0)
            if applied and aid not in used:
                used.add(aid)
                if (limit and actual >= limit) or (saved is not None and raw and saved < .20 * raw):
                    parts = {"unavailable": "missing transcript or summary trigger"}
                    if path and aid in started and rid in observed:
                        try:
                            parts = breakdown(path, index, started[aid], observed[rid], ready.get(aid, {}).get("output_tokens"),
                                              "messages" if r.get("host") == "claude" else "responses")
                        except (OSError, ValueError, KeyError) as exc:
                            parts = {"unavailable": type(exc).__name__}
                    issues.append(finding("C4", r, "首次应用后仍越线或估算节省不足 20%", input_tokens=actual,
                                          threshold=limit, saved_estimate=saved, components=parts))
            if limit and actual >= limit:
                over[:] = [r.get("evidence")]
                if not ongoing:
                    if not overdue:
                        reported_overdue = False
                    overdue.append(r)
                    if not reported_overdue and (len(overdue) >= 4 or stamp(r["time"]) - stamp(overdue[0]["time"]) >= 300):
                        issues.append(finding("C1", r, "越线后多次请求没有开始摘要", first=overdue[0].get("evidence")))
                        reported_overdue = True
            else:
                overdue.clear()
                over.clear()
    for aid, count in unused.items():
        if count:
            issues.append(finding("C3", ready[aid], "摘要就绪后仍有未应用请求", later_requests=count))
    return issues


def audit(rows, index=None, expected=None):
    index = index or {}
    owners = {(r.get("runtime_id"), r["session"]): r["host_session"] for r in rows
              if r.get("session") and r.get("host_session")}
    groups = defaultdict(list)
    for r in rows:
        owner = r.get("host_session") or owners.get((r.get("runtime_id"), r.get("session")))
        if not owner and r.get("session"):
            owner = "segment:" + r["session"]
        if owner:
            groups[r["host"], owner].append(r)
    reports = []
    for (host, owner), group in groups.items():
        path = index.get((host, owner))
        sections, runtimes = defaultdict(list), defaultdict(list)
        for r in group:
            if r.get("session"):
                sections[r["session"]].append(r)
            if r.get("thread_header") != "different" and r.get("phase") != "derived_thread":
                runtimes[r.get("runtime_id")].append(r)
        issues = []
        for runtime in runtimes.values():
            seen_version = next((r for r in runtime if r.get("version")), None)
            if expected and seen_version and seen_version["version"] != expected:
                issues.append(finding("C5", seen_version, "本段流量使用的网关版本与指定版本不同",
                                      runtime=seen_version["version"], expected=expected))
            cut = None
            tail = []
            applied = False
            for r in runtime:
                if r["event"] == "request_shape" and r.get("phase") == "bypass" and r.get("reason") == "previous_response_id" and applied:
                    cut = cut or r
                if r["event"] == "request_receipt":
                    applied |= bool(r.get("applied"))
                    if r.get("session"):
                        cut, tail = None, []
                    elif cut and isinstance(r.get("input_tokens"), int):
                        tail.append(r)
            if tail:
                issues.append(finding("C2", cut, "续接后主线回执失去 session", receipts=len(tail),
                                      first_input=tail[0]["input_tokens"], last_input=tail[-1]["input_tokens"],
                                      last_evidence=tail[-1].get("evidence")))
        if path:
            marks = compactions(path, host, stamp(group[0]["time"]))
            main = [r for r in group if r["event"] == "request_receipt" and r.get("session")
                    and r.get("thread_header") != "different" and r.get("phase") != "derived_thread"]
            for mark in marks:
                prior = next((r for r in reversed(main) if stamp(r["time"]) <= stamp(mark["time"])), None)
                if prior:
                    sections[prior["session"]].append(mark)
        for part in sections.values():
            issues.extend(segment(sorted(part, key=lambda r: stamp(r["time"])), path, index))
        main = [r for runtime in runtimes.values() for r in runtime]
        last = max((r for r in main if r["event"] == "request_receipt" and r.get("upstream_success")
                    and isinstance(r.get("input_tokens"), int)), key=lambda r: stamp(r["time"]), default={})
        last_threshold = next((r.get("threshold") for r in reversed(group)
                               if r["event"] == "request_observed" and r.get("session") == last.get("session")
                               and r.get("request_id") == last.get("request_id")), None)
        summaries = [{k: r[k] for k in ("time", "session", "artifact_id", "phase", "input_tokens", "version", "evidence")
                      if k in r} for r in group if r["event"] == "summary_ready"]
        reports.append(dict(host=host, host_session=owner, transcript_available=bool(path),
                            last_input_tokens=last.get("input_tokens"), threshold=last_threshold,
                            summaries=summaries, findings=issues))
    return reports


def versions(state, hosts, rows, expected=None):
    installs = []
    for p in sorted((state / "integrations").glob("*.json")):
        host = p.stem.split("-")[0]
        if host not in hosts:
            continue
        location = json.loads(p.read_text()).get("location")
        if not location or Path(location).name != location:
            continue
        manifest = state / "native" / location / "install.json"
        version = json.loads(manifest.read_text()).get("version") if manifest.exists() else None
        generation = location.rsplit("-generation-", 1)[1] if "-generation-" in location else "base"
        seen = [r for r in rows if r["host"] == host and r.get("generation") == generation]
        started = [r for r in seen if r["event"] == "runtime_started"]
        current = started[-1].get("version") if started else None
        last = next((r for r in reversed(rows) if r["host"] == host and r["event"] == "request_observed"
                     and (not started or r["time"] >= started[-1]["time"])), {})
        installs.append(dict(host=host, generation=generation, installed=version, runtime=current,
                             last_observed_generation=last.get("generation"), evidence=str(p.name)))
    for i in installs:
        others = {x["installed"] for x in installs}
        i["finding"] = "C5" if (not i["installed"] or (expected and i["installed"] != expected)
            or (i["runtime"] and i["runtime"] != i["installed"]) or len(others) > 1
            or (i["last_observed_generation"] and i["last_observed_generation"] != i["generation"])) else None
    return installs


def period(value):
    match = re.fullmatch(r"(\d+)([mhd])", value)
    if not match:
        raise argparse.ArgumentTypeError("use 30m, 2h or 30d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--since", type=period, default=2 * 3600)
    p.add_argument("--home", type=Path, default=Path.home())
    p.add_argument("--host", choices=("codex", "claude"))
    p.add_argument("--session", help="host_session tag prefix")
    p.add_argument("--expected-version")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    state = args.home / ".local/share/afu-context"
    hosts = [args.host] if args.host else ["codex", "claude"]
    cutoff = datetime.now(timezone.utc).timestamp() - args.since
    rows, warnings = [], []
    for host in hosts:
        for path in (state / "logs").glob(f"events-{host}-*.jsonl"):
            generation = path.name.split("-")[2]
            with path.open("rb") as stream:
                for n, line in enumerate(stream, 1):
                    try:
                        r = json.loads(line)
                        if r["event"] == "runtime_started" or stamp(r["time"]) >= cutoff:
                            rows.append(dict(r, generation=generation, evidence=f"{path.name}:{n}"))
                    except (KeyError, TypeError, ValueError):
                        warnings.append(f"{path.name}:{n}")
    rows.sort(key=lambda r: stamp(r["time"]))
    recent = [r for r in rows if stamp(r["time"]) >= cutoff]
    if args.session:
        keys = {r.get("session") for r in recent if r.get("host_session", "").startswith(args.session)} - {None}
        recent = [r for r in recent if r.get("session") in keys or r.get("host_session", "").startswith(args.session)]
    result = dict(conversations=audit(recent, transcript_index(args.home), args.expected_version),
                  installations=versions(state, hosts, rows, args.expected_version), unreadable_lines=warnings)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for r in result["conversations"]:
            print(r["host"], r["host_session"], f'{len(r["findings"])} findings')
            for f in r["findings"]:
                print(" ", json.dumps(f, ensure_ascii=False))
        for i in result["installations"]:
            print(json.dumps(i, ensure_ascii=False))
        if warnings:
            print("Unreadable lines:", len(warnings))


if __name__ == "__main__":
    main()
