# Benchmarks

```console
uv run --no-sync python benchmarks/benchmark_10k.py
uv run --no-sync python benchmarks/benchmark_10k.py --size 2000 --warmup 2 --iterations 20
uv run --no-sync pytest tests/benchmarks
```

The script builds a synthetic catalog (default 10,000 Skills, each depending on two
earlier Skills) and, for every case, runs `--warmup` untimed rounds followed by
`--iterations` timed rounds, reporting the median and 95th percentile (nearest
rank) in milliseconds. No network, model or framework is used. It prints results
only; nothing asserts wall-clock times.

| Case | Measures |
|---|---|
| `construct_skills` | Building and validating every `Skill` model |
| `registry_put_all` | `InMemorySkillRegistry.put` of the whole catalog into a fresh registry |
| `registry_get_each` | `get(SkillRef)` of every Skill |
| `registry_all` | `all(SkillQuery())` |
| `registry_100_concurrent_gets` | 100 concurrent `get` calls |
| `resolve_dependencies_10_roots` | `resolve_dependencies` for 10 roots whose closure spans the catalog (includes request validation of the catalog) |
| `filesystem_save_all_once` | `FilesystemSkillSource.save` of every Skill (atomic write with `fsync`), measured once |
| `filesystem_load_all` | `FilesystemSkillSource.load()` of every document |
| `discovery_index_once` | `RetrievalLoomDiscoveryProvider.index` (keyword, fuzzy and BM25), measured once |
| `discovery_top10` | One top-10 discovery query |
| `discovery_100_concurrent_queries` | 100 concurrent discovery queries |

Indexing and filesystem saves are measured once because they are one-time costs:
re-indexing an unchanged catalog ingests nothing. The filesystem catalog is written
to a temporary directory under `--workdir` (default `.benchmark_tmp`) and removed
afterwards.

## Reference run

Windows dev machine, Python 3.14, default arguments (`--size 10000 --warmup 1
--iterations 5`). Synthetic local measurements, not production guarantees:

```json
{
  "python": "3.14.4",
  "platform": "win32",
  "catalog_size": 10000,
  "warmup": 1,
  "results": {
    "construct_skills": {
      "iterations": 5,
      "median_ms": 303.838,
      "p95_ms": 315.854
    },
    "registry_put_all": {
      "iterations": 5,
      "median_ms": 38.544,
      "p95_ms": 113.263
    },
    "registry_get_each": {
      "iterations": 5,
      "median_ms": 3.078,
      "p95_ms": 3.354
    },
    "registry_all": {
      "iterations": 5,
      "median_ms": 2.945,
      "p95_ms": 3.496
    },
    "registry_100_concurrent_gets": {
      "iterations": 5,
      "median_ms": 0.255,
      "p95_ms": 0.475
    },
    "resolve_dependencies_10_roots": {
      "iterations": 5,
      "median_ms": 1015.642,
      "p95_ms": 1321.291
    },
    "filesystem_save_all_once": {
      "iterations": 1,
      "median_ms": 68081.35,
      "p95_ms": 68081.35
    },
    "filesystem_load_all": {
      "iterations": 5,
      "median_ms": 3286.808,
      "p95_ms": 3435.886
    },
    "discovery_index_once": {
      "iterations": 1,
      "median_ms": 17622.728,
      "p95_ms": 17622.728
    },
    "discovery_top10": {
      "iterations": 5,
      "median_ms": 30.388,
      "p95_ms": 35.847
    },
    "discovery_100_concurrent_queries": {
      "iterations": 5,
      "median_ms": 3523.314,
      "p95_ms": 4567.925
    }
  }
}
```

Filesystem saves are dominated by `fsync` per document; bulk imports should be
done once, not per request. Discovery indexing is a startup cost. Retrieval and
resolution are CPU-bound; asyncio concurrency is not CPU parallelism, so 100
concurrent queries take roughly 100 times one query.

`tests/benchmarks` is a smoke test: it checks exact retrieval from an indexed
catalog and runs the script on a tiny catalog, without timing assertions.
Benchmark on representative data.
