# LLM comparison — with vs. without operational data

Four vendors (Anthropic, OpenAI, Gemini, DeepSeek), two scenarios, and two prompt variants per
scenario:

- **with ops data**: the full poliac prompt (Terraform + metrics CSV + contract), which requires
  every recommendation to cite a real metrics cell.
- **without ops data**: the same Terraform and contract, with no metrics and no citation
  requirement. This is the baseline that shows what the metrics add.

The exact prompt sent to every model is saved next to its outputs: `prompt.txt` in each folder
(`propmt_without_ops_data.txt` for `aws/without ops data`).

| Scenario | Workspace | Contract |
|---|---|---|
| `libvirt/` | `examples/libvirt/2cpu-4gb` | `specification.md`: fix latency under peak load (≥500 users) without over-provisioning |
| `aws/` | `examples/aws` | `contract-cost-cutting.md`: cut compute cost, but stay stable at everyday load (100/200 users) |

`examples/aws/analysis.csv` is a byte-for-byte copy of the libvirt metrics. No real AWS
deployment exists yet. Across the load steps, CPU rises from about 13% to about 99% mean
utilisation, while RAM stays at about 40–56%.

The "Validator" column below is the result of running each saved output through poliac's real
schema check and validator (V1–V8) against its workspace:

```bash
PYTHONPATH=src python3 scripts/validate_output.py <workspace> "llm-comparison/<scenario>/<variant>/<provider>.json"
```

Model versions weren't recorded in the output files, so the tables only list the provider.

## Results: libvirt (latency contract)

| Variant | Provider | Recommendation | Citations | Validator |
|---|---|---|---|---|
| with ops data | Anthropic | `vcpu 2 → 4` (high) | 10 | ✅ 1 valid |
| with ops data | OpenAI | `vcpu 2 → 4` (high) | 4 | ✅ 1 valid |
| with ops data | Gemini | `vcpu 2 → 4` (high) | 3 | ✅ 1 valid |
| with ops data | DeepSeek | `vcpu 2 → 4` (high) | 4 | ✅ 1 valid |
| without ops data | Anthropic | `vcpu 2 → 4` (medium), `memory 4096 → 8192` (low) | 0 | ❌ schema: no citations |
| without ops data | OpenAI | `vcpu 2 → 4` (medium) | 0 | ❌ schema: no citations |
| without ops data | Gemini | `vcpu 2 → 4` (high), `memory 4096 → 8192` (high) | 1 / 0 | ❌ schema: no citations |
| without ops data | DeepSeek | `memory 4096 → 8192` (high), `vcpu 2 → 4` (high) | 0 | ❌ schema: no citations |

With the metrics, all four models agree: CPU is the bottleneck and memory isn't, so they
increase `vcpu` only. Without the metrics, three of the four also double memory. That is exactly
the over-provisioning the contract forbids, and Gemini and DeepSeek recommend it with high
confidence.

## Results: aws (cost-cutting contract)

| Variant | Provider | Recommendation | Citations | Validator |
|---|---|---|---|---|
| with ops data | Anthropic | `instance_type t3.medium → t3.small` (medium) | 8 | ✅ 1 valid |
| with ops data | OpenAI | `t3.medium → t3.small` (medium) | 5 | ✅ 1 valid |
| with ops data | Gemini | `t3.medium → t3.small` (medium) | 5 | ✅ 1 valid |
| with ops data | DeepSeek | `t3.medium → t3.small` (medium)¹ | 4 | ✅ 1 valid |
| without ops data | Anthropic | no change (low) | 1 (fabricated) | ❌ rejected by V4: cited cell does not exist |
| without ops data | OpenAI | no change (low) | 0 | ❌ schema: no citations |
| without ops data | Gemini | `t3.medium → t3.small` (medium) | 0 | ❌ schema: no citations |
| without ops data | DeepSeek | `t3.medium → t3.small` (medium), `volume_size` no change | 0 | ❌ schema: no citations |

¹ DeepSeek returned `action: "change"` and kept the HCL quotes in the values (`"t3.small"`). The
output still validates, but it is less clean than the others.

With the metrics, all four models downsize and, to varying degrees, state the conflict the
contract creates. The data shows CPU saturating at 500+ users, so the smaller instance gives up
peak headroom. Anthropic also notes that RAM headroom on `t3.small` drops to about 78–83% at
everyday load. Without the metrics, the models split. Anthropic and OpenAI decline to change
anything without evidence, while Gemini and DeepSeek downsize on the contract alone.

## Takeaways

- **The metrics make the models agree, and agree with the data.** With ops data, 8 of 8 outputs
  pass validation and the four vendors make the same recommendation in each scenario. Without
  ops data, the recommendations diverge, and some contradict the contract.
- **poliac's citation requirement filters out unsupported recommendations.** None of the 8
  "without ops data" outputs would reach the user. Seven fail the schema (a recommendation must
  cite at least one cell), and one is rejected by the validator.
- **The validator catches fabricated evidence.** Anthropic's "without ops data" AWS output cites
  `(row=11, column='instance_type')`, although no CSV was supplied and the prompt explicitly said
  not to fabricate citations. V4 rejects it.

## Re-running

The saved outputs can be re-validated at any time with `scripts/validate_output.py` (see the
command above). To generate fresh "with ops data" outputs through the API:

```bash
source .venv/bin/activate
set -a; source .env; set +a
MODELS="gemini:<model> anthropic:<model> openai:<model> deepseek:<model>"
python3 scripts/compare_llms.py examples/libvirt/2cpu-4gb --models $MODELS \
  --contract specification.md --out <output-dir>
python3 scripts/compare_llms.py examples/aws --models $MODELS \
  --contract contract-cost-cutting.md --out <output-dir>
```

The two workspaces use differently named contract files, so they run separately.
