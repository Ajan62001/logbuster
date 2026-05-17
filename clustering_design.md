# Log Agent — Clustering Layer Design

**Status:** Draft v0.1
**Scope:** The clustering layer — how parsed `Event` objects are grouped into `Template` clusters using Drain3. Includes integration shape, hyperparameters, masking rules, persistence, and the template catalog schema.
**Out of scope:** Drain3's internal algorithm (well-documented upstream), SQL DDL (storage layer's job), how clusters are *used* by downstream layers.
**Goal:** Lock the integration contract so the parser layer above and storage/analysis layers below have a stable interface.

---

## 1. What This Layer Does

The clustering layer is a thin adapter around [Drain3](https://github.com/logpai/Drain3), a fixed-depth tree-based online log template miner. Its responsibilities are narrow:

1. Consume the `Event` stream from the parser layer.
2. Assign every event a `template_id` (integer, stable within a run).
3. Maintain a `Template` catalog with metadata about each cluster.
4. Persist the Drain3 tree as procedural memory so future runs benefit.

That's all. No reasoning, no LLM, no semantics. Pure structural deduplication.

---

## 2. Design Principles

1. **Inline with parsing.** Clustering happens as events stream past, not as a separate pass. Memory stays bounded.
2. **One tree per tool.** Different tools have different log vocabularies; mixing them produces bad clusters. Each `tool` value gets its own Drain3 instance.
3. **Cluster on `body`, not on `raw_text`.** Severity prefixes, timestamps, and message IDs are extracted by the parser into structured fields. Feeding them back to Drain3 would let irrelevant variation fragment clusters.
4. **Mask volatile tokens before clustering.** Numbers, hex addresses, instance paths, and similar high-cardinality tokens are replaced with placeholders before Drain3 sees them. Without masking, `Net foo_123 has no driver` and `Net bar_456 has no driver` become different templates.
5. **Persist procedural memory.** Drain3's tree state is saved per-tool to `~/.logagent/drain3/<tool>.json` so re-runs are faster and templates stay stable across runs.
6. **The catalog is the product.** Downstream layers query the `Template` catalog far more than they query individual events. Get this right.

---

## 3. Integration Shape

The clustering layer is a generator transformer: it takes `Iterator[Event]` in, yields `Iterator[Event]` out, with `template_id` and `template_str` fields filled in. Pseudocode:

```python
class ClusteringLayer:
    def __init__(self, config: ClusteringConfig):
        self.config = config
        self.miners: dict[str, TemplateMiner] = {}  # one per tool
        self.catalog = TemplateCatalog()
    
    def process(self, events: Iterator[Event]) -> Iterator[Event]:
        for event in events:
            miner = self._get_or_create_miner(event.tool)
            masked_body = self._mask(event.body)
            result = miner.add_log_message(masked_body)
            
            template_id = self._stable_template_id(event.tool, result["cluster_id"])
            template_str = result["template_mined"]
            
            event.template_id = template_id
            event.template_str = template_str
            
            self.catalog.update(template_id, event)
            yield event
    
    def finalize(self):
        """Called when the event stream ends. Persists Drain3 trees + catalog."""
        for tool, miner in self.miners.items():
            miner.save_state()
        return self.catalog.snapshot()
```

### Key properties

- **Streaming.** No buffering beyond what Drain3 itself maintains internally.
- **Lazy miner creation.** A Drain3 instance for `tool="innovus"` isn't created until an Innovus event arrives.
- **Stable template IDs.** Drain3's internal cluster IDs are per-instance; we wrap them with a `(tool, cluster_id) → global_template_id` mapping so IDs are unique across tools and stable across runs (within a saved tree).
- **Catalog updated incrementally.** Each event updates running stats on its template — counts, line range, severity distribution, stage distribution.

---

## 4. The `Template` Catalog Schema

This is what every downstream layer actually queries. Treated as the layer's primary output.

```python
@dataclass
class Template:
    template_id: int                   # globally unique within a run
    tool: str                          # "innovus", "generic", ...
    template_str: str                  # the mined template, with <*> placeholders
    
    # Counts
    event_count: int
    first_line: int
    last_line: int
    
    # Distributions (small dicts, not full lists)
    severity_distribution: dict[str, int]   # {"ERROR": 45201, "WARN": 0, ...}
    stage_distribution: dict[str, int]      # {"routing": 45201, "cts": 0, ...}
    message_id_distribution: dict[str, int] # {"ENCSP-2034": 45201}
    
    # Time (if timestamps available)
    first_seen: datetime | None
    last_seen: datetime | None
    time_span_seconds: float | None
    
    # Drain3 internals
    drain3_cluster_id: int             # for tree lookup
    
    # Flags computed at finalize
    is_error_template: bool            # majority severity is ERROR/FATAL
    is_warning_template: bool          # majority severity is WARN
    is_high_volume: bool               # count > config.high_volume_threshold (default 1000)
    spans_multiple_stages: bool        # appears in >1 stage
    
    # Enrichment (filled later by Enrichment layer; not by this layer)
    enriched_severity: str | None = None
    enriched_category: str | None = None
    enriched_description: str | None = None
```

### Catalog invariants

- `template_id` is unique across all tools within a single run.
- `event_count == sum(severity_distribution.values()) == sum(stage_distribution.values())`.
- `first_line <= last_line` and `first_seen <= last_seen`.
- `template_str` contains at least one variable slot `<*>` only if the cluster had >1 member with variation; single-occurrence templates may have no slots.
- Distributions never have null keys; missing values are omitted, not stored as `None`.

The catalog is the boundary between the clustering layer and everything downstream. No other layer constructs `Template` objects.

---

## 5. Masking Rules

Pre-Drain3 token masking dramatically improves cluster quality. Without it, every numeric value, every net name, every coordinate creates spurious template fragmentation.

### 5.1 Generic masks (apply to all tools)

Applied in order to `event.body` before feeding to Drain3:

| Pattern | Replaced with | Example |
|---|---|---|
| Hex addresses (`0x[0-9a-fA-F]+`) | `<HEX>` | `0xdeadbeef` → `<HEX>` |
| Integers (standalone) | `<NUM>` | `45201` → `<NUM>` |
| Floats / decimals | `<NUM>` | `3.14`, `1e-9` → `<NUM>` |
| IP addresses | `<IP>` | `192.168.1.1` → `<IP>` |
| File paths (Unix) | `<PATH>` | `/home/user/proj/file.v` → `<PATH>` |
| Timestamps (common formats) | `<TS>` | `2024-01-15 10:23:45` → `<TS>` |
| Quoted strings (over a length threshold) | `<STR>` | `"some long quoted string"` → `<STR>` |
| UUIDs / long hex IDs | `<UUID>` | `a3f2-4b...` → `<UUID>` |

### 5.2 Innovus-specific masks

Added on top of generic masks when `tool == "innovus"`:

| Pattern | Replaced with | Example |
|---|---|---|
| Net names (heuristic: identifier with underscore + digits or bracket) | `<NET>` | `clk_div_2`, `data[31]` → `<NET>` |
| Instance paths (slash-separated identifiers) | `<INST>` | `top/cpu/alu/add_3` → `<INST>` |
| Coordinates (`(N.N, N.N)` patterns) | `<COORD>` | `(123.45, 678.90)` → `<COORD>` |
| Cell names (heuristic: caps + identifier patterns) | `<CELL>` | `INVX1_HVT` → `<CELL>` |
| Library cell references (`lib/cell` form) | `<LIBCELL>` | `tcbn05lp/INVX1` → `<LIBCELL>` |

### 5.3 Ordering

Masks are applied in order from **most specific to least specific**. This prevents the generic `<NUM>` mask from eating digits inside a coordinate or net name before the more specific mask gets a chance.

### 5.4 Mask configurability

Masks are defined as a list of `(pattern, replacement, scope)` tuples in config. Adding new masks does not require code changes:

```toml
[clustering.masks.generic]
hex = { pattern = '\b0x[0-9a-fA-F]+\b', replacement = '<HEX>' }
num = { pattern = '\b-?\d+(\.\d+)?\b', replacement = '<NUM>' }
# ...

[clustering.masks.innovus]
net = { pattern = '\b[a-zA-Z_]\w*(_\d+|\[\d+\])\b', replacement = '<NET>' }
inst = { pattern = '\b(\w+/)+\w+\b', replacement = '<INST>' }
# ...
```

### 5.5 What NOT to mask

- Severity tokens (already stripped by parser into `severity` field).
- Message IDs (already in `message_id` field).
- Common English words.
- Keywords that distinguish templates semantically (e.g., `driver`, `constraint`, `violation`).

If clustering is too aggressive (different real problems collapsed into one template), the fix is **less masking**, not more.

---

## 6. Drain3 Hyperparameters

Drain3's behavior is controlled by a small set of parameters. Defaults documented here; tunable per tool in config.

| Parameter | Default | Effect |
|---|---|---|
| `sim_th` (similarity threshold) | `0.5` | Higher = stricter clustering = more templates. Lower = looser = fewer templates. |
| `depth` | `5` | Depth of the parse tree. Higher = more discriminating, more memory. |
| `max_children` | `100` | Max branches per tree node. |
| `max_clusters` | `None` (unlimited) | Cap on total clusters per tool. `None` is fine for EDA logs. |
| `extra_delimiters` | `[]` | Extra characters to split tokens on. Default whitespace usually enough. |

### Tuning guidance

- If templates look **too fragmented** (many near-duplicate templates that should be one): lower `sim_th`, e.g., to `0.4`.
- If templates look **too coarse** (semantically different lines collapsed): raise `sim_th`, e.g., to `0.6`.
- Memory pressure during clustering: lower `depth` or `max_children`.
- Test quality by spot-checking: take a handful of templates with many events and verify the events really belong together.

### Per-tool override

```toml
[clustering.drain3.innovus]
sim_th = 0.5
depth = 5

[clustering.drain3.generic]
sim_th = 0.4   # looser, since generic parser produces noisier input
depth = 4
```

---

## 7. Persistence (Procedural Memory)

Drain3 supports state snapshots via its `FilePersistence` (or `RedisPersistence`) handlers. We use file persistence.

### 7.1 What's persisted

For each tool, the Drain3 tree state is saved to:

```
~/.logagent/drain3/<tool>.json
```

The file is binary-safe JSON (Drain3's own format). It contains the tree structure and the cluster ID → template mapping.

### 7.2 When persistence is loaded

On clustering layer startup, for each tool encountered:

1. Check if `~/.logagent/drain3/<tool>.json` exists and is recent (default: less than 30 days old).
2. If yes, load it. Future events update the existing tree.
3. If no, start fresh.

### 7.3 When persistence is saved

- After `finalize()` is called at end of parsing.
- Optionally on a periodic interval during long runs (every N events, default 100K) so a crash doesn't lose all progress.

### 7.4 Invalidation

Three ways the saved tree gets invalidated:

1. **Manual.** `logagent cache clear --tool innovus` deletes the saved tree.
2. **Age.** Files older than the age threshold (default 30 days) are ignored.
3. **Schema change.** If the masking rules change (detected via a hash of the mask config), the saved tree is discarded — it was clustered with different inputs.

### 7.5 Cross-run template stability

A subtle but important point: when the tree is loaded from disk, **existing templates keep their IDs**. New events either match existing templates (and reuse their IDs) or create new ones (with fresh IDs). This means:

- Template IDs are stable across runs **as long as the tree is preserved**.
- Reports comparing two runs can refer to "template T-447" meaningfully.
- A user can curate notes about specific template IDs in the knowledge base.

If the tree is invalidated, template IDs start over. Downstream code must not assume template IDs are universal — only stable within a tree's lifetime.

---

## 8. Handling the Generic Parser's Output

The generic fallback parser produces events with `tool == "generic"`. Clustering still works, with these adjustments:

- Uses the `drain3.generic` config block (looser `sim_th`).
- Applies only the generic masking rules (no tool-specific masks).
- Persistence works the same way (`~/.logagent/drain3/generic.json`), but with a caveat: the generic tree mixes templates from unknown formats, so cross-run stability is weaker. This is acceptable — the generic parser is fallback insurance, not the primary path.

---

## 9. Edge Cases & Failure Handling

| Case | Handling |
|---|---|
| Event with empty `body` | Skip clustering; set `template_id = None`. |
| Drain3 raises an exception | Log to audit, set `template_id = None`, continue. The pipeline does not crash. |
| Body is extremely long (>10K chars) | Truncate to first 10K chars before masking. Long bodies are usually data dumps that shouldn't drive clustering. |
| Persistence file is corrupt | Log warning, start with a fresh tree, do not crash. |
| Two tools produce events with identical bodies | Each goes to its own tree; each gets a different `template_id`. By design. |
| Re-running on the same log with a preserved tree | Existing template IDs are reused; counts in the catalog reflect *this run only*, not cumulative. |

---

## 10. Performance Targets

Drain3 in Python typically processes 50K-200K lines/sec depending on tree depth and template count. Targets for this layer:

- **Throughput:** ≥ 100K events/sec on the Innovus tool. Slower for generic is acceptable.
- **Memory:** ≤ 200 MB for tree state on a typical multi-GB log (~10K templates expected).
- **Persistence overhead:** save operation < 5 seconds for a typical tree.

Drain3 is the bottleneck of this layer in practice. Pure-Python alternatives (LogMine, IPLoM) are slower. A C++ Drain implementation exists but adds build complexity; revisit if throughput is insufficient.

---

## 11. Configuration Summary

All clustering knobs in one place:

```toml
[clustering]
high_volume_threshold = 1000     # for is_high_volume flag
truncate_body_chars = 10000      # cap on input length

[clustering.persistence]
path = "~/.logagent/drain3/"
max_age_days = 30
save_interval_events = 100000

[clustering.drain3.innovus]
sim_th = 0.5
depth = 5
max_children = 100

[clustering.drain3.generic]
sim_th = 0.4
depth = 4
max_children = 100

# Masks defined in a separate section (see §5.4)
```

---

## 12. Acceptance Criteria

The clustering layer is "done" for v1 when:

- [x] `Template` dataclass implemented and frozen.
- [x] `ClusteringLayer` consumes `Event` iterator, yields enriched `Event` iterator with `template_id` and `template_str` set.
- [x] One Drain3 instance per tool, lazily created.
- [x] All masks from §5.1 and §5.2 applied in correct order.
- [x] `Template` catalog updated incrementally with correct stats.
- [x] Persistence: tree saves on `finalize()`, loads on startup if recent.
- [x] All four invalidation paths from §7.4 work.
- [x] All edge cases in §9 have passing tests.
- [~] Throughput target met on a benchmark Innovus log. **Fallback miner ≈100K ev/s (meets target). Drain3 backend ≈60–65K ev/s on real Innovus logs** — within §10's stated "Drain3 50K–200K … is the bottleneck … revisit with C++ Drain if insufficient". The decisive fix was eliminating Drain3's per-cluster-change full-tree `jsonpickle` save (O(N²); the persistence handler is now attached only for explicit load/save, §7.3) — that alone took real-log throughput ~6K→60K ev/s.
- [x] Catalog invariants in §4 verified by tests.

> **Implementation note (§5/§9):** masks run as gated sequential subs (skip a rule whose necessary char/digit is absent) with backtracking-safe `path`/`inst` patterns; `<NUM>` runs last so it never eats coord/net digits. **(§9):** when Drain3 is absent, forced off, or its saved state is corrupt, a pure-stdlib `FallbackMiner` (same interface) takes over so the layer never hard-fails.

---

## 13. Open Questions

1. **Should we deduplicate identical events within the same template at storage time?** A template with 50K identical-body events takes up space; we could store one canonical event + a count. *Tentative:* no, store all events for retrieval fidelity. Revisit if storage is a problem.
2. **Should masking be visible in the stored template string?** Currently yes (template_str contains `<NET>`, `<NUM>`, etc.). Alternative: store both the masked and unmasked template. *Tentative:* masked only; downstream layers consume the masked version.
3. **Cross-tool template similarity?** Could be useful for "is this Innovus error similar to a known DC error?" *Tentative:* out of scope for v1.
