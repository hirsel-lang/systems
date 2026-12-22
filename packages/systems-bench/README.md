# Benchmark

The cost of the decisions that the Places and the browser share, without a Store. A row named `bare`
does the least work that gives the same answer.

```sh
hirsel build packages/systems-bench --release -o build/systems-bench
build/systems-bench ledger-post 2000000
```

Hirsel `73ec8ff05f`, release build, one pinned performance core of an Intel i9-13900 that other jobs
were also using. Instructions are the difference between a run and one of twice the count. Times are
medians of 15 alternating pairs with the floor. The ratio is the median of the pairs, with the 4th
and 12th of the 15 beside it.

| Row | Work | Instructions | ns | Floor | Time ratio |
|---|---|---:|---:|---|---:|
| `bare-transfer` | Check and move an amount between two balances | 114 | 17 | | |
| `ledger-post` | `decide`, a new posting | 214 | 27 | `bare-transfer` | 1.82 (1.21 to 2.50) |
| `ledger-held` | `decide_with_holds`, credit partly reserved | 707 | 91 | `bare-transfer` | 5.39 (4.14 to 6.07) |
| `ledger-replay` | `decide`, a retry answered from its receipt | 191 | 25 | `bare-transfer` | 1.60 (1.21 to 2.00) |
| `bare-sha256` | One SHA-256 of the encoded terms | 1,319 | 287 | | |
| `order-fingerprint` | `fingerprint` of an order's charge | 44,343 | 9,255 | `bare-sha256` | 33.5 (28.8 to 39.3) |
| `order-settled` | One simulated order from admission to its last delivery | 715,488 | 128,868 | none | |

Not measured: a transfer or an order through a running Place. Their client is `hirsel call`, which
can't start on Hirsel `f4c046c5` to `73ec8ff05f`.
