#!/usr/bin/env python3
"""Automated, reproducible performance benchmark suite for Vector vs competitors.

Fixes the key pitfalls of ad-hoc browser benchmarks:
  - Deterministic local HTML fixtures (eliminates internet jitter) + optional --live-urls
  - Configurable N iterations reporting p50 (median), p95, min, max
  - Full process-tree RSS memory (controller + all child Chrome processes)
  - Real `tiktoken` (`cl100k_base`) token count when installed, otherwise explicit `chars/4` estimate
  - Snapshot completeness assertions (verifies expected interactive controls are actually present)
  - Fair transport labels (`cli` vs `mcp-stdio`)
  - Outputs JSON, Markdown report, and JUnit XML (for Jenkins trend graphs)
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import math
import os
import platform
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT / "fixtures"

FIXTURE_SPECS = [
    ("checkout.html", ["Full name", "Work email", "Billing cycle", "Continue to payment"]),
    ("dashboard.html", ["Runtime Dashboard", "Filter runs", "New Run", "Export CSV", "Inspect 1"]),
    ("long-article.html", ["Semantic Snapshot Architecture", "Helpful", "Next Guide"]),
    ("spa-modals.html", ["Workspace Settings", "General", "Members", "Delete workspace"]),
]


def count_tokens(text: str) -> tuple[int, str]:
    try:
        import tiktoken  # type: ignore

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text)), "tiktoken:cl100k_base"
    except Exception:
        return round(len(text) / 4), "est:chars/4"


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (p / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(s[lo], 2)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 2)


def stats(values: list[float]) -> dict[str, float]:
    return {
        "min": round(min(values), 2) if values else 0.0,
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "max": round(max(values), 2) if values else 0.0,
    }


def process_tree_rss_mb(root_pid: int) -> tuple[float | None, float | None]:
    """Return (controller_rss_mb, full_tree_rss_mb) using `ps`."""
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,rss="], text=True, stderr=subprocess.DEVNULL
        )
    except Exception:
        return None, None

    children: dict[int, list[int]] = {}
    rss_map: dict[int, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        rss_map[pid] = rss
        children.setdefault(ppid, []).append(pid)

    if root_pid not in rss_map:
        return None, None

    seen: set[int] = set()
    stack = [root_pid]
    total_kb = 0
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        total_kb += rss_map.get(cur, 0)
        stack.extend(children.get(cur, []))

    return round(rss_map[root_pid] / 1024.0, 2), round(total_kb / 1024.0, 2)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class ReusableThreadingServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class FixtureServer:
    def __init__(self) -> None:
        handler = functools.partial(QuietHandler, directory=str(FIXTURES_DIR))
        self.httpd = ReusableThreadingServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def check_completeness(snapshot_text: str, required: list[str]) -> tuple[int, int, list[str]]:
    if not required:
        return 0, 0, []
    lower = snapshot_text.lower()
    missing = [item for item in required if item.lower() not in lower]
    return len(required) - len(missing), len(required), missing


def find_chrome() -> str | None:
    candidates = [
        os.environ.get("VECTOR_CHROME_PATH", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def fetch_html(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "vector-bench/1.0 (+https://github.com/rufatazizzade/vector-bench)"
        },
    )
    try:
        return urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] raw HTML fetch failed for {url}: {exc}", file=sys.stderr)
        return ""


def bench_vector_cli(
    vector_bin: str, targets: list[tuple[str, str, list[str]]], iterations: int
) -> dict:
    sock = f"/tmp/vector-bench-{os.getpid()}.sock"
    if os.path.exists(sock):
        os.remove(sock)

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [vector_bin, "--socket", sock, "daemon", "start"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(300):
        if os.path.exists(sock):
            break
        time.sleep(0.02)
    else:
        proc.terminate()
        raise RuntimeError("vector daemon did not create socket in time")
    cold_ms = round((time.perf_counter() - t0) * 1000, 2)

    def call(*args: str) -> tuple[dict, float]:
        s = time.perf_counter()
        out = subprocess.check_output([vector_bin, "--socket", sock, *args], text=True, timeout=30)
        return json.loads(out), (time.perf_counter() - s) * 1000

    pages: dict[str, dict] = {}
    ctrl_rss, tree_rss = None, None
    try:
        for label, url, required in targets:
            _, open_ms = call("open", url)
            snap_times: list[float] = []
            snap_text = ""
            for _ in range(iterations):
                res, ms = call("snap")
                snap_times.append(ms)
                snap_text = res["result"]["snapshot"]

            html = fetch_html(url)
            html_bytes = len(html.encode("utf-8"))
            html_tok, tok_method = count_tokens(html)
            snap_bytes = len(snap_text.encode("utf-8"))
            snap_tok, _ = count_tokens(snap_text)
            found, total, missing = check_completeness(snap_text, required)
            pages[label] = {
                "url": url,
                "open_ms": round(open_ms, 2),
                "snap_ms": stats(snap_times),
                "snap_bytes": snap_bytes,
                "snap_tokens": snap_tok,
                "html_bytes": html_bytes,
                "html_tokens": html_tok,
                "token_method": tok_method,
                "reduction_x": round(html_bytes / snap_bytes, 2) if snap_bytes else 0.0,
                "completeness_found": found,
                "completeness_total": total,
                "missing_labels": missing,
            }
        ctrl_rss, tree_rss = process_tree_rss_mb(proc.pid)
    finally:
        try:
            call("daemon", "stop")
        except Exception:
            proc.terminate()
        proc.wait(timeout=10)

    return {
        "tool": "vector",
        "transport": "cli",
        "binary_mb": round(os.path.getsize(vector_bin) / (1024 * 1024), 2),
        "cold_start_ms": cold_ms,
        "controller_rss_mb": ctrl_rss,
        "full_tree_rss_mb": tree_rss,
        "pages": pages,
    }


def bench_agent_browser_cli(
    ab_bin: str, targets: list[tuple[str, str, list[str]]], iterations: int
) -> dict:
    t0 = time.perf_counter()
    subprocess.run(
        [ab_bin, "open", targets[0][1]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=45,
    )
    cold_ms = round((time.perf_counter() - t0) * 1000, 2)

    pages: dict[str, dict] = {}
    try:
        for label, url, required in targets:
            s = time.perf_counter()
            subprocess.run(
                [ab_bin, "open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=30,
            )
            open_ms = (time.perf_counter() - s) * 1000
            snap_times: list[float] = []
            snap_text = ""
            for _ in range(iterations):
                s = time.perf_counter()
                snap_text = subprocess.check_output([ab_bin, "snapshot"], text=True, timeout=30)
                snap_times.append((time.perf_counter() - s) * 1000)

            html = fetch_html(url)
            html_bytes = len(html.encode("utf-8"))
            html_tok, tok_method = count_tokens(html)
            snap_bytes = len(snap_text.encode("utf-8"))
            snap_tok, _ = count_tokens(snap_text)
            found, total, missing = check_completeness(snap_text, required)
            pages[label] = {
                "url": url,
                "open_ms": round(open_ms, 2),
                "snap_ms": stats(snap_times),
                "snap_bytes": snap_bytes,
                "snap_tokens": snap_tok,
                "html_bytes": html_bytes,
                "html_tokens": html_tok,
                "token_method": tok_method,
                "reduction_x": round(html_bytes / snap_bytes, 2) if snap_bytes else 0.0,
                "completeness_found": found,
                "completeness_total": total,
                "missing_labels": missing,
            }
    finally:
        subprocess.run([ab_bin, "close"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)

    return {
        "tool": "agent-browser",
        "transport": "cli",
        "binary_mb": None,
        "cold_start_ms": cold_ms,
        "controller_rss_mb": None,
        "full_tree_rss_mb": None,
        "pages": pages,
    }


def bench_vector_mcp(
    vector_bin: str, targets: list[tuple[str, str, list[str]]], iterations: int
) -> dict:
    sock = f"/tmp/vector-mcp-bench-{os.getpid()}.sock"
    if os.path.exists(sock):
        os.remove(sock)

    t0 = time.perf_counter()
    daemon = subprocess.Popen(
        [vector_bin, "--socket", sock, "daemon", "start"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(300):
        if os.path.exists(sock):
            break
        time.sleep(0.02)
    else:
        daemon.terminate()
        raise RuntimeError("vector daemon did not create socket in time")

    mcp = subprocess.Popen(
        [vector_bin, "--socket", sock, "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    def rpc(mid: int, method: str, params: dict | None = None) -> dict:
        assert mcp.stdin and mcp.stdout
        msg: dict = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        mcp.stdin.write(json.dumps(msg) + "\n")
        mcp.stdin.flush()
        while True:
            line = mcp.stdout.readline()
            if not line:
                raise RuntimeError("EOF from vector mcp")
            data = json.loads(line)
            if data.get("id") == mid:
                return data

    pages: dict[str, dict] = {}
    ctrl_rss, tree_rss = None, None
    try:
        rpc(
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vector-bench", "version": "1.0"},
            },
        )
        cold_ms = round((time.perf_counter() - t0) * 1000, 2)

        mid = 2
        for label, url, required in targets:
            s = time.perf_counter()
            rpc(mid, "tools/call", {"name": "vector_open", "arguments": {"url": url}})
            open_ms = (time.perf_counter() - s) * 1000
            mid += 1

            snap_times: list[float] = []
            snap_text = ""
            for _ in range(iterations):
                s = time.perf_counter()
                resp = rpc(mid, "tools/call", {"name": "vector_snapshot", "arguments": {}})
                snap_times.append((time.perf_counter() - s) * 1000)
                mid += 1
                parts = resp.get("result", {}).get("content", [])
                raw_text = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")
                try:
                    parsed = json.loads(raw_text)
                    snap_text = parsed.get("result", {}).get("snapshot", raw_text)
                except Exception:
                    snap_text = raw_text

            html = fetch_html(url)
            html_bytes = len(html.encode("utf-8"))
            html_tok, tok_method = count_tokens(html)
            snap_bytes = len(snap_text.encode("utf-8"))
            snap_tok, _ = count_tokens(snap_text)
            found, total, missing = check_completeness(snap_text, required)
            pages[label] = {
                "url": url,
                "open_ms": round(open_ms, 2),
                "snap_ms": stats(snap_times),
                "snap_bytes": snap_bytes,
                "snap_tokens": snap_tok,
                "html_bytes": html_bytes,
                "html_tokens": html_tok,
                "token_method": tok_method,
                "reduction_x": round(html_bytes / snap_bytes, 2) if snap_bytes else 0.0,
                "completeness_found": found,
                "completeness_total": total,
                "missing_labels": missing,
            }
        ctrl_rss, tree_rss = process_tree_rss_mb(daemon.pid)
    finally:
        mcp.terminate()
        try:
            mcp.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mcp.kill()
        subprocess.run(
            [vector_bin, "--socket", sock, "daemon", "stop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            daemon.wait(timeout=5)
        except subprocess.TimeoutExpired:
            daemon.kill()

    return {
        "tool": "vector-mcp",
        "transport": "mcp-stdio",
        "binary_mb": round(os.path.getsize(vector_bin) / (1024 * 1024), 2),
        "cold_start_ms": cold_ms,
        "controller_rss_mb": ctrl_rss,
        "full_tree_rss_mb": tree_rss,
        "pages": pages,
    }


def bench_playwright_mcp(
    pmcp_bin: str,
    chrome_bin: str,
    targets: list[tuple[str, str, list[str]]],
    iterations: int,
) -> dict:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [pmcp_bin, "--headless", "--executable-path", chrome_bin],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    def rpc(mid: int, method: str, params: dict | None = None) -> dict:
        assert proc.stdin and proc.stdout
        msg: dict = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("EOF from playwright-mcp")
            data = json.loads(line)
            if data.get("id") == mid:
                return data

    pages: dict[str, dict] = {}
    ctrl_rss, tree_rss = None, None
    try:
        rpc(
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vector-bench", "version": "1.0"},
            },
        )
        assert proc.stdin
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        cold_ms = round((time.perf_counter() - t0) * 1000, 2)

        mid = 2
        for label, url, required in targets:
            s = time.perf_counter()
            rpc(mid, "tools/call", {"name": "browser_navigate", "arguments": {"url": url}})
            open_ms = (time.perf_counter() - s) * 1000
            mid += 1

            snap_times: list[float] = []
            snap_text = ""
            for _ in range(iterations):
                s = time.perf_counter()
                resp = rpc(mid, "tools/call", {"name": "browser_snapshot", "arguments": {}})
                snap_times.append((time.perf_counter() - s) * 1000)
                mid += 1
                parts = resp.get("result", {}).get("content", [])
                snap_text = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

            html = fetch_html(url)
            html_bytes = len(html.encode("utf-8"))
            html_tok, tok_method = count_tokens(html)
            snap_bytes = len(snap_text.encode("utf-8"))
            snap_tok, _ = count_tokens(snap_text)
            found, total, missing = check_completeness(snap_text, required)
            pages[label] = {
                "url": url,
                "open_ms": round(open_ms, 2),
                "snap_ms": stats(snap_times),
                "snap_bytes": snap_bytes,
                "snap_tokens": snap_tok,
                "html_bytes": html_bytes,
                "html_tokens": html_tok,
                "token_method": tok_method,
                "reduction_x": round(html_bytes / snap_bytes, 2) if snap_bytes else 0.0,
                "completeness_found": found,
                "completeness_total": total,
                "missing_labels": missing,
            }
        ctrl_rss, tree_rss = process_tree_rss_mb(proc.pid)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    return {
        "tool": "playwright-mcp",
        "transport": "mcp-stdio",
        "binary_mb": None,
        "cold_start_ms": cold_ms,
        "controller_rss_mb": ctrl_rss,
        "full_tree_rss_mb": tree_rss,
        "pages": pages,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# Vector Performance Benchmark Report",
        "",
        f"- **Timestamp (UTC):** `{report['timestamp']}`",
        f"- **Host:** `{report['host']}`",
        f"- **Iterations per page:** `{report['iterations']}`",
        "",
        "## Process Footprint & Startup",
        "",
        "| Tool | Transport | Cold Start (ms) | Controller RSS (MB) | Full Tree RSS (MB) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in report["results"]:
        if "error" in r:
            lines.append(f"| `{r['tool']}` | — | ERROR: {r['error']} | — | — |")
            continue
        ctrl = r.get("controller_rss_mb")
        tree = r.get("full_tree_rss_mb")
        lines.append(
            f"| `{r['tool']}` | `{r['transport']}` | {r['cold_start_ms']} | "
            f"{ctrl if ctrl is not None else '—'} | {tree if tree is not None else '—'} |"
        )
    lines.extend(["", "## Per-Page Metrics", ""])
    lines.append(
        "| Tool | Page | `open` (ms) | `snap` p50 (ms) | `snap` p95 (ms) | Tokens | Reduction | Completeness |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in report["results"]:
        if "error" in r:
            continue
        for label, p in r["pages"].items():
            comp = (
                f"{p['completeness_found']}/{p['completeness_total']}"
                if p["completeness_total"]
                else "n/a"
            )
            lines.append(
                f"| `{r['tool']}` | `{label}` | {p['open_ms']} | {p['snap_ms']['p50']} | "
                f"{p['snap_ms']['p95']} | {p['snap_tokens']} | {p['reduction_x']}× | {comp} |"
            )
    return "\n".join(lines) + "\n"


def render_junit_xml(report: dict) -> str:
    suite = ET.Element("testsuite", name="vector-bench")
    total = 0
    failures = 0
    for r in report["results"]:
        if "error" in r:
            total += 1
            failures += 1
            tc = ET.SubElement(suite, "testcase", classname=r["tool"], name="benchmark_run")
            fail = ET.SubElement(tc, "failure", message=str(r["error"]))
            fail.text = str(r["error"])
            continue
        for label, p in r["pages"].items():
            total += 1
            tc = ET.SubElement(
                suite,
                "testcase",
                classname=r["tool"],
                name=f"{label} (p50={p['snap_ms']['p50']}ms, tok={p['snap_tokens']})",
                time=str(round(p["snap_ms"]["p50"] / 1000.0, 4)),
            )
            if p["missing_labels"]:
                failures += 1
                fail = ET.SubElement(
                    tc,
                    "failure",
                    message=f"Missing labels: {', '.join(p['missing_labels'])}",
                )
                fail.text = f"Snapshot missing expected labels: {p['missing_labels']}"
    suite.set("tests", str(total))
    suite.set("failures", str(failures))
    return ET.tostring(suite, encoding="unicode", xml_declaration=True)


PUBLIC_CORPUS_URLS: list[str] = [
    "https://news.ycombinator.com/",
    "https://en.wikipedia.org/wiki/Rust_(programming_language)",
    "https://playwright.dev/",
    "https://www.rust-lang.org/",
    "https://demo.playwright.dev/todomvc/#/",
    "https://the-internet.herokuapp.com/",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Vector automated benchmark suite")
    parser.add_argument("--iterations", type=int, default=20, help="Warm snap iterations per page")
    parser.add_argument(
        "--tools",
        default="vector,agent-browser,playwright-mcp",
        help="Comma-separated list of tools",
    )
    parser.add_argument(
        "--corpus",
        choices=("fixtures", "public", "all"),
        default="fixtures",
        help="Target corpus: local fixtures only (default), bot-friendly public sites, or both",
    )
    parser.add_argument("--live-urls", default="", help="Optional comma-separated live URLs")
    parser.add_argument("--out-dir", default="results", help="Output directory")
    parser.add_argument(
        "--vector-bin",
        default=os.environ.get("VECTOR_BIN", "vector"),
        help="Path to vector release binary",
    )
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    server = FixtureServer()
    server.start()
    targets: list[tuple[str, str, list[str]]] = []
    if args.corpus in ("fixtures", "all"):
        targets.extend(
            (name, f"{server.base_url}/{name}", req) for name, req in FIXTURE_SPECS
        )
    if args.corpus in ("public", "all"):
        targets.extend((u, u, []) for u in PUBLIC_CORPUS_URLS)
    for raw in args.live_urls.split(","):
        u = raw.strip()
        if u:
            targets.append((u, u, []))

    wanted = {t.strip() for t in args.tools.split(",") if t.strip()}
    results: list[dict] = []
    chrome = find_chrome()

    try:
        if "vector" in wanted:
            vbin = shutil.which(args.vector_bin) or (
                args.vector_bin if os.path.isfile(args.vector_bin) else None
            )
            if vbin:
                try:
                    results.append(bench_vector_cli(vbin, targets, args.iterations))
                except Exception as exc:
                    results.append({"tool": "vector", "error": str(exc)})
            else:
                print(f"[skip] vector binary not found: {args.vector_bin}", file=sys.stderr)

        if "vector-mcp" in wanted:
            vbin = shutil.which(args.vector_bin) or (
                args.vector_bin if os.path.isfile(args.vector_bin) else None
            )
            if vbin:
                try:
                    results.append(bench_vector_mcp(vbin, targets, args.iterations))
                except Exception as exc:
                    results.append({"tool": "vector-mcp", "error": str(exc)})
            else:
                print(f"[skip] vector binary not found: {args.vector_bin}", file=sys.stderr)

        if "agent-browser" in wanted:
            ab = shutil.which("agent-browser")
            if ab:
                try:
                    results.append(bench_agent_browser_cli(ab, targets, args.iterations))
                except Exception as exc:
                    results.append({"tool": "agent-browser", "error": str(exc)})
            else:
                print("[skip] agent-browser not found on PATH", file=sys.stderr)

        if "playwright-mcp" in wanted:
            pmcp = shutil.which("playwright-mcp")
            if pmcp and chrome:
                try:
                    results.append(bench_playwright_mcp(pmcp, chrome, targets, args.iterations))
                except Exception as exc:
                    results.append({"tool": "playwright-mcp", "error": str(exc)})
            else:
                print("[skip] playwright-mcp or Chrome not found", file=sys.stderr)
    finally:
        server.stop()

    report = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "host": f"{platform.system()} {platform.machine()} ({platform.platform()})",
        "iterations": args.iterations,
        "results": results,
    }

    (out_dir / "latest.json").write_text(json.dumps(report, indent=2) + "\n")
    (out_dir / "latest.md").write_text(render_markdown(report))
    (out_dir / "junit.xml").write_text(render_junit_xml(report))
    print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
