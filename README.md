# AJ-LLM-Layer
Open-source adaptive AI routing infrastructure. Intelligent model selection, cost optimization, latency monitoring, benchmark intelligence and multi-provider orchestration.

## Execution gateway (v0.3)

Apps (AJ Assistant, Calibre, ...) send model calls to `POST /v1/complete` or use
`aj_llm_layer.client.LLMClient`. The Layer picks the model, with no provider preferred,
from evidence of correct answers and price per task type. It skips providers that are
out of credit, falls back on failures, and learns from graded answers (`/v1/feedback`,
leaderboard at `/v1/models`). It can call 47 companies, lists every model they sell with a
data-privacy rating (`/v1/supermarket`), and keeps each app to private models or opens all of
them. In the background it tests models itself, checks every company hourly and keeps prices
current, so no call waits for it. Off by default. See [docs/GATEWAY.md](docs/GATEWAY.md).

The owner's dashboard at `/dashboard` shows what each app uses, what it costs, which models earn their place and
where money could be saved. It is read-only and opens with the admin key. See
[docs/GATEWAY.md](docs/GATEWAY.md#the-owners-dashboard). To look at it with made-up figures:
`python -m tests.gateway.dashboard_demo`.
