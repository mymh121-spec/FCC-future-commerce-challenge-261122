# ⚡ api_data: 1.2× faster

`python _bench_fcc_phase4.py` went from **1.47s** to **1.25s** (median of 5 runs each, original and Rust interleaved).

![fast-anything report](report.svg)

| function | per call | checked against |
|---|---|---|
| `offer_ranking.score_title_relevance` | **2.7×** (11.5µs → 4.3µs) | 800/800 recorded real calls |

The original code stays in place: set `FAST_ANYTHING_DISABLE=1` to run it, or `fast-anything disable <id>` to remove the switch.

<sub>Made with [fast-anything](https://github.com/EL4CTEO/fast-anything)</sub>
