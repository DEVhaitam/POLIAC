# poliac — roadmap

Tracks what's next after the M0–M5 baseline in [`ARCHITECTURE.md`](ARCHITECTURE.md#9-status).
That baseline proves the idea end-to-end (parse → LLM → validate → LSP) for three resources:
`libvirt_domain`, `aws_instance`, `aws_db_instance`. Everything below is about widening what the
tool can reason about and what kinds of changes it can propose — in that order, one milestone at
a time. Do not start a milestone's later steps before its earlier steps are done, and do not pull
work forward from a later milestone.

Status legend: ✅ done · 🚧 in progress · ⬜ not started

---

## M6 — Performance-relevant resource/attribute coverage ✅

Today's provider vocab (`providers/aws.yaml`) covers exactly two AWS resources
(`aws_instance`, `aws_db_instance`) and one attribute each beyond the EBS block. The goal of M6
is to widen this to the resource types that actually drive performance, organised around four
components (matches the `compute_*` / `storage_*` / `network_*` / `database_*` grouping
`scripts/aggregate_run.py` already uses for metrics — the vocab should mirror that shape):

| Component | Starting resource set (extend as needed, not exhaustive) |
|---|---|
| Compute | `aws_instance`, `aws_autoscaling_group`, `aws_lambda_function`, `aws_ecs_service` / `aws_ecs_task_definition`, `aws_eks_node_group`, `aws_batch_compute_environment` |
| Storage | `aws_ebs_volume`, `aws_s3_bucket`, `aws_fsx_windows_file_system`, `aws_fsx_lustre_file_system` |
| Network | `aws_lb`, `aws_lb_target_group`, `aws_vpc`, `aws_subnet`, `aws_nat_gateway`, `aws_cloudfront_distribution`, `aws_globalaccelerator_accelerator` |
| Database | `aws_db_instance`, `aws_rds_cluster`, `aws_elasticache_cluster`/`replication_group`, `aws_memorydb_cluster`, `aws_opensearch_domain`, `aws_redshift_cluster`, `aws_dax_cluster`, `aws_dynamodb_table` |

`aws_eks_node_group`/`aws_batch_compute_environment` reuse the EC2 instance-type catalog (same
hardware, different resource); `aws_dynamodb_table` doesn't fit the instance-type-catalog shape
at all (capacity-unit-based, not instance-based) — none of the three are scraped yet, listed here
so they aren't lost.

Do these three steps **in order**, each landed and reviewed before the next starts:

### 6.1 — Catalog scraper ✅
A script (or small set of them) that automatically collects, per component, which
resources/attributes poliac can reason about and the real allowed/catalog values for them
(instance families, EBS IOPS/throughput ceilings, RDS instance classes, etc.) — replacing
today's hand-maintained `aws_instances.csv` / `ebs_volume_types.csv` / `rds_instance_classes.csv`.

**Source decision (evaluated, settled):**
- ~~AWS Price List Bulk API~~ — rejected. It's the one AWS source that's both official and
  needs no credentials, but a *single region's* EC2 pricing file is **481MB**
  (`AmazonEC2/.../us-east-1/index.json`), which is impractical for a script that's meant to be
  re-run to pick up refreshes. Not worth the engineering (streaming JSON parsing, caching a
  480MB+ file) for what it buys.
- **AWS documentation pages** (`docs.aws.amazon.com`) — adopted. AWS publishes exactly the
  numeric catalogs poliac needs as plain HTML `<table>`s on its own doc pages (confirmed
  against the live EBS volume types and EC2 instance types pages), fetchable with plain
  `requests` (no JS rendering) and parsed deterministically with `beautifulsoup4` — not via an
  LLM, since this data becomes the validator's ground truth (`ProviderVocab.allowed_catalog_values`,
  V6 in `validate.py`) and needs to be exactly right, not "plausibly summarized."
- **boto3 / AWS APIs** (`DescribeInstanceTypes`, `DescribeOrderableDBInstanceOptions`) — deferred,
  not dropped. No AWS credentials are available in the environment these scripts have been
  developed in so far, so the doc-scraping path was built first. `requests`/`beautifulsoup4` are
  a new `scraper` extra in `pyproject.toml` (`pip install -e ".[scraper]"`), not a runtime
  dependency of `poliac` itself.

**Landed — five scripts, all in `scripts/scrape_*.py`, all following the same pattern (fetch
with `requests`, parse deterministically with `beautifulsoup4`, fail loudly with no file written
on any structural surprise, `--out`/`--url` overridable):**

| Script | Writes | Resource(s) | Rows | Notes |
|---|---|---|---|---|
| `scrape_ebs_volume_types.py` | `ebs_volume_types.csv` | `aws_ebs_volume` | 7 | Verified byte-identical (values, not row order) to the hand-curated catalog it replaces |
| `scrape_ec2_instance_types.py` | `aws_instances.csv` | `aws_instance` | 1361 | Was 31 hand-picked t3/m5/c5/r5 types; now every current instance type across all 6 AWS category pages (general/compute/memory/storage optimized, accelerated, HPC), spot-checked against the old values (exact match) |
| `scrape_rds_instance_classes.py` | `rds_instance_classes.csv` | `aws_db_instance` | 386 | Was 14 hand-picked classes; now every class across 46 per-family tables on one AWS doc page. Found a real gap in the 6.1-planning notes above: RDS *does* have a compute-optimized family (`db.c6gd.*`) — the "RDS has no C-family" assumption was wrong, live data corrected it |
| `scrape_ecs_fargate_sizes.py` | `ecs_fargate_sizes.csv` (**new**) | `aws_ecs_task_definition` | 77 | Not a per-resource attribute catalog like the others — Fargate only accepts specific `(cpu, memory)` *pairs*, so this is one row per valid pair. `providers/registry.py` only supports single-column enum-against-catalog checks today, so wiring this into `aws.yaml`'s validation is a 6.2/6.3 question — this script only gets the data collected |
| `scrape_s3_storage_classes.py` | `s3_storage_classes.csv` (**new**) | `aws_s3_bucket` | 9 | Durability/availability %, AZ count, min storage duration, min billable object size — the performance/cost-shape facts that differ per S3 storage class |
| `scrape_aurora_serverless_capacity.py` | `aurora_serverless_v2_capacity.csv` (**new**) | `aws_rds_cluster` | 9 | Valid `serverlessv2_scaling_configuration.max_capacity` ceilings (1–256 ACU) with the default max-connections each implies, per engine (MySQL/PostgreSQL) — AWS actually allows any 0.5 ACU step, but only these ceilings have documented connection-limit behavior |
| `scrape_elasticache_node_types.py` | `elasticache_node_types.csv` (**new**) | `aws_elasticache_cluster` / `aws_elasticache_replication_group` | 94 | Not in the original component table — added because it's clearly performance-relevant (in-memory caching sits squarely in the database/latency pillar) and AWS publishes exactly the same kind of clean per-node-type table as EC2/RDS. One genuine data quirk found and handled: `cache.r5.12xlarge` has different documented baseline bandwidth (20 vs. 12 Gbps) depending on engine — logged as a warning, not silently resolved either way. The burstable T-family sub-table has a different column shape and isn't scraped yet (noted in the script, not silently dropped) |
| `scrape_redshift_node_types.py` | `redshift_node_types.csv` (**new**) | `aws_redshift_cluster` | 10 | `node_type` across the `rg`/`ra3`/`dc2` families — vCPU, RAM, and storage-per-node text (kept as AWS's own units, e.g. "1 TB" vs. "160 GB NVMe-SSD", since RA3's decoupled managed storage and DC2's fixed local NVMe aren't the same kind of quantity). AWS lists the same node type twice ("(single-node)"/"(multi-node)") for cluster-config reasons unrelated to the node's own specs — collapsed into one row, preferring the multi-node storage figures as the more general case |
| `scrape_fsx_windows_throughput.py` | `fsx_windows_throughput.csv` (**new**) | `aws_fsx_windows_file_system` | 11 | Same "valid value → implied specs" shape as the ECS Fargate catalog: `throughput_capacity` is the one thing you set, mapped to the network/memory specs AWS guarantees at each tier. The source table uses HTML `rowspan` on its "Network IOPS" column (one label spans several throughput rows) — handled with a small rowspan-aware grid reconstruction rather than let it silently shift columns |
| `scrape_memorydb_node_types.py` | `memorydb_node_types.csv` (**new**) | `aws_memorydb_cluster` | 20 | AWS's own table only publishes bandwidth, not memory, for MemoryDB nodes — `memory_gib` is cross-referenced from `aws_instances.csv` by stripping the `db.` prefix (MemoryDB nodes are the same underlying EC2 hardware). **Depends on `aws_instances.csv` already being scraped**; every node type resolved cleanly, zero skips |
| `scrape_opensearch_instance_types.py` | `opensearch_instance_types.csv` (**new**) | `aws_opensearch_domain` | 175 (of 232 listed) | Same EC2 cross-reference trick as MemoryDB, stripping a `.search` suffix instead of a `db.` prefix. The 57 unresolved names split into two genuine (not bugs) gaps: `or1`/`or2`/`om2`/`oi2` are OpenSearch-exclusive hardware with no EC2 equivalent at all, and `c4`/`m3`/`m4`/`r3`/`r4`/`i2` are legitimate previous-generation EC2 types outside our EC2 catalog (which only covers AWS's *current*-generation doc pages) — both logged as warnings, not silently dropped |

**Investigated, no catalog needed:** `aws_lambda_function`'s `memory_size` (128–10,240 MB, 1-MB
steps), `ephemeral_storage` (512–10,240 MB, 1-MB steps), and `timeout` (900s baseline) aren't
enum-against-catalog values at all — they're plain bounded integers, same shape as
`libvirt_domain`'s `vcpu`/`memory` in `providers/libvirt.yaml` (`type: integer, min, max`). No
scraper needed for these; they're a straight `aws.yaml` entry once 6.2 exists. (Source:
`docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html`, "Function memory allocation" /
"Function timeout" / "/tmp directory storage" rows — worth a spot-check before wiring in, since
this is prose AWS could reword, not a stable table.)

**Not yet investigated / no clean source found:**
- `aws_autoscaling_group` — likely another "plain bounded integer" case (`min_size`/`max_size`/
  `desired_capacity`), not a catalog; not confirmed.
- **Network — confirmed dead end, not just "not investigated" anymore.** Checked four more
  sources specifically looking for per-resource network performance tables:
  `vpc/latest/userguide/amazon-vpc-limits.html` (11 tables, all account-level quotas — VPCs per
  region, security groups per region, etc., not per-resource throughput),
  `elasticloadbalancing/latest/network/load-balancer-limits.html` (4 tables, same
  quota-not-performance shape), and the ALB quota/comparison doc URLs, both of which just
  redirect to prose landing pages with no table at all. **Every network doc checked so far is
  either an account quota table or unstructured prose** — genuinely different from how
  compute/storage/database publish their numbers, not a page-selection miss. Don't re-attempt
  "find the table and parse it" here without a new lead on where AWS actually tabulates
  NAT Gateway bandwidth / ALB vs. NLB throughput, if anywhere.
- `aws_efs_file_system` (storage) — `efs/latest/ug/performance.html` has 2 tables, but they're
  multi-row-spanning, tiered-by-file-system-size, formula-like ("drive up to N MiBps per GiB,
  bursting to M for X minutes/day") rather than a flat lookup table — high parsing risk for
  brittle payoff. Deprioritized, not ruled out; would need a bespoke (not reusable) parser.
- `aws_fsx_lustre_file_system` (storage) — same shape problem as EFS. `LustreGuide/performance.html`
  (3 tables: metadata IOPS multipliers, per-storage-tier included IOPS, max throughput per client
  network interface) and `managing-throughput-capacity.html` (0 tables) don't give a flat
  `per_unit_storage_throughput` enum the way FSx *Windows* did — deprioritized alongside EFS,
  not ruled out.
- `aws_dax_cluster` (DynamoDB Accelerator) — no dedicated node-type table found;
  `DAX.concepts.nodes.html` and `DAX.cluster-management.html` redirect/have zero tables. DAX node
  types are also EC2-hardware-based (`dax.r4.large`-style names), so if a plain list of valid
  node type names turns up somewhere, this would cross-reference against `aws_instances.csv` the
  same way MemoryDB/OpenSearch do — just haven't found that list yet.
- `aws_dynamodb_table` — doesn't fit the instance-type-catalog shape at all (on-demand vs.
  provisioned `read_capacity`/`write_capacity` are request-based, not a resource size you pick
  from a table). Would need its own modeling approach, not a scraper; not investigated further.

**Pricing (evaluated, deferred, not dropped):** a natural extension once performance catalogs
exist is a `price` column (with unit — per hour, per GB-month, per request, ...) so the model can
reason about cost alongside performance. Checked whether AWS's public pricing pages
(`aws.amazon.com/ec2/pricing/on-demand/`, `.../ebs/pricing/`, `.../s3/pricing/`,
`.../fargate/pricing/`) are scrapable the same way as the doc pages above — **they aren't**.
Their HTML ships price cells as unresolved template tokens (e.g.
`{priceOf!ec2/ebs!Storage!General!Purpose!gp3!GB!Mo}`); the real numbers are filled in
client-side by JavaScript calling an internal, undocumented endpoint
(`csml-plc-prod.us-west-2.api.aws`) — invisible to a plain `requests` fetch, and not something to
build against even if reverse-engineered (unofficial, undocumented, could change without notice).
The two real sources are the AWS Price List Bulk API (official, no credentials, but the same
~480MB-per-region file rejected earlier for specs — here it'd need streaming JSON parsing to
keep memory bounded, and still costs a real download every refresh) or the AWS Pricing Query API
via boto3 (small/precise per call, needs AWS credentials this environment doesn't have). Decision:
skip pricing for this milestone: keep scope to the performance-only catalogs above. Revisit when
either AWS credentials become available (Pricing Query API is the better fit then) or the bulk
API's cost is worth paying for.

### 6.2 — Split `providers/aws.yaml` into multiple files ✅
Landed, in two passes:

**Pass 1 — one YAML file per resource type.** `providers/aws/<resource_type>.yaml`, filename ==
resource type, content is the bare `attributes: {...}` shape directly (no `provider:`/`resources:`
wrapper — both are already implied by the filename). This is *not* a Terraform concept being
dropped: the old `resources:` key was only ever a file-format wrapper needed because one YAML
file held multiple resource types keyed by name — with one file per resource, that key would be
pure redundant boilerplate (`resources: {aws_instance: {...}}` inside a file already named
`aws_instance.yaml`). `ProviderVocab.resources` (the Python-side dict every resource still lands
in) is populated identically either way — verified directly (`load_provider("aws")` returns all
11 resource types correctly) and end-to-end (`examples/aws-ebs`, which exercises `aws_instance`
*and* `aws_db_instance` together, still inspects/parses/dry-runs cleanly, see below).

**Pass 2 — split resource definitions from catalog data.** `providers/aws/resources/*.yaml` and
`providers/aws/catalogs/*.csv` are now separate sibling directories, not one flat folder — a YAML
file's `catalog: aws_instances.csv` field resolves against `catalogs/`, not its own directory.
`registry.py::load_provider` tries this split layout first (`<name>/resources/` +
`<name>/catalogs/`) and falls back to the single-file legacy layout (`<name>.yaml`, top-level
`resources:` map, catalog CSVs alongside it) if no `resources/` directory exists — `libvirt` (one
resource) was left on the legacy layout since splitting it has no payoff; only `aws` moved. Every
`scripts/scrape_*.py` default `--out`/`--ec2-catalog` path updated to match
(`providers/aws/catalogs/...`).

**Regression found and fixed along the way, not introduced by this split but made much worse by
it:** the context builder dumped *every* resource type the loaded provider vocab knew about into
the prompt, not just the ones in the current `.tf` file — harmless when `aws` had 2 resources, but
with 11, an `aws_instance`-only file was pulling in the full ElastiCache/Redshift/OpenSearch/etc.
catalogs (unrelated, some hundreds of rows each) on every single run.

Fixed as its own explicit, named, tested step rather than an inline filter:
`providers.registry.select_present_resources(provider_vocab, resources)` trims each loaded
`ProviderVocab` down to only the resource types actually parsed, dropping a provider entirely if
none of its resources are present. `llm/context.py::build_context` calls it itself, immediately
before rendering the vocabulary section, so no caller (`cli.py`, `server.py`) has to remember to —
`_render_provider_vocabulary` just prints whatever it's handed and no longer needs to know
anything about "present vs. supported." Three new tests in `tests/test_provider_registry.py`
cover the trim, the drop-when-nothing-present case, and the empty-resources case.

Verified via `examples/aws-ebs --dry-run`: the assembled prompt now lists exactly `aws_instance`
and `aws_db_instance`, not all 11. No golden-file update needed (`tests/golden/context_libvirt.txt`
only ever exercised one resource type to begin with, so the trim is a no-op for it) — full suite
still passes (71 tests now) with only the one pre-existing unrelated failure
(`test_context_builder_snapshot`, missing `examples/libvirt/contract.md`).

11 resources wired up (using catalogs already landed in 6.1 — this is where "collect the data"
turned into "resources the model can actually reason about"): `aws_instance`, `aws_db_instance`,
`aws_ebs_volume` (new — standalone volumes, not just the nested block under `aws_instance`),
`aws_rds_cluster_instance` (new — `instance_class`, reusing `rds_instance_classes.csv`),
`aws_elasticache_cluster` + `aws_elasticache_replication_group` (new, same `node_type` catalog),
`aws_redshift_cluster`, `aws_fsx_windows_file_system`, `aws_memorydb_cluster`,
`aws_opensearch_domain` (new, `cluster_config.instance_type` — the nested-block dot-path the
parser already flattens), `aws_s3_object` (new — `storage_class` genuinely lives on
`aws_s3_object`/lifecycle configs in the current AWS provider, not on `aws_s3_bucket` itself).

**Deliberately not wired, and why (a real finding, not an oversight):**
- `aws_ecs_task_definition` (`ecs_fargate_sizes.csv`) — Fargate's `cpu`/`memory` is a *paired*
  constraint (only specific combinations are valid), and `AttributeSpec` only supports checking
  one attribute against one catalog column. Wiring `cpu` and `memory` as two independent
  single-column enums would silently accept invalid pairs — worse than not validating at all,
  given this project's whole premise is not showing a recommendation that only *looks* checked.
- `aws_rds_cluster` (`serverlessv2_scaling_configuration.max_capacity`,
  `aurora_serverless_v2_capacity.csv`) — AWS allows any 0.5 ACU step, not just the ceilings in
  the catalog (documented in the scraper's own docstring); `AttributeSpec.type` also has no
  float/number variant, only `integer`. An `enum` here would wrongly reject legitimate values
  like `2` or `6`.

Both are real, not incidental — see 6.3 below, they're exactly the kind of case a schema redesign
needs to solve before this data can be used safely.

**New example workspace: `examples/aws-platform/`.** Exercises all 9 newly-wired resources in
one file (one resource per catalog: EC2, EBS, Aurora instance, ElastiCache, Redshift, OpenSearch,
MemoryDB, S3, FSx Windows) with hand-crafted metrics telling one coherent story (8x user growth,
zero infra change) — each column escalates toward that resource's real catalog-derived ceiling
(e.g. gp2's IOPS ceiling, a burstable node type's CPU credit exhaustion, MemoryDB's documented
baseline bandwidth). One resource (`aws_s3_object`, stuck on `GLACIER` despite climbing restore
frequency) is deliberately a "wrong value" story rather than a "too small" one, so the example
doesn't read as one-note. Data is explicitly synthetic, documented as such in the workspace's own
`README.md` (same honesty norm as `examples/aws`). Verified: all 9 resources parse with every
tracked attribute literal (so code actions work), and `poliac analyse --dry-run`'s prompt lists
exactly those 9 resource types via `select_present_resources` — not all 11 `aws` supports.

### 6.3 — Redesign the catalog CSV schema ✅
Scope narrowed from "decide on more CSV columns" to the two concrete blockers 6.2 actually hit —
extending CSV columns further (network bandwidth, EBS-optimized baseline throughput, burstable-
credit behavior, multi-AZ characteristics) is deferred, not done; nothing was currently blocked
on it, unlike the two gaps below.

**`AttributeSpec` gained a `number` type** (`providers/registry.py`) — `min`/`max`/`step`
(`int | float`, not just `int`, so an existing `min: 8` on an `integer` attribute still renders
as `8` in the prompt, not `8.0`) instead of a closed `enum`+`catalog`. Wired up:
`providers/aws/resources/aws_rds_cluster.yaml` —
`serverlessv2_scaling_configuration.max_capacity: {type: number, unit: ACU, min: 0.5, max: 256,
step: 0.5}`. `validate.py`'s V6 now checks numbers against min/max/step (with float-noise
tolerance on the step check).

**`ResourceVocab` gained a `combos` list** (`ComboSpec`: `attributes`, `catalog`, `keys`) for
attributes only valid *together* — Fargate's `cpu`/`memory`. This needed more than a schema
field: `Recommendation` only ever names one attribute, so checking a pair can't happen inside the
existing per-recommendation V1–V8 loop. Landed as **V9**, a new pass in `validate.py` that runs
once per resource address after the per-recommendation checks: for each declared combo, it
computes the *effective* value of every combo attribute (this batch's recommended value if one
targets it, else the resource's real current value from the parsed Terraform) and rejects every
recommendation touching that combo if the resulting tuple isn't a real catalog row — so a lone
`memory` recommendation that doesn't pair with the resource's *unrecommended, current* `cpu` is
correctly caught, not just the case where both are changed together. Wired up:
`providers/aws/resources/aws_ecs_task_definition.yaml` (`attributes: {}`, one combo entry against
`ecs_fargate_sizes.csv`).

Found and fixed one real bug while wiring the combo in: `_load_catalogs` only scanned
`ResourceVocab.attributes` for `catalog:` references, so a combo-only catalog (referenced solely
via `ComboSpec.catalog`, never via any `AttributeSpec.catalog`) silently never got loaded —
`aws_ecs_task_definition`'s combo rendered as an empty list in the prompt until this was fixed
alongside the schema change. A regression test now guards it directly
(`test_combo_catalog_is_loaded_even_though_no_attribute_references_it`).

`llm/context.py`'s vocabulary renderer updated to match: `number` attributes show
`min`/`max`/`step`; combos render grouped by the first attribute (e.g. "cpu=512: memory in
[1024, 2048, 3072, 4096]") rather than a flat list of all 77 valid pairs, mirroring how AWS's own
docs present it. `TASK_INSTRUCTIONS` gained one line telling the model combo-listed attributes
must be proposed together, not independently.

14 new tests (`tests/test_validate.py`, `tests/test_provider_registry.py`) cover: valid/invalid
step, below-min, above-max, non-numeric (V6/number); a lone change that does/doesn't pair with
the current value, both attributes changed together into a real/fake pair — including that a fake
pair rejects *both* sides, not just one (V9); the `aws` provider's real files parse with correct
bounds/combo shape; and the combo-catalog-loading regression above. Full suite: 83 passed, same
one pre-existing unrelated failure as always (`test_context_builder_snapshot`).

**M6 is now done end to end**: 13 AWS resources wired (up from 11 — `aws_rds_cluster` and
`aws_ecs_task_definition` joined once they had a schema that could validate them correctly), all
backed by scraped catalogs, all reachable only for the resource types actually present in a given
`.tf` file (`select_present_resources`). One loose end worth naming rather than losing: the
`number` type only needed `min`/`max`/`step` to validate ACUs correctly, so
`aurora_serverless_v2_capacity.csv` (its per-ACU connection-limit data, landed in 6.1) still isn't
read by anything — it's real, scraped, correct data sitting unused on disk, not wrong data. Would
need its own attribute (e.g. surfacing the connection-limit implication of a given ACU choice) to
put to use; not pursued now since nothing was blocked on it.

---

## M7 — New operation types ⬜ (not started — next)

Today poliac only supports one kind of change: modifying an existing resource's attribute value
(e.g. `instance_type`, `volume_type`). M7 extends the set of operations the model (and the
validator) can reason about and propose:

- **Resource Set change** — add or remove a whole resource, justified by the ops data (e.g.
  "add a read replica," "remove an idle NAT gateway").
- **Architectural change** — add/remove a dependency between resources, introduce a new
  component not currently in the Terraform (e.g. a load balancer in front of an instance),
  restructure an existing resource, or replace a resource's type/family (e.g. one instance
  family for another) rather than just resizing within the same type.

Explicitly deferred until M6 lands — the validator's anti-hallucination checks (V1–V8,
`validate.py`) are all built around "does this attribute/value exist," and each new operation
kind will need its own validation story before it can be trusted, which is a materially bigger
piece of work than adding vocab entries.

---

## Out of scope / not being tracked here

- Anything already listed under "Known limitations" in `ARCHITECTURE.md` §10 (multi-provider
  live-run comparisons, multi-document LSP analysis, determinism at `temperature=0`) — those are
  pre-existing gaps, not new milestones.
