# proxybench

Compares how much garbage xray binaries make under real proxy load: allocations, allocated bytes,
GC cycles and CPU time of the GC, per packet and per traffic. Microbenchmarks show one function;
this shows the whole process.

## Setup

- Server: VLESS inbound with TLS on a self-signed certificate, `freedom` outbound.
- Client: `dokodemo-door` on TCP and UDP, VLESS outbound with TLS, certificate pinned.
- Load: `iperf3` through the client to an `iperf3` server behind the server.
- Each xray process runs on its own core with `GOMAXPROCS=1`, closer to a router than a desktop.
- Every run starts a fresh client and server. Runs alternate between the binaries.
- Counters per run: allocations, allocated bytes and GC cycles from `memstats` of `/debug/vars`
  (the `metrics` app); CPU time of the GC from `GODEBUG=gctrace=1`, idle marking included;
  CPU time of each process from `/proc`, for the share of the GC.

Modes:

- `tcp`: bulk TCP at full speed, the `readv`/`writev` path.
- `udp`: 1200-byte datagrams at a fixed rate (200 Mbit/s by default), through XUDP.

## Usage

Needs `iperf3`, `openssl`, `taskset`, Python 3 and at least 8 cores (see `--cpus`).

```sh
git archive upstream/main | tar -x -C /tmp/main && (cd /tmp/main && go build -o /tmp/xray-main ./main)
go build -o /tmp/xray-patched ./main
testing/proxybench/bench.py /tmp/xray-main /tmp/xray-patched           # 10 runs of 10 s per mode
testing/proxybench/bench.py --profile --runs 1 /tmp/xray-main          # plus CPU and alloc profiles
testing/proxybench/bench.py --summary testing/proxybench/results/<run>/results.jsonl
go tool pprof -top -cum /tmp/xray-main testing/proxybench/results/<run>/xray-main-udp-server.cpu
```

Results and profiles go to `results/`, which git ignores.

## Results, 2026-11-27

Intel Core Ultra 7 266V, Linux, Go 1.27.4. Upstream main `4d0bfb4d` against `patched` on top of it.
10 runs of 10 s, medians.

Where the CPU of xray goes on main:

| | Syscalls | AES-GCM | Allocation and GC |
| --- | ---: | ---: | ---: |
| UDP, client | 67% | 3% | 1% |
| UDP, server | 67% | 6% | 4% |
| TCP, server | 74% | 14% | <1% |

main against `patched`, medians:

| | Allocations | Allocated bytes | GC cycles | GC CPU time | GC share of CPU |
| --- | ---: | ---: | ---: | ---: | ---: |
| UDP, client | 10.0 → 9.0 per packet (−10%) | 244 → 224 KB per MB (−8%) | 100 → 88 per GB (−12%) | 203 → 185 ms per GB (−9%) | 1.36 → 1.22% |
| UDP, server | 9.5 → 7.5 per packet (−21%) | 213 → 208 KB per MB (−2%) | 84 → 80 per GB (−5%) | 191 → 183 ms per GB (−4%) | 1.42 → 1.33% |
| TCP, client | 291 → 260 per MB (−11%) | 9.3 → 8.9 KB per MB (−5%) | 3.9 → 3.7 per GB (−5%) | 3.3 → 3.1 ms per GB (−4%) | 1.03 → 0.99% |
| TCP, server | 244 → 244 per MB | 6.9 → 6.9 KB per MB | 2.8 → 2.8 per GB | 2.4 → 2.4 ms per GB | 0.38 → 0.38% |

Allocation counts are exact from run to run; GC cycles and GC CPU time vary by up to ±10%,
so changes below that are within noise.

The changes remove one allocation of every ten per UDP packet on the client and two of ten on the
server, and with them about a tenth of GC cycles and GC CPU time on the UDP client. The GC takes
only 1–1.5% of the CPU of xray on x86, so the total CPU time does not move beyond noise. A UDP
packet costs about 18 µs of CPU, two thirds of it in syscalls: fewer syscalls per packet
(`sendmmsg`/`recvmmsg`, UDP GSO/GRO) is the lever for CPU.
Low-end ARM and MIPS devices are not measured yet.
