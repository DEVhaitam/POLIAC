# poliac — architecture & implementation notes

Internal reference: what each piece of the codebase does and why it's built this way. Not the
project's front door — see `README.md` for that. The original design brief is
[`SPEC.md`](SPEC.md); this file is the "what actually got built and why" companion to it, and
[`USAGE.md`](USAGE.md) is the full CLI/LSP/config reference.

---

## 1. The idea

```
main.tf        (the IaC artifact)      ┐
analysis.csv   (production metrics)    ├──▶ context builder ──▶ LLM ──▶ validator ──▶ LSP
contract.md    (your stated intent)    ┘                                     │
                                                                    diagnostics / hover /
                                                                       code actions
```

Three inputs, one model call, one validation pass. See [`fig/approach.png`](fig/approach.png)
for the fuller picture this grew out of (system metrics + application golden signals feeding a
model that reasons about compute/storage/network/database/functions together).

**There is no rule engine.** poliac never encodes "if cpu > 90%, recommend more vcpu." The
model is handed the metrics, the parsed Terraform, and your contract, and it decides what (if
anything) to recommend and why. Encoding thresholds ourselves would just be a worse, less
adaptable version of what the model already does.

**What we *do* build is a validator.** An LLM asked to reason over a CSV and a config file will
occasionally cite a number that isn't there, or point at an attribute that doesn't exist. Before
anything reaches you, every recommendation is checked against the real parsed Terraform and the
real CSV cells — not interpreted, just checked for existence and exact match. This is the actual
point of the project, more than the prompt engineering: **an LLM-driven linter is only as
trustworthy as its ability to prove it isn't making things up.**

### The three inputs, briefly

| Input | What it is | Required? |
|---|---|---|
| Terraform file(s) | The IaC being analysed | yes |
| Metrics CSV | Aggregated production/runtime data (not raw time series) | yes |
| Contract | Plain-text/Markdown statement of your goal for the change (e.g. "reduce cost, keep p95 latency under 300ms") | **yes** |

The contract isn't optional. Without it, "here's a change the metrics could support" and "here's
the change you actually asked for" are different questions, and only the second one is useful.
It's also deliberately *not* trusted blindly: metrics are observed fact, the contract is stated
intent, and the user stating it can be wrong about what the system can actually sustain. The
model is instructed to surface that tension explicitly rather than silently picking a side —
see [§4.6](#46-the-llm-call) and [§4.7](#47-the-validator-the-anti-hallucination-layer).

---

## 2. Repository layout

```
poliac/
├── SPEC.md                        # the design brief -- read this for the "why", this file for the "what"
├── pyproject.toml                 # deps: pygls, pydantic, pyyaml, tree-sitter(-hcl);
│                                  #   gemini/anthropic/openai/deepseek as extras
├── src/poliac/
│   ├── __main__.py / cli.py       # CLI entry point: --version, --stdio, inspect, analyse
│   ├── config.py                  # .poliac.yaml loading
│   ├── terraform/
│   │   ├── model.py               #   Resource, Attribute, SourceRange (pydantic)
│   │   └── parser.py              #   tree-sitter-hcl -- byte-accurate ranges, is_literal detection
│   ├── metrics/
│   │   └── table.py               #   MetricsTable: raw CSV cells + the row/byte size guard
│   ├── providers/
│   │   ├── registry.py            #   loads provider vocab (yaml) + catalogs (csv)
│   │   ├── libvirt.yaml           #   single-file legacy layout: vcpu/memory: type, unit, min
│   │   └── aws/                   #   split layout: resources/ and catalogs/ are separate dirs
│   │       ├── resources/              #   one <resource_type>.yaml per resource (11 total)
│   │       │   ├── aws_instance.yaml       #   instance_type: enum against a catalog
│   │       │   ├── aws_db_instance.yaml
│   │       │   └── ... (13 resources total, see §3.4 for the full list)
│   │       └── catalogs/               #   the CSVs those YAML files' `catalog:`/combo fields point at
│   │           ├── aws_instances.csv       #   every current-gen EC2 instance type, scraped
│   │           └── ... (11 catalog CSVs total, all scraped -- see `scripts/scrape_*.py`)
│   ├── llm/
│   │   ├── context.py             #   assembles the prompt: terraform + inventory + CSV + contract + vocab
│   │   ├── schema.py              #   AdvisorResult / Recommendation / Citation (what the model must return)
│   │   └── client.py              #   provider-agnostic LlmClient; GeminiClient implemented
│   ├── validate.py                #   V1-V8 anti-hallucination checks, retry policy, rejected.jsonl logging
│   └── server.py                  #   pygls LSP server: diagnostics, hover, code actions, codeLens, commands
├── examples/libvirt/              # real-deployment example workspaces, one per config (see §4)
│   ├── 2cpu-4gb/                       #   CPU-saturated, latency-bound
│   │   ├── main.tf                        #   libvirt_domain, vcpu=2, memory=4096 (literal, so code actions work)
│   │   ├── analysis.csv                   #   aggregated real load-test data (see §4)
│   │   ├── specification.md               #   "prioritise latency, cost is secondary"
│   │   ├── specification-cost-cutting.md  #   a contract that creates real tension with the data
│   │   └── .poliac.yaml                    #   provider: gemini, model: gemini-3.6-flash
│   └── 8cpu-4gb/                       #   same deployment, over-provisioned -- same file shape
├── scripts/
│   ├── aggregate_run.py           # turns a raw <config>/<run>/ load-test folder into analysis.csv
│   └── lsp_smoke_test.py          # manual LSP initialize smoke test (no pytest, no subprocess magic)
├── tests/                         # 68 tests, see §9 -- no API key needed
├── terraform/                     # the *real* deployment this PoC's data comes from (uses variables, not literals)
├── ops data/                       # curated raw run per config, source for the example CSVs (see §4)
├── results/                       # full raw Locust + system-sampler sweep, many runs per config
└── fig/approach.png               # the original whiteboard diagram this design grew from
```

---

## 3. How each stage works

### 3.1 Terraform parsing (`terraform/parser.py`)

Uses **tree-sitter + tree-sitter-hcl**, not `python-hcl2`, because `python-hcl2` discards
source positions and we need byte-accurate ranges for two reasons: LSP diagnostics need to
point at exact code locations, and the validator needs to check the model's claimed
`current_value` against what's actually written.

The parser walks the syntax tree for top-level `resource "type" "name" { ... }` blocks and
extracts their **direct** attributes only — not attributes inside nested blocks like `cpu {}`
or `disk {}`, since nothing currently in scope (`vcpu`, `memory`, `instance_type`) lives inside
one. For each attribute it records:

- `raw_value` — the source text exactly as written (`"2"`, `"\"t3.large\""`, `"var.cpu"`)
- `is_literal` — `False` for anything that isn't a plain literal (`var.x`, expressions,
  function calls, string interpolation). A recommendation targeting a non-literal attribute is
  still shown (as advice), but gets no "Apply" code action — you can't safely rewrite `var.vcpu`
  to `4` without changing what the code means.
- `name_range` / `value_range` — 0-based LSP-convention source ranges

### 3.2 Metrics (`metrics/table.py`)

The CSV is parsed into raw strings — **no coercion, no interpretation**. It's already an
analysis; its semantics are the model's problem, not ours. The one thing we do enforce is a
size guard (default 300 rows / 100KB): if it's exceeded, poliac fails loudly rather than
silently truncating or summarising. A recommendation based on a hidden subset of the evidence
is worse than no recommendation.

### 3.3 Contract

Just a text file, read verbatim, no parsing. How contracts get authored or generated is
explicitly out of scope for this iteration — for now it's whatever plain-language goal you
write down.

### 3.4 Provider vocabulary (`providers/`)

The closed set of values/types the model is allowed to propose, per resource type:

```yaml
# providers/libvirt.yaml -- single-file legacy layout (one resource, not worth splitting)
resources:
  libvirt_domain:
    attributes:
      vcpu:   {type: integer, unit: cores, min: 1}
      memory: {type: integer, unit: MiB,   min: 256}
```

```yaml
# providers/aws/resources/aws_instance.yaml -- split layout: filename == resource type, no
# provider:/resources: wrapper needed since both are already implied by the path. `catalog:`
# resolves against the sibling providers/aws/catalogs/ directory, not this file's own directory.
attributes:
  instance_type: {type: enum, catalog: aws_instances.csv, key: instance_type}
```

For `aws_instance.instance_type` — the single highest hallucination risk in the whole system,
since models will happily invent plausible-sounding instance types — the vocabulary is a catalog
CSV of real instance types with their vCPU/memory, so the model reasons about the change instead
of pattern-matching on the name. AWS is wired up as `providers/aws/` (13 resources — EC2, RDS
instance/cluster, EBS, Aurora Serverless, ElastiCache, Redshift, MemoryDB, OpenSearch, FSx
Windows, ECS Fargate, S3 — backed by 11 catalog CSVs, every one scraped from AWS's own
documentation rather than hand-maintained, see `scripts/scrape_*.py`) with a demonstration
workspace (`examples/aws-platform/`, hand-crafted metrics, not measured) exercising 9 of them at
once — but there's still no *real* AWS deployment behind any example; the project's only real
deployment data is libvirt.

Adding a new attribute to an existing resource is a one-line YAML edit; adding a new resource is
a new `resources/<resource_type>.yaml` file (plus optionally a `catalogs/<name>.csv`) — no code
changes either way. `providers/registry.py::load_provider` tries the split layout
(`providers/<name>/resources/*.yaml` + `providers/<name>/catalogs/*.csv`, one YAML file per
resource, catalogs in a separate sibling directory) first and falls back to the single-file
layout (`providers/<name>.yaml`, a top-level `resources:` map, catalogs alongside it) if no
`resources/` directory exists — `aws` uses the former, `libvirt` (one resource) has no reason to
split, so it still uses the latter.

**Which vocab packs get loaded is auto-detected, not configured.** The parser already derives
each resource's provider from its type prefix (`aws_instance` → `aws`, `libvirt_domain` →
`libvirt` — `terraform/parser.py`), so `load_providers_for_resources` (`providers/registry.py`)
just loads whatever vocab exists (directory or single file, see above) for the providers actually
present in your `.tf` file(s). There's nothing to declare in `.poliac.yaml`. A resource type with
no vocab file
at all (out of scope for this PoC — `aws_security_group`, `random_id`, ...) doesn't fail the
run: its recommendations still get every fact-based check (V1–V5, V7, V8), just not V6 (there's
nothing to check a value against), and the missing provider name is surfaced as a one-line
notice (stderr in the CLI, `showMessage` in the LSP) so it's never silent. Broader reasoning
about an out-of-scope resource ("the real fix here is adding an autoscaling group, not resizing
the instance") isn't a structured `Recommendation` at all — the schema requires an existing
`resource_address`/`attribute` (§3.7, V1/V2) — so that kind of observation belongs in, and is
always surfaced via, `overall_assessment` instead.

### 3.5 Context builder (`llm/context.py`)

Deterministic, unit-tested (golden-file snapshot in `tests/golden/context_libvirt.txt`), and
the part that decides exactly what the model can and cannot see. Assembles, in order:

1. Terraform source, verbatim, with line numbers
2. The parsed resource inventory as JSON (so the model has exact `address`/attribute strings)
3. The metrics CSV, with an explicit row index so cells are citable as `(row, column)`
4. The contract, labelled clearly as *intent*, not a citable data source
5. The provider vocabulary (allowed types/catalogs) — narrowed by
   `providers.registry.select_present_resources` to only the resource *types* actually present in
   the parsed `.tf` file(s), not everything the loaded provider knows about. `build_context` calls
   this itself, right before rendering, so no caller can forget to. This matters more now that
   `aws` covers 13 resources (§3.4): a file with just an `aws_instance` in it shouldn't also get
   ElastiCache/Redshift/OpenSearch catalogs dumped into the prompt — `select_present_resources`
   is the one place that decides "supported *and* actually asked about" for a given run.

Nothing else. No thresholds, no worked examples of "good" recommendations, no injected domain
knowledge about what a given CPU percentage means. The model reasons; we only supply facts.

Task instructions (the "system prompt") are a separate constant, `TASK_INSTRUCTIONS`, kept out
of the data payload on purpose.

### 3.6 The LLM call (`llm/client.py`)

`LlmClient` is a two-method abstract interface (`complete`, `complete_with_correction`) so
switching models is a `.poliac.yaml` change (`llm.provider` / `llm.model`), not a code change —
in line with the original goal of comparing recommendations across Claude, Gemini, ChatGPT, and
DeepSeek. All four are implemented (`create_client` in `llm/client.py`):

| `llm.provider` | Client | Structured-output mechanism | API key env var |
|---|---|---|---|
| `gemini` | `GeminiClient` | `google-genai`'s `response_schema=AdvisorResult` mode | `GEMINI_API_KEY` |
| `anthropic` / `claude` | `AnthropicClient` | forced tool use — schema given as a tool, model is required to call it (`tool_choice`) | `ANTHROPIC_API_KEY` |
| `openai` / `chatgpt` | `OpenAiClient` | `beta.chat.completions.parse(response_format=AdvisorResult)` | `OPENAI_API_KEY` |
| `deepseek` | `DeepSeekClient` | plain JSON mode (`response_format={"type": "json_object"}`) — DeepSeek has no native schema mode, so the schema is stated in the system prompt and the response is parsed/validated by hand | `DEEPSEEK_API_KEY` |

DeepSeek's API is OpenAI-compatible, so `DeepSeekClient` reuses the `openai` SDK pointed at
`https://api.deepseek.com` rather than a separate package. Adding another provider means
implementing `LlmClient` and registering it in `create_client`.

The model is explicitly instructed (in `TASK_INSTRUCTIONS`): metrics are observed fact, the
contract is stated intent, and it must not silently favour the contract over what the data
shows — if there's a real tension, say so in `overall_assessment` rather than quietly picking a
side. In practice this produces genuinely useful results — see [§5](#5-the-example-workspace).

### 3.7 The validator, the anti-hallucination layer (`validate.py`)

The model's output must match this schema (`llm/schema.py`):

```python
class Citation(BaseModel):
    row: int; column: str; value: str        # must equal the cell, verbatim

class Recommendation(BaseModel):
    resource_address: str; attribute: str
    current_value: str; recommended_value: str
    action: Literal["increase","decrease","change","no_change"]
    confidence: Literal["low","medium","high"]
    rationale: str
    citations: list[Citation]                 # non-empty
```

Every recommendation is checked against the *actual* parsed Terraform and the *actual* CSV —
never against anything the model claims:

| # | Check | On failure |
|---|---|---|
| V1 | `resource_address` exists in the parsed resources | drop |
| V2 | `attribute` exists on that resource | drop |
| V3 | `current_value` matches the real `raw_value` (quote/whitespace-normalised) | drop |
| V4 | citations non-empty, and each `(row, column)` really exists in the CSV | drop |
| V5 | each citation's `value` equals the actual cell (whitespace/`%`-normalised) | drop |
| V6 | `recommended_value` satisfies the provider vocabulary (type, min/max/step, catalog membership) | drop |
| V7 | `recommended_value != current_value` unless `action == "no_change"` | drop |
| V8 | target attribute is a literal | keep, but `applicable=False` (no code action) |
| V9 | attributes declared together in a `combos` group (§3.4) resolve to a real catalog row *together* | drop |

V9 is structurally different from V1–V8: `Recommendation` only ever names one attribute, so a
paired constraint (Fargate's `cpu`/`memory` — only specific combinations are valid) can't be
checked per-recommendation. It runs once per resource address, after the per-recommendation pass,
computing the *effective* value of every combo attribute (this batch's recommended value where
one exists, else the resource's real current value from the parsed Terraform) and rejecting every
recommendation that touches a combo whose resulting tuple isn't a real catalog row — so a lone
`memory` change that doesn't pair with the resource's unchanged, current `cpu` is caught too, not
just the case where both are recommended together.

**Retry policy:** on any V1–V7 or V9 failure, poliac replays the conversation once — original
prompt, the model's first answer, and the specific validation errors — and asks for a correction.
If it's still wrong, the recommendation is dropped and logged (never silently discarded) to
`.poliac/rejected.jsonl` with its failure reason. For a prototype like this, that log is the
most interesting artifact there is: it's the empirical record of how often and how the model
goes off-piste, which matters more than a clean demo.

Diagnostic **ranges are always ours, never the model's** — computed by looking up
`resource_address → attribute → value_range` in our own parse, not from anything the model
volunteers.

### 3.8 The LSP surface (`server.py`)

Built on `pygls` 2.x. Analysis is **never automatic on keystroke** — each run is a slow, paid
API call.

| Trigger | Behaviour |
|---|---|
| `workspace/executeCommand` → `poliac.analyse` | the primary path — runs the full pipeline for one open document |
| `workspace/executeCommand` → `poliac.setMetricsFile` / `poliac.setContractFile` | override the configured metrics/contract path for this session |
| `textDocument/didSave` | re-runs analysis only if `analyse_on_save: true` (default `false`) |
| `textDocument/didChange` | drops only the recommendations whose value the edit touched (stale advice against edited code is misleading) and shifts the others' ranges, so applying one quick fix keeps the rest; does **not** re-run |

| Feature | Behaviour |
|---|---|
| `publishDiagnostics` | one `Information`-severity diagnostic per valid recommendation, at the attribute's real range |
| `hover` | full rationale, a table of citations, confidence, and the model name |
| `codeAction` | `Apply: vcpu = 4` quickfix — only when `applicable=True` |
| `codeLens` | recommendation count above each resource |
| progress | `window/workDoneProgress` while the API call is in flight |

`overall_assessment` is always surfaced via `window/showMessage`, including when there are zero
recommendations — "no change needed" is a valid, expected result, not a failure.

Scope note: the server currently analyses **one document per command invocation** (whichever
file the command targets), not the whole workspace. The example workspaces here are
single-file, so this hasn't needed to be more than that yet; extending to multi-file is
mechanical (parse every open `.tf` file instead of one).

---

## 4. The example workspaces (`examples/libvirt/`)

These are the fully working, real, end-to-end examples. They're built from actual data in this
repo, not synthetic fixtures — two self-contained workspaces, one per vCPU/RAM config, each with
its own `main.tf` / `analysis.csv` / `specification*.md` / `.poliac.yaml` (same convention as
`examples/aws-platform/`; `cd` into either one and run `poliac analyse main.tf`).

**The real deployment** (`terraform/`) is a `libvirt_domain` VM running a load-tested
application ("correctexam"), swept across vCPU/RAM configurations
(`{1cpu-4gb,2cpu-2gb,2cpu-4gb,2cpu-8gb,4cpu-4gb,8cpu-4gb}`), each run producing raw Locust
load-test output (per-endpoint `stats.csv`, time-series `stats_history.csv`) plus a
system-metrics sampler (`system.csv`: host CPU/RAM/disk/network, MySQL connection/query stats,
JVM heap) at ~15s intervals, at increasing concurrent-user steps (10 → 4000 users). `ops data/`
holds one curated run per config (the ones the shipped examples are built from); `results/` is
the full sweep — many repeated runs per config, from which `ops data/`'s runs were picked.

**`main.tf`** in each workspace mirrors that config's real deployment (`terraform/variables.tf`'s
`vcpu`/`memory`) but with the values written as literals instead of `var.*` references,
specifically so the code-action ("Apply") path has something to demo. The real deployment uses
variables (which would make every recommendation advice-only per V8) — that's a deliberate
divergence between the fixtures and the real repo, not an oversight.

**`analysis.csv`** in each workspace is *not* raw data — the SPEC forbids raw time series, and
just the `system.csv` files for one run already exceed the 300-row guard before you even add the
per-endpoint stats. Each is produced by `scripts/aggregate_run.py`, which turns one
`<config>/<run_id>/` folder into one row per concurrency step, with columns grouped by resource
dimension (`compute_*`, `network_*`, `storage_*`, `database_*`, `functions_*`) — plain
mean/max/p95 descriptive statistics over real observed samples, nothing invented. Columns that
were never actually collected in this dataset (`mysql_cpu_pct`, `back_mem_bytes`, ...) are
dropped entirely rather than shown as zero:

```
python3 scripts/aggregate_run.py "ops data/2cpu-4gb/20260706_011803" --out examples/libvirt/2cpu-4gb/analysis.csv
python3 scripts/aggregate_run.py "ops data/8cpu-4gb/20260706_063236" --out examples/libvirt/8cpu-4gb/analysis.csv
```

The two configs tell a genuinely CPU-bound story, and tell it in opposite directions:

- **`2cpu-4gb/`** — `compute_cpu_pct_max` climbs from ~13% (10 users) to ~99% (500+ users) in
  lockstep with `functions_p95_latency_ms` going from tens of ms to multiple seconds (65 → 11000
  at 2000 users) — while RAM usage never exceeds ~2.3GB of the 4GB budget. Under-provisioned for
  its own peak load.
- **`8cpu-4gb/`** — the same load curve barely troubles it: `compute_cpu_pct_max` doesn't cross
  50% until 1000 users, and `functions_p95_latency_ms` only starts climbing past 4000 users
  (still 11000ms there, but nothing else in the run gets close). Over-provisioned for anything
  short of that.

Both ship the same two contracts, exercising the "don't blindly follow the contract" instruction
from §3.6 in opposite directions depending which config they're pointed at:

- **`specification.md`** — "reduce latency, don't over-provision." Against `2cpu-4gb/`, live runs
  consistently recommend `vcpu: 2 → 4`, citing the CPU-saturation and latency cells; against
  `8cpu-4gb/` the honest answer is closer to "no change needed" or "you already have headroom."
- **`specification-cost-cutting.md`** — asks to cut cost. Against `8cpu-4gb/` this is *aligned*
  with the data (real, uncontested headroom to cut from). Against `2cpu-4gb/` it creates real
  tension with the CPU data: across repeated live runs, the model's behaviour varied (a useful
  finding in itself, given `temperature=0` is supposed to mean determinism) — sometimes it
  recommended cutting `memory` only and explicitly explained in `overall_assessment` why it left
  `vcpu` alone; other times it recommended cutting both `vcpu` and `memory` but explicitly
  flagged the peak-load risk in the assessment. Both are legitimate readings of "surface the
  conflict rather than silently picking a side" — it just didn't always pick the same side.

---

## 5. Configuration (`.poliac.yaml`)

```yaml
metrics:
  path: ./analysis.csv
  max_rows: 300
  max_bytes: 100000
contract:
  path: ./contract.md          # required -- no sensible default
llm:
  provider: gemini              # defaults to gemini
  model: gemini-3.6-flash       # defaults to gemini-3.6-flash
  temperature: 0
  max_retries: 1
  timeout_s: 60
analyse_on_save: false
```

`contract.path` has no built-in default — what you're trying to achieve is a user decision the
tool shouldn't silently assume, so `poliac analyse`/`poliac.analyse` fails with a clear error if
it's unset everywhere (`.poliac.yaml`, `--contract`). `llm.provider`/`llm.model` *do* default
(`gemini` / `gemini-3.6-flash`), since in practice this is the vendor used day-to-day; both are
still fully overridable via `.poliac.yaml` or `--llm-provider`/`--llm-model`. A missing
`.poliac.yaml` entirely just means "use defaults" (and, in the LSP path, you'll get a
`showMessage` naming what was assumed).

There's deliberately no `iac_providers`/`providers` key here (an earlier version of this file
had one, which read confusingly next to `llm.provider` — a different concept, the LLM vendor).
Which infrastructure vocab packs apply (`providers/libvirt.yaml`, `providers/aws/*.yaml`, §3.4) is
auto-detected from the `.tf` file(s) themselves, not declared in config.

The API key comes from an environment variable named after the provider (`GEMINI_API_KEY`,
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY` — see the table in §3.6). **Never put
it in `.poliac.yaml` or paste it into a chat/terminal that gets logged** — export it in your own
shell, or use a `.env` file (already gitignored here) loaded via `python-dotenv`.

---

## 6. Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,gemini]"          # + ,anthropic / ,openai / ,deepseek for the other vendors
```

**One environment quirk worth knowing:** in this setup, pip's editable-install `.pth` mechanism
doesn't reliably put `src/` on `sys.path` (unclear root cause -- `sys.path` just never picks up
the appended entry, reproduces even from a clean venv, `pytest`'s own
`[tool.pytest.ini_options] pythonpath = ["src"]` config sidesteps it fine but running `poliac`
directly doesn't). If `poliac` fails with `ModuleNotFoundError: No module named 'poliac'` even
though the venv is active, the `.pth` file isn't being read. The durable fix (already applied in
this checkout) is to skip `.pth` processing entirely and place a real symlink in `site-packages`
instead, since `site-packages/` itself is always reliably on `sys.path` regardless of whatever
is making `.pth` processing flaky here:

```bash
rm -f .venv/lib/python3.13/site-packages/__editable__.poliac-*.pth
ln -s "$(pwd)/src/poliac" .venv/lib/python3.13/site-packages/poliac
```

This has the same effect as an editable install (edits under `src/poliac/` are picked up
immediately, no reinstall needed) but doesn't depend on the part that's broken. It survives
future `pip install -e .` reruns (pip doesn't manage or remove a plain directory symlink the
way it manages its own `.pth` file) and needs no `PYTHONPATH` gymnastics, no matter which
directory you run `poliac` from.

Then, whenever you need the API key loaded (once per terminal session):

```bash
set -a; source /absolute/path/to/poliac/.env; set +a   # loads GEMINI_API_KEY
```

---

## 7. Usage

**Version / sanity check:**
```bash
poliac --version
```

**Parse Terraform + metrics only — no LLM call, no cost (M1):**
```bash
poliac inspect examples/libvirt/2cpu-4gb/main.tf --metrics-csv examples/libvirt/2cpu-4gb/analysis.csv
```
Prints the parsed resource inventory (with exact source ranges) and CSV dimensions.

**Build the prompt without calling the API — free, useful for iterating on the prompt:**
```bash
cd examples/libvirt/2cpu-4gb
poliac analyse main.tf --dry-run
```

**Run the real thing:**
```bash
cd examples/libvirt/2cpu-4gb
poliac analyse main.tf                                        # uses .poliac.yaml's specification.md + llm.provider/model
poliac analyse main.tf --contract specification-cost-cutting.md # the tension-testing contract
poliac analyse main.tf --llm-provider anthropic --llm-model claude-opus-4-8
poliac analyse main.tf --llm-provider openai --llm-model gpt-5
poliac analyse main.tf --llm-provider deepseek --llm-model deepseek-chat
```
`examples/libvirt/8cpu-4gb/` is the same two commands against the over-provisioned config (§4).
`--llm-provider`/`--llm-model` (and `--metrics-csv`/`--contract`) always override
`.poliac.yaml` for a single run; with nothing set anywhere, `llm.provider`/`llm.model` default
to `gemini`/`gemini-3.6-flash` (§5).
Prints only *validated* recommendations, each tagged `applicable: true/false`, plus
`overall_assessment`. Anything the model claimed that didn't check out against the real data is
silently dropped from this output and appended to `.poliac/rejected.jsonl` instead — check that
file if you want to see what got caught.

**As an LSP server (stdio):**
```bash
poliac --stdio
```
Point an editor at this (namespaced `poliac.*` / source `"poliac"` so it can run alongside
`terraform-ls`), or use the manual smoke-test script to see the protocol exchange without an
editor:
```bash
python3 scripts/lsp_smoke_test.py .
```
There's no packaged editor extension yet (that's the one remaining milestone, M5) — until then,
any LSP-capable client configured to launch `poliac --stdio` for `*.tf` files and call the
`poliac.analyse` command (with the open document's URI as its argument) will work.

---

## 8. Testing

```bash
pytest tests/ -v
```

68 tests, and **CI needs no API key** — every test that touches the LLM uses a stubbed/mocked
client (SPEC's own testing philosophy: the validator and context builder are pure and
API-free; the LLM client tests mock the transport; the CLI and LSP orchestration tests use a
fake client object). What's covered:

- **Parser** — exact-range assertions for literal ints/strings, `var.*` references, nested
  blocks (correctly excluded), syntax errors, multi-file parsing
- **MetricsTable** — well-formed CSV, over row/byte limits, duplicate headers, missing file
- **Provider registry** — vocab auto-detected from a mixed-resource `.tf` (known + out-of-scope
  provider in the same file), missing vocab surfaced without failing the call
- **Context builder** — a golden-file snapshot of the full assembled prompt, so prompt changes
  show up as diffs
- **LLM client** — mocked transport, including the multi-turn retry-with-correction call shape
- **Validator** — one table-driven case per check, V1 through V8
- **CLI (`analyse`)** — end-to-end with a stubbed client: confirms the retry-once policy,
  confirms still-invalid recommendations get dropped *and* logged, confirms retry is skipped
  when nothing failed
- **LSP server** — `hover`/`codeAction`/`codeLens` tested directly (they only read in-memory
  state, no transport needed); the analysis orchestration and `didChange`-drops-only-touched-diagnostics
  behaviour tested with a fake `ls` + stubbed client

Two real bugs were only caught by actually spawning the server and talking real LSP over
stdio to it (not by mocked unit tests) — worth knowing if you're extending the LSP surface:
`pygls`'s `ls.progress` is a plain `$/progress` notification sender, not the separate
`Progress` helper class it might look like from the library layout; and `executeCommand`
arguments are unpacked **positionally into named parameters**, not passed through as a list.

---

## 9. Status

| Milestone | What it proves | Status |
|---|---|---|
| M0 | package skeleton, config loading, LSP `initialize` responds | done |
| M1 | tree-sitter parser + `MetricsTable`, `poliac inspect` | done |
| M2 | context builder + structured LLM call, `poliac analyse` (raw output) | done |
| M3 | validator V1–V8, retry, rejection log — *"the milestone that proves the idea"* | done |
| M4 | full LSP surface: diagnostics, hover, code actions, codeLens, progress | done |
| M5 | editor extension (VS Code) + Neovim attach docs | done |

Everything through M4 is usable standalone via the CLI, and the LSP surface has been verified
against the real protocol (not just mocks) with a live Gemini call. M5's VS Code client
(`client-vscode/`) launches `poliac --stdio` and exposes the three commands; Neovim attach is
documented in `USAGE.md` §5.4 as an extension-free alternative. Packaging/marketplace
publishing (`vsce package`) is explicitly out of scope for this PoC.

---

## 10. Known limitations (things not to be surprised by)

- **Gemini, Claude, ChatGPT, and DeepSeek are all wired up.** A four-way comparison on the
  libvirt and AWS workspaces, with and without ops data, is in `llm-comparison/SUMMARY.md`. All
  four vendors' "with ops data" outputs pass the validator. Only Gemini has been run often
  enough to characterise its behaviour across runs (§5).
- **`examples/aws/`, `examples/aws-ebs/`, and `examples/aws-platform/` exist but without real
  deployment data.** The provider vocabulary and catalogs are real, functional, and scraped from
  AWS's own documentation (`providers/aws/*.yaml` + 11 catalog CSVs, §3.4), but none of these
  three workspaces' metrics come from a real AWS deployment — `examples/aws/analysis.csv` is a
  byte-for-byte reuse of the libvirt metrics CSV, and `examples/aws-platform/analysis.csv` is
  hand-crafted (see its own `README.md`) to exercise 9 of the newly-wired resources at once with one
  coherent growth story, not measured. None of the three have been run through the comparison
  harness.
- **Single-document LSP analysis.** A command run analyses the one file it targets, not every
  `.tf` file in the workspace.
- **`temperature=0` did not mean deterministic** in observed live runs (see §5) — worth keeping
  in mind if you're relying on repeatability; SPEC §12 has mitigation ideas (n-sample agreement,
  self-check pass) that haven't been needed/built yet.
- **No completion, formatting, or go-to-definition** — `poliac` is meant to run alongside
  `terraform-ls`, not replace it.
