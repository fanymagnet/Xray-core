#!/usr/bin/env python3
"""Compares how much garbage xray binaries make under iperf3 load through VLESS+TLS.

Counts allocations, allocated bytes, GC cycles and the CPU time of the GC per traffic.
Each xray process runs on one core with GOMAXPROCS=1. Runs alternate between the binaries,
so drift of the machine hits all of them alike. See README.md.
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import ssl
import statistics
import subprocess
import tempfile
import time
import urllib.request
import uuid
from collections import defaultdict

TICK = os.sysconf("SC_CLK_TCK")
DATAGRAM = 1200
# gctrace: "gc 12 @1.2s 0%: ... clock, 0.01+0.2/0.1/0+0.003 ms cpu, ..."
GC_TRACE = re.compile(r"^gc (\d+) .*?, ([\d.+/]+) ms cpu", re.MULTILINE)
CLIENT_METRICS, SERVER_METRICS = 11111, 11112
PROXY_PORT, IPERF_PORT, VLESS_PORT = 5201, 5202, 10000


def write_configs(directory):
    key, cert = f"{directory}/key.pem", f"{directory}/cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost"],
        check=True, capture_output=True)
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(open(cert).read())).hexdigest()
    user = str(uuid.uuid4())
    server = {
        "log": {"loglevel": "warning"},
        "metrics": {"tag": "metrics", "listen": f"127.0.0.1:{SERVER_METRICS}"},
        "inbounds": [{
            "listen": "127.0.0.1", "port": VLESS_PORT, "protocol": "vless",
            "settings": {"clients": [{"id": user}], "decryption": "none"},
            "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {
                "certificates": [{"certificateFile": cert, "keyFile": key}]}},
        }],
        # Freedom blocks private addresses by default; iperf3 listens on loopback.
        "outbounds": [{"protocol": "freedom", "settings": {
            "firewall": [{"action": "allow", "ip": ["127.0.0.1"]}]}}],
    }
    client = {
        "log": {"loglevel": "warning"},
        "metrics": {"tag": "metrics", "listen": f"127.0.0.1:{CLIENT_METRICS}"},
        "inbounds": [{
            "listen": "127.0.0.1", "port": PROXY_PORT, "protocol": "dokodemo-door",
            "settings": {"address": "127.0.0.1", "port": IPERF_PORT, "network": "tcp,udp"},
        }],
        "outbounds": [{
            "protocol": "vless",
            "settings": {"address": "127.0.0.1", "port": VLESS_PORT, "id": user, "encryption": "none"},
            "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {
                "serverName": "localhost", "pinnedPeerCertSha256": pin}},
        }],
    }
    for name, config in (("server", server), ("client", client)):
        with open(f"{directory}/{name}.json", "w") as f:
            json.dump(config, f)


def wait_listening(port):
    """Waits for a listening TCP socket without connecting: a connection would reach iperf3."""
    for _ in range(100):
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in open(table).readlines()[1:]:
                fields = line.split()
                if fields[3] == "0A" and int(fields[1].split(":")[1], 16) == port:
                    return
        time.sleep(0.05)
    raise RuntimeError(f"port {port} is not listening")


def cpu_seconds(pid):
    fields = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / TICK


def memstats(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/debug/vars") as r:
        m = json.load(r)["memstats"]
    return {k: m[k] for k in ("Mallocs", "TotalAlloc", "NumGC")}


def gc_cpu_seconds(trace, first, last):
    """Sums the CPU time of GC cycles first..last from a gctrace log, idle marking included."""
    return sum(sum(float(v) for v in re.split(r"[+/]", cpu)) / 1e3
               for number, cpu in GC_TRACE.findall(open(trace).read())
               if first <= int(number) <= last)


def pinned(cpu, args, env=None, stderr=subprocess.DEVNULL):
    return subprocess.Popen(["taskset", "-c", str(cpu), *args], env=env,
                            stdout=subprocess.DEVNULL, stderr=stderr)


def measure(binary, mode, args, directory, profile=None):
    """Runs one iperf3 test through a fresh client and server, returns counters of both."""
    cpus = args.cpus
    env = dict(os.environ, GOMAXPROCS="1", GODEBUG="gctrace=1")
    traces = {name: open(f"{directory}/{name}.gctrace", "w") for name in ("server", "client")}
    processes = [
        pinned(cpus[2], ["iperf3", "-s", "-1", "-p", str(IPERF_PORT)]),
        pinned(cpus[0], [binary, "run", "-c", f"{directory}/server.json"], env, traces["server"]),
        pinned(cpus[1], [binary, "run", "-c", f"{directory}/client.json"], env, traces["client"]),
    ]
    sides = {"client": (processes[2], CLIENT_METRICS), "server": (processes[1], SERVER_METRICS)}
    try:
        for port in (IPERF_PORT, VLESS_PORT, PROXY_PORT, CLIENT_METRICS, SERVER_METRICS):
            wait_listening(port)
        command = ["taskset", "-c", str(cpus[3]), "iperf3", "-c", "127.0.0.1", "-p", str(PROXY_PORT),
                   "-t", str(args.seconds), "-J"]
        if mode == "udp":
            command += ["-u", "-b", args.udp_rate, "-l", str(DATAGRAM)]
        before = {name: (cpu_seconds(p.pid), memstats(port)) for name, (p, port) in sides.items()}
        with concurrent.futures.ThreadPoolExecutor() as pool:
            profiles = [pool.submit(urllib.request.urlretrieve,
                                    f"http://127.0.0.1:{port}/debug/pprof/profile?seconds={args.seconds - 1}",
                                    f"{profile}-{name}.cpu")
                        for name, (_, port) in sides.items()] if profile else []
            run = subprocess.run(command, capture_output=True, text=True)
            for p in profiles:
                p.result()
        report = json.loads(run.stdout)
        if run.returncode:
            raise RuntimeError(report.get("error", run.stderr))
        total = report["end"]["sum" if mode == "udp" else "sum_received"]
        result = {"mode": mode, "binary": binary, "bytes": total["bytes"]}
        for name, (p, port) in sides.items():
            cpu, counters = before[name]
            after = memstats(port)
            traces[name].flush()
            result[name] = {"cpu_s": cpu_seconds(p.pid) - cpu,
                            "gc_cpu_s": gc_cpu_seconds(traces[name].name, counters["NumGC"] + 1, after["NumGC"]),
                            **{k: after[k] - counters[k] for k in counters}}
            if profile:
                urllib.request.urlretrieve(f"http://127.0.0.1:{port}/debug/pprof/allocs",
                                           f"{profile}-{name}.allocs")
        return result
    finally:
        for p in processes:
            p.kill()
            p.wait()
        for trace in traces.values():
            trace.close()


METRICS = {
    "allocations per packet": lambda r, s: s["Mallocs"] / (r["bytes"] / DATAGRAM),
    "allocations per MB": lambda r, s: s["Mallocs"] / (r["bytes"] / 1e6),
    "allocated KB per MB": lambda r, s: s["TotalAlloc"] / 1e3 / (r["bytes"] / 1e6),
    "GC cycles per GB": lambda r, s: s["NumGC"] / (r["bytes"] / 1e9),
    "GC CPU ms per GB": lambda r, s: s["gc_cpu_s"] * 1e3 / (r["bytes"] / 1e9),
    "GC share of CPU, %": lambda r, s: 100 * s["gc_cpu_s"] / s["cpu_s"],
}


def summarize(path):
    """Prints medians and ranges per mode and side, and the change of each binary against the first."""
    values = defaultdict(list)
    binaries = []
    for line in open(path):
        r = json.loads(line)
        binary = os.path.basename(r["binary"])
        if binary not in binaries:
            binaries.append(binary)
        for side in ("client", "server"):
            for metric, value in METRICS.items():
                values[r["mode"], side, metric, binary].append(value(r, r[side]))
    for mode, side in sorted({(m, s) for m, s, _, _ in values}):
        print(f"\n{mode} {side}")
        print(f"  {'':24}" + "".join(f"{b:>30}" for b in binaries) + "      change")
        for metric in METRICS:
            if metric == "allocations per packet" and mode != "udp":
                continue
            runs = [sorted(values[mode, side, metric, b]) for b in binaries]
            medians = [statistics.median(r) for r in runs]
            cells = "".join(f"{f'{m:.4g} [{r[0]:.4g}..{r[-1]:.4g}]':>30}" for m, r in zip(medians, runs))
            change = "".join(f"  {100 * (m / medians[0] - 1):+.0f}%" for m in medians[1:]) if medians[0] else ""
            print(f"  {metric:24}{cells}{change}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binaries", nargs="*", help="xray binaries to compare")
    parser.add_argument("--runs", type=int, default=10, help="runs per binary and mode")
    parser.add_argument("--seconds", type=int, default=10, help="length of one run")
    parser.add_argument("--modes", default="tcp,udp", help="tcp: unlimited bulk; udp: fixed rate, 1200 B")
    parser.add_argument("--udp-rate", default="200M", help="iperf3 rate of the udp mode")
    parser.add_argument("--cpus", default="2,3,6,7", help="cores of xray server, xray client, iperf3 server, client")
    parser.add_argument("--profile", action="store_true", help="also save CPU and allocation profiles")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "results",
                                                      time.strftime("%Y%m%d-%H%M%S")))
    parser.add_argument("--summary", metavar="RESULTS", help="only summarize a results.jsonl")
    args = parser.parse_args()
    if args.summary:
        summarize(args.summary)
        return
    if not args.binaries:
        parser.error("no binaries given")
    args.cpus = [int(c) for c in args.cpus.split(",")]
    binaries = [os.path.abspath(b) for b in args.binaries]
    os.makedirs(args.out, exist_ok=True)
    results = os.path.join(args.out, "results.jsonl")
    with tempfile.TemporaryDirectory() as directory, open(results, "a") as out:
        write_configs(directory)
        for i in range(args.runs):
            for mode in args.modes.split(","):
                for binary in binaries:
                    out.write(json.dumps(measure(binary, mode, args, directory)) + "\n")
                    out.flush()
            print(f"run {i + 1}/{args.runs}", flush=True)
        if args.profile:
            for mode in args.modes.split(","):
                for binary in binaries:
                    measure(binary, mode, args, directory,
                            os.path.join(args.out, f"{os.path.basename(binary)}-{mode}"))
    summarize(results)


main()
