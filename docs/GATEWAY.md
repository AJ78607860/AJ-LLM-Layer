# LLM Layer execution gateway (v0.8)

One place every AJ app sends its model calls: AJ Assistant, Calibre and anything built later.
Apps never hold provider keys or vendor SDKs. They call the Layer, and the Layer:

1. **picks the right model for the job** from every provider it has a key for. It goes by evidence of correct answers and by price. No provider is preferred by name.
2. **avoids providers with no credit** and falls back when a call fails.
3. **learns which model is best** for each kind of task, from graded answers and from its own tests.
4. **stays out of the way.** It adds no tools and no instructions of its own, apart from asking for JSON when the app does, and about a millisecond to a call.

Logs and stored evidence contain metadata only. Prompts, replies and keys are never kept.

## Existing OpenAI-SDK apps: `POST /v1/responses`

An app already written against the OpenAI Responses API (AJ Assistant) switches by changing two settings: `base_url` becomes the Layer (`https://<layer>/v1`) and the API key becomes the app's Layer key. The app also adds one header, `X-AJ-Data-Class: personal | sensitive | public` (a missing header means personal).

**What it accepts:** the subset AJ uses.
- `instructions` and `input` (a string, or messages with text and images).
- Tool items: `function_call` and `function_call_output`.
- `tools`: function tools, plus the hosted `web_search`.
- `tool_choice`, `max_output_tokens`, `temperature`, `reasoning.effort`, `text.format` (JSON) and `previous_response_id`.
- `stream: true`, answered with OpenAI's own events, so the official SDK reads it unchanged.

**OpenAI** receives the request in its own Responses format. Hosted tools work as before. Nothing is stored at OpenAI (`store: false`).

**Anthropic** receives a translation:
- tools become tool_use and tool_result blocks;
- `web_search` becomes Anthropic's server web search;
- images become image blocks;
- the pages Claude's web search drew on come back as `url_citation` annotations, and each search as a `web_search_call`;
- Claude's thinking goes back to it with the tool results, and is dropped once the user speaks again;
- Claude's thinking counts towards `max_output_tokens`, so below 2,048 it gets 1,024 more to think in and thinks at low effort;
- a conversation that ends with the assistant gets a short "Continue.", because Claude refuses to go on from its own words.

If a request needs something Anthropic can't do, such as `file_search`, `computer_use` or a non-https image, Anthropic is skipped for that call rather than failing.

**`previous_response_id`:** the Layer remembers recent replies itself, so a tool loop can send only the new tool outputs.
- The memory is held in this process only, for 30 minutes, with up to 2,000 conversations.
- Only the app that created a reply can continue it.
- An unknown or expired id returns a 400 error mentioning `previous_response`. AJ then rebuilds the conversation from its own store.
- A tool loop stays on the model that started it while that model is usable.

**Errors** use OpenAI's shape:
- every approved provider out of credit → `429` with code `insufficient_quota`;
- an outage → `503`;
- a bad request → `400`.

**Streaming.** Text goes out as it is written; JSON answers, tool calls, searches and sources go out whole at the end. Messages come first in a streamed answer's `output`. Until a model starts to answer, a failure is an ordinary HTTP error and other models are tried. Once text has been sent no other model takes over, and a failure is a `response.failed` event.

**Not yet supported:** `file_id` inputs, and hosted tools other than web search on Anthropic.

**Contract evidence:** the real `openai==3.20.0` SDK, the version AJ pins, completed a tool call, a chained follow-up, an unknown chain and an all-providers-out-of-credit case against the running service. It passed on both the Anthropic and the OpenAI route.

## Reading the question (no model call)

Apps can leave `task_family` and `tier` as `"auto"`, which is the default. The Layer then reads the question itself (`understand.py`), locally and in microseconds. It costs no tokens and sends nothing anywhere, in line with the Layer's zero-router-LLM rule.

- **Task family** comes from code, maths, translation, writing, extraction, JSON, research, planning, travel, finance, accounting and document cues. Ambiguous questions become `conversation`.
- **Tier:**
  - `smart` for high-stakes questions (health and emergencies, money and debt, legal and housing rights), irreversible actions (deleting or wiping data, cancelling, moving or committing money, trading), proofs, deep or multi-step requests, large code or very long inputs. The high-stakes word list is deliberately broad, because a miss can cost far more than a false alarm;
  - a risky word that is plainly harmless where it stands doesn't count (`stakes.py`): a "Pay button", "the baby is asleep" in a text to translate, a blank row to delete in Excel, a payment to record in the books. Such a question gets `standard`, never `fast`, and the signal `risk:word_only`. Medicines, symptoms, debt and law always count. Only fixed names of things ("Pay button") are eased when the call has tools, comes through `/v1/responses`, or follows a high-stakes question;
  - `fast` only for small talk ("hi", "thanks") and short translation, extraction and writing;
  - `standard` otherwise, including any general question that matches no category.
- **Accuracy (author-measured, not independent evidence):** on the 35 questions in `tests/fixtures/understand_cases.v1.json` it gets 34/35 families and 35/35 tiers. The questions and labels were written by the same author as the rules, and 5 tier labels were revised on 25 Nov after review (four general questions from fast to standard, one landlord email to smart). Treat this as a regression guard. A real accuracy figure needs an independently labelled set. The same goes for `stakes_cases.v1.json`: 59 easy questions with a risky word in them, 54 of which used to go to the top tier, and 73 risky ones, which must all still reach it.
- **What the reply shows:** the family and tier used, and `understanding` (whether each came from the app or the Layer, the confidence, and the names of the rules that fired; never any text).
- **App labels win,** except for Caliber, whose calls all count as accounting (see [the accounting specialist](#the-accounting-specialist)), and Caliber QA, whose pull request reviews (`"purpose": "caliber_pr_qa"`) count as `code_review` and everything else as accounting. AJ, for example, can keep sending what its own analyser decided.
- **Escalation:** if a model's answer fails an objective check (it's empty, or JSON was asked for and the answer isn't valid JSON), the Layer grades it wrong and tries a stronger tier. If nothing passes, it returns the best answer it got.

The vocabulary follows AJ's existing analysers (`core/router/analysis.py` and `universal_ai_gateway/classifier.py`), generalised so every app gets the same behaviour.

## How a model is chosen (the "supermarket")

The **catalogue** (`aj_llm_layer/gateway/catalog.json`) lists every model the Layer can use. Each entry has its provider, a tier (`fast`, `standard` or `smart`), its price per million tokens, its context and output limits, and where and when its price was checked.

For each request, the app gives the kind of task (`task_family`, e.g. `conversation`, `coding`, `extraction`, `translation`, `writing`) and the tier it needs. The selector (`selector.py`) then orders the candidates in four steps:

1. **Hard gates.** It removes models that can't take the request:
   - the provider has no key;
   - the provider isn't approved for this data (personal data goes to approved providers only);
   - the provider is out of credit or over its spend limit;
   - the request is too long for the model.
2. **Proven models first.** Models with enough graded answers for this task family (`AJ_LLM_MIN_SAMPLES`, default 30) go through the existing routing engine (`aj_llm_layer/routing/engine.py`). The engine drops any model whose 95% lower bound on accuracy is below the bar (`AJ_LLM_MIN_QUALITY`, default 0.8), or that is unreliable or too slow. It ranks the rest by strategy:
   - `best_value` (default): quality, cost and speed together. See below;
   - `cost_efficient`: cheapest per *correct* answer;
   - `quality_first`: most accurate first;
   - `balanced` and `latency_sensitive` are also available.
   A dead heat is drawn at random, never settled by name.
3. **Untested models next, cheapest first.** These are models without enough evidence yet. About 5% of traffic (`AJ_LLM_EXPLORE_RATE`) tries an untested model first, so evidence keeps building.
4. **Proven-poor models last.** These have enough evidence and fall below the bar.

**Best value** (`value.py`) puts everything on one scale, dollars. The lowest total wins:

> the bill + the chance of a wrong answer × what a wrong answer costs + seconds waited × what a second costs

- **The bill** is a forecast from real calls of the same kind: how much this model writes (thinking included) and what it is really billed, not its list price. Until a model has history it is taken to write as much as the others. With no history at all, the most the call allows is used.
- **A wrong answer** counts as $0.05 (`AJ_LLM_WRONG_ANSWER_USD`). Raise it to favour quality.
- **A second of waiting** counts as $0.0005 (`AJ_LLM_SECOND_USD`). Raise it to favour speed. Speed only counts when every proven model can be timed on the same footing: real calls, or self-tests, never one against the other.
- Only models that passed the bar in step 2 are compared this way, so a low price can't buy a poor model a place.
- These two sums are only used to rank. Nobody is charged them.

After that come **stronger tiers as backup**, never weaker ones. A model that failed three times in a row (timeouts, outages, unknown model) goes to the very end for 10 min, then 30 min, 2 h and 6 h. One answer clears it.

The gateway tries the list in order. If a model fails in a way another model could fix (out of credit, rate limit, bad key, outage, unknown model), it moves to the next one. Bad requests and content refusals come back straight away.

**Time limit.** One call gets 110 seconds over all its attempts, because `LLMClient` gives up after 120. A call whose `timeout_seconds` is longer gets that long. No attempt starts with under 5 seconds left.

**Tool conversations stay on one model.** When an app sends tool results back, the model that asked for the tools goes first, if it may still answer.

**Code review is picked across tiers.** See [choosing a code reviewer](#choosing-a-code-reviewer).

High-stakes task families (`financial_analysis`) learn from results behind a high bar. A model is trusted with them only after 500 answers marked by people through `POST /v1/feedback`, at least 95% right at the low end of the range, with no more than 2% failed calls. Self-tests and verdicts sent with `X-AJ-Graded-By: check` never count towards that. A model that does badly is moved to the back at the ordinary bar (30 results), self-tests included. So is one whose latest checks (30 to 200 of them) fall below that bar (80% at most), however good its marks from people. Until a model passes, these questions use the untested order. This replaces roadmap decision D3, which kept them off evidence altogether.

## Every model on the market (v0.7)

The Layer can call 47 companies: the makers (OpenAI, Anthropic, Google, DeepSeek, Alibaba, Moonshot, Z.ai and others), hosts that run open models, and gateways such as OpenRouter that resell hundreds of models on one key. A company loads once its key is set. [`providers.json`](../aj_llm_layer/gateway/providers.json) holds each one's address, key names, API differences and data-privacy rating.

**Two shelves.**
- **Picked by the Layer:** the models in `catalog.json`. They have a tier and compete on evidence and price.
- **Asked for by name:** everything else. Send `"providers": ["openrouter"], "model": "z-ai/glm-5.4"`.

**Privacy ratings** belong to the company running the model, not to the model. Each has a reason, a source and the date it was checked.

| Rating | Meaning | Counts as private |
|---|---|---|
| `private` | Published terms say it doesn't train on what is sent | yes |
| `routed` | A gateway. The Layer tells it to use only hosts that keep nothing and don't train | yes |
| `setting` | Private once training is switched off, or billing is switched on | once the owner confirms it in `AJ_LLM_PRIVATE_PROVIDERS` |
| `unclear` | Terms are vague, or not checked yet | no |
| `weak` | May train on what is sent, or use it to improve services | no |

"Private" isn't the same as "keeps nothing": some keep prompts for up to 30 days to check for abuse. See `keeps_data` for each company. A model sold cheaply in return for training on prompts (Meta's `-contributor` models) never counts as private.

**Which models an app may use** (`AJ_LLM_APP_MODELS`):

| Rule | Meaning |
|---|---|
| `private` | Only companies rated private. Any app not listed gets this |
| `all` | Every company |
| `compare` | Every company, and untested models take turns, so the Layer learns which are good |

Built in: `quadrahelm`, `quadrahelm_qa` and `qa` (its code review) compare, `aj_assistant` uses all. Caliber (`calibre`) is on private like every other app. App names are those in `AJ_LLM_GATEWAY_KEYS`.

- **A user's choice.** A call can send `"model_pool": "private"`, `"all"` or `"open"` (on `/v1/responses`, the header `X-AJ-Model-Pool`). It can narrow the app's rule, never widen it: "all" from Caliber still means private. The reply's `understanding.model_pool` says what was used.
- **Open source only.** `"open"` keeps to models whose weights are published, among those the app's rule and the data approvals allow. It never falls back to a closed model: with no open one available the call fails as `not_configured`, or with the reason the open ones are resting. What counts as open is `"open": true` in `catalog.json` and `is_open_weight` in OpenRouter's own list. Anything else counts as closed, including aliases such as `mistral-large-latest`, because what they point to can change. An app on the private rule gets open models only from private companies, and only those it may already reach.
- **Data approvals still apply on top.** Personal data goes only to `AJ_LLM_PERSONAL_DATA_PROVIDERS` and private code only to `AJ_LLM_CODE_PROVIDERS`, whatever the rule. A call that doesn't state its `data_class` counts as personal, so an app comparing models must send `"data_class": "non_personal"` where that is true.
- **New companies don't take over existing traffic.** For an app on private models the Layer picks from OpenAI and Anthropic by itself. Others are used when a call names them, once they are added to `AJ_LLM_AUTO_PROVIDERS`, or, at OpenRouter, model by model as they are proven (next point).
- **A proven OpenRouter model can win private work.** Once a model has enough grades for a kind of task and passes the quality and reliability bars, it is ranked with OpenAI's and Anthropic's for every app on private models, and answers when it is the best value. That can be at once for most calls of that kind, as proven models go before unproven ones. An untested or poor one is never offered, except as the backup below. Self-tests count for this only if they were answered by hosts that keep nothing, as since January 2027, so models tested earlier are tested again, accounting first. OpenRouter must use hosts that keep nothing, and data approvals apply. Companies called directly stay as they were, because most keep calls for a while. If such a model refuses, or its answer is empty or isn't the JSON asked for, OpenAI and Anthropic are asked next (in a stream, only after a refusal). Three kinds of work don't open up this way: calls with tools (the brain can't test those), code review, and high-stakes work, where self-tests don't count. `/v1/responses` doesn't either. `AJ_LLM_OPEN_TO_PROVEN=off` goes back to the companies in `AJ_LLM_AUTO_PROVIDERS` only.
- **A backup for private calls.** When every company the Layer picks from has failed, for example because both are out of credit, a private call goes to `AJ_LLM_BACKUP_PROVIDERS`: OpenRouter, with its hosts that keep nothing (see below). Data approvals still apply, so personal data goes there only if it is approved for it. It isn't used for a call that names a company or model or asks for open models, for a request the first choices call wrong, or on `/v1/responses`. The reply's `selection` is then `backup`.
- **Comparing costs turns, not time.** Each untested model in the tier gets `AJ_LLM_MIN_SAMPLES` turns per kind of task, then normal ranking resumes. Speed, failures and cost are measured by themselves. Whether an answer was right needs `POST /v1/feedback`.

**The list:** `GET /v1/supermarket` (or `LLMClient.supermarket(...)`) returns the models the calling app may choose, with price, context, tier and whether the key is set, and each company's rating with its source. Filters: `search`, `provider`, `pool`, `ready`, `max_input_price`, `sort` (`name` or `price`), `limit`, `offset`. For companies with a key it reads their own live list, at most every 6 hours, so a new model appears without a release. For the rest it uses `market.json`, a snapshot of LiteLLM's open price list, rebuilt with `scripts/build_market.py`.

**Qwen, Kimi and GLM come through OpenRouter only.** The direct Alibaba, Moonshot and Z.ai accounts hold no credit, so the Layer doesn't call or check them, even with their keys set. `AJ_LLM_OFF_PROVIDERS=none` brings them back. Models that no zero-retention host sells carry `"private_host": false` in `catalog.json`, so a private call never picks them. On 31 December 2026 that includes the Qwen models.

**OpenRouter.** Every call sends `provider: {"zdr": true, "data_collection": "deny"}`, unless the app's rule and the call both allow all models and the data is non-personal. On the private pool the list leaves out models that no zero-retention host sells. Costs are what OpenRouter reports for each call.

OpenRouter can answer `402` while the account has credit. The Layer tells the cases apart:
- too much running at once: OpenRouter rests for a few seconds, like any rate limit;
- one call that could cost more than it allows at once: only that call moves to the next model (`too_costly`);
- no credit, or the key's own limit used up: OpenRouter rests as out of credit.

**Two accounts at one company.** Add `_2` to a key's name, such as `OPENROUTER_API_KEY_2`, for a second account. The first is used until it turns a call down for credit, a limit or its key. The same call then goes to the second at once, which stays first choice for 10 minutes (20 seconds after a rate limit). The company rests only when both refuse. This works for every company except OpenAI, Anthropic and xAI. At OpenRouter the second account goes first and the first is its backup, because the first is low on credit; `AJ_LLM_SECOND_KEY_FIRST=none` puts the first back in front. The Budgets page shows both OpenRouter accounts. In the log, `company_answered … account=1` says which account answered a test, and `key_limit company=openrouter account=1 limit=…` shows each key's spending limit, never the key.

The log line `provider_refused` gives any company's own code for a refusal, never its message. `company_answered` names each
company and model that answered one of the brain's own test questions. Each model is also asked one word a week, and
`model_check_failed` names any that can't answer.

**Good to know**
- The same open model at two hosts keeps two records, named `host/model`.
- Reasoning a host leaves in the answer as `<think>` text is removed.
- `/v1/responses` still uses only OpenAI and Anthropic.
- Another service with an OpenAI-compatible API: `AJ_LLM_CUSTOM_PROVIDERS={"name": "https://host/v1"}` and `AJ_LLM_<NAME>_API_KEY`. It is rated unclear until confirmed.

## How it learns which model is best

- **Every call is measured automatically:** success or failure, timeouts, latency and real cost, recorded for each task family and model. Failures count over the latest 200 tries. Refusals about our own account (no credit, a bad key, too many requests) never count against a model.
- **Correctness comes from grading.** Each reply includes a `call_id`. Send `POST /v1/feedback {"call_id": "...", "correct": true|false}` from the app's own checks, from a user's thumbs up or down, or from an evaluation run. A call can be graded once, within 35 days, and only by the app that made it. Without Redis, a busy Layer forgets calls sooner.
- **Say who decided.** Send `X-AJ-Graded-By: check` when a program decided, and `person` (or nothing) when a person did. Both count the same, except for high-stakes work: there a program's verdict can only hold a model back. To be sure that no older Layer takes a check for a person's, send `"by": "check"` in the body as well: a Layer that doesn't know it answers 422 and records nothing. Leave it out for a person's verdict, which every version takes.
- **Objective checks grade automatically.** If an answer was asked for as JSON and isn't valid JSON, it is graded wrong. A code fence round valid JSON is fine, and `/v1/complete` removes it.
- **`GET /v1/models?task_family=coding`** is the leaderboard. For each model it shows price, calls, graded answers, accuracy and its lower bound, failure rate, p95 latency and cost per correct answer.

- **It tests models itself (v0.8).** See the next section. Self-tests count until a model has 30 real grades for that kind of task. After that only real grades do.
- **Recent results win.** Past 200 grades only the latest 200 count, so a model that gets worse is noticed.

Grades should come from checks that are independent of the model being graded (roadmap rule 4). The engine won't promote a model until there are enough of them.

## What the brain does by itself (v0.8)

One background thread (`brain.py`) wakes every 5 minutes. No call ever waits for it.

| Job | How often | Cost |
|---|---|---|
| **Prices:** reads LiteLLM's open price list and companies' live lists. Corrects any catalogue price nobody has checked by hand, and OpenRouter's own. A hand-checked price, or a change of more than four times, is only reported in the log | daily | free |
| **New models:** good new models on OpenRouter's list join the ones it picks from (`newcomers.py`), and leave when they stop passing | daily | free |
| **Checks:** asks every connected company for one word, so an outage, an empty balance or a refused key is known early, and a topped-up company is back within the hour | hourly | paid |
| **Self-tests:** asks the models it knows least about a question it can mark itself, then re-ranks | up to 5 every 5 minutes | paid |
| **Reviews:** gives a real code review to other models the app may use, and has the strongest mark them all (`reviews.py`) | at most one every 5 minutes | paid |
| **Alerts:** posts `{"text": ...}` to `AJ_LLM_ALERT_URL`: a budget or limit at 80% and 100%, a platform past its daily amount, credit running low (see [below](#a-warning-before-credit-runs-out)), no credit, a refused key, more errors than usual, an outage, history storage down. Each is sent once | as they happen | free |
| **Balances:** asks each company for our balance, limit and spend, where it shares them (`balances.py`) | every 5 minutes | free |
| **News:** reads the AI companies' news feeds, OpenRouter's public list and the public rankings for the dashboard's News page (`news.py`) | hourly | free |

- **One cap covers everything paid:** `AJ_LLM_BRAIN_USD_PER_DAY`, default $0.50 (about $15 a month at most). `0` switches paid work off. The cost also counts towards each company's spend limit. Self-tests leave the last tenth of it alone, so the hourly checks go on all day.
- **Which new models join.** A model on OpenRouter joins if it has a price, can use tools, was first listed within a year, isn't already on the shelf from a company with a key set, and has a published score (Artificial Analysis's intelligence index, from OpenRouter's list). Its output price sets the tier: up to $1.50 a million tokens is `fast` and needs a score of 20, up to $10 is `standard` and needs 30, above that is `smart` and needs 45. At most 40 can join, best scores first. Joining only lets a model be tried: it still has to prove itself. One whose hosts all keep prompts is used only for non-personal calls on all models. An app on private models gets a newcomer only once it is proven. `AJ_LLM_DISABLED_MODELS` keeps one out, and an owner's own `AJ_LLM_CATALOG_PATH` is left alone.
- **What it can test:** mathematics, reasoning, reading code, extraction, structured data and accounting (`practice.py`, which also works out the answer), and conversation, writing and translation (`judging.py`, next point). All of it is made up. No platform's data is used, except when [comparing code reviewers](#choosing-a-code-reviewer), and nothing a model writes is run. Kinds of task your platforms really send go first. Each model gets 30 questions per kind, then one every 3 days.
- **Work with no single right answer.** The task comes with a list of what a good answer must do. A program checks length and facts, then a strong model from **a different company** says whether each remaining point is met. All must be. Before it may judge, a model marks eight known answers and may get one wrong at most; it is examined again after 30 days. A verdict that can't be read doesn't count. Judging is paid from the same daily cap.
- **What it can't test:** research, planning, documents, images and tool use. Those still need grades from the platforms. High-stakes work is left out.
- **What it can't change:** privacy rules, data approvals, spend limits and the quality bar. Each change in ranking is recorded with its evidence and shown on the dashboard. To overrule it, use `AJ_LLM_DISABLED_MODELS`.
- **Self-tests are narrow.** A model good at made-up sums isn't proven on your work, and another model's opinion is weaker evidence than a user's. That is why real grades replace them.

### Choosing a code reviewer

An app can name a tier and a company for its reviews, as Caliber QA does, and still leave the choice of model to the brain.

- **How it learns.** About once every 5 minutes at most, the brain takes the latest real review and gives the same request to up to two other models. The strongest model the app may use then checks every finding against the code, without being told who wrote which review. A review scores the share it found of the serious bugs that any of them found and the code bears out; a false alarm about a serious one counts like a missed bug. The same change is compared once a day at most, and reviews over 30,000 tokens are left out because of their cost.
- **How it picks.** Until a model of the tier asked for has `AJ_LLM_MIN_SAMPLES` grades (30), nothing changes. From then on every model with that many grades is ranked by `best_value`, whatever its tier. There is no fixed quality bar, because even the best reviewer misses bugs. Instead a wrong review counts as $2 (`COMPARED` in `evidence.py`), so a cheaper model wins only if it finds nearly as much.
- **Where the code goes.** Only to companies the app's own request and rules already allow: for Caliber QA, OpenAI. Only non-personal calls that name no model and send no tools are used. The latest review waits in memory for the brain's next round, then is dropped. Only the scores are stored.
- **What it costs.** It comes out of `AJ_LLM_BRAIN_USD_PER_DAY`. While there are reviews to compare, self-tests leave half the allowance to them. After 30 each, a model is compared once every 3 days.
- **Its limits.** The judge can be one of the models it marks, when the company sells only one strong model. A bug that nobody found is not noticed. So these count as the brain's own tests, and real grades (`POST /v1/feedback`) replace them after 30.

### The accounting specialist

`accounting` is its own kind of task, so the brain keeps a separate record of which models are good at bookkeeping. It trains no model and adds no database, no tools and no extra step to a call: it is one more leaderboard, `GET /v1/models?task_family=accounting` and on the dashboard.

- **What it tests:** seven jobs, drawn at random: double-entry postings, VAT owed, bank reconciliation, depreciation and disposals, prepayments and accruals, exchange gains and losses, and checking supplier invoices for duplicates, short deliveries and wrong totals. Stronger models get harder versions. A program makes up the figures and marks the answers, so no judge is paid. Every rule needed is in the question: this tests bookkeeping, not knowledge of a country's tax law.
- **When:** from the first day, alongside the work platforms already send (`WANTED` in `brain.py`), inside the same daily cap.
- **Which calls use it:** every call from Caliber (`calibre`), whatever label it came with (`APP_FAMILIES` in `config.py`). The exception is `financial_analysis`, which keeps its own label and its higher bar. The strength asked for (`tier`), the privacy rules and the data approvals don't change. From other apps: calls labelled `"task_family": "accounting"`, and calls left on `auto` whose latest message is about bookkeeping (`understand.py`).
- **What it doesn't change:** `financial_analysis` keeps its higher bar, and Caliber stays on private models. The winner for Caliber is the best model it is allowed to use, not the best on the list.
- **Real grades beat self-tests.** When a person corrects a posting, send `POST /v1/feedback` with `"correct": false`, and `true` when one is approved unchanged.

Public accounting scores are a reference, never evidence for routing. The dashboard's News page already shows Artificial Analysis's accounting scores. For bookkeeping itself see [DualEntry](https://www.dualentry.com/benchmark) (101 cases, run by an accounting software company) and [Mercor's AccountingBench](https://www.mercor.com/apex/apex-accounting-leaderboard/) (month-end closes).

## Speed, and the tools platforms send (v0.8)

- **Storage is never waited for.** Evidence and health are remembered for 5 seconds and refreshed in the background; writes are queued. Other replicas' news can be a few seconds late. If a replica is killed, writes still in its queue are lost.
- **A Redis outage loses nothing** if the Layer keeps running: up to 30,000 writes (about two thousand calls) are kept in order and written once Redis is back. A write Redis took without managing to say so can be counted twice.
- **The Layer's own delay is measured on every call:** total time inside the gateway, less the wait for the provider. The dashboard shows a typical call and the slowest 1 in 20 for each platform. It doesn't include the network between the platform and the Layer.
- **Tools are counted, never touched.** The Layer passes on exactly the tools a platform sends. For each platform the dashboard shows how many go with each call, about how many tokens they take, and which no model asked for in 30 days (at least 30 calls), and suggests dropping those. Only names, sizes and counts are kept.
- **A platform can trim its own list:** `GET /v1/tools/review` (or `LLMClient.tool_review()`) returns its `unused` tools. Keep any that are rare but needed.

## Avoiding providers with no credit

OpenAI and Anthropic don't offer an API to read a prepaid balance, so the Layer uses these guards:

1. **Reactive bench (always on).** The first "out of credits" response benches that provider and **all of its models**:
   - The bench lasts 10 min, then 30 min, 2 h and 6 h on repeat failures.
   - While benched, calls skip it without wasting a round trip.
   - After each bench expires, one real call checks whether credit is back. A success clears the bench.
   - A bad key benches the same way. A rate limit benches for as long as the provider asks, up to 2 minutes. If it doesn't say, that is 2 s, then 5, 10 and 20 s.
   - If nobody else may answer, a call waits up to 8 s for a rate limit to pass. Otherwise the error carries `Retry-After`.
   - Outages and timeouts don't bench. The gateway retries, then falls back.
2. **Proactive spend limit (optional).** Set `AJ_LLM_SPEND_LIMITS` a little under your prepaid balance for each provider. Spend is counted from token usage at catalogue prices. Once a provider reaches its limit for the month, it is skipped before it runs dry. A limit set on the company's own account works too: when the company says it is reached, the call goes to the next allowed company and the full one is rested.
3. **Shared state.** With `AJ_LLM_STATE_REDIS_URL` set, every worker and replica sees the same benches, spend and evidence. Without it, each process tracks its own. If Redis goes down, the gateway falls back to memory and never blocks a reply.
   To move to another Redis, set `AJ_LLM_STATE_REDIS_MOVE_TO` to its address and leave `AJ_LLM_STATE_REDIS_URL` alone. The next start copies everything across, once, and uses the new one. The old one is only read, and stays in use if the copy fails. Calls answered by the old version while the new one starts are missing from the new history. The log says `history_moved keys=N`.
4. **Topped up?** `POST /v1/admin/providers/<name>/reset` with the admin key (`AJ_LLM_ADMIN_KEY`) puts the provider back in use immediately.

### A warning before credit runs out

With `AJ_LLM_ALERT_URL` set, `credit.py` checks the companies' own figures every 5 minutes. It warns twice at most, and starts afresh after a top-up or when a limit starts again:

| | Low | Nearly gone |
|---|---|---|
| Credit left | `AJ_LLM_LOW_CREDIT_USD` ($10), or 3 days at the recent pace | a quarter of that, or 1 day |
| A key's own limit (OpenRouter) | 20% left | 5% left |

- **Watched:** DeepSeek with the key calls use. OpenRouter needs a management key for each account; without one only the key's own limit is watched.
- **Can't be watched:** OpenAI and Anthropic don't share a prepaid balance. The alert comes once a call or the hourly check has been refused, so switch on automatic top-up there.
- **Two accounts:** when one turns a call down over credit or its limit and the other takes over, that is reported once a week.
- **The first message** after switching on says what is and isn't watched. It comes again if that changes.
- **To get them in Slack:** create a Slack app with an incoming webhook, choose where it posts, and put its address in `AJ_LLM_ALERT_URL`. The address is a password: keep it out of chats and code.

## When the Layer itself is down

Every app depends on the Layer, so three things cover an outage of its own:

- **`GET /readyz`** says whether calls can be answered, one word for each part: `keys`, `companies`, `personal` (a company approved for personal data), `history`, `brain`. A company with an empty balance, a refused key or three failures in a row counts as out until it has answered again. It is `503` when calls can't be answered, and `200` with `degraded` when they can but a part needs a look. It names no app, company or figure. Use `/healthz` for the host's own health check, because a restart cures none of these.
- **Two copies watch each other** (`watch.py`). Put the other copy's address in `AJ_LLM_WATCH_URLS`. Every two minutes its `/readyz` is read, and two bad answers in a row send one alert to `AJ_LLM_ALERT_URL`. Another follows when it works again. It is free. If the host takes both copies down at once, nobody is left to say so: the host's own notifications cover that.
- **The app keeps a backup.** The Layer can't answer for itself once it is down, so an app that must not stop needs its own way to a model. It should use it only when `/healthz` doesn't answer either, never because the Layer refused a call (a spending limit). Caliber does this by running the same gateway inside itself.

Going to production: [PRODUCTION.md](PRODUCTION.md).

## Using it

**Over HTTP (recommended, works from any language):**

```python
from aj_llm_layer.client import LLMClient
llm = LLMClient(base_url=os.environ["AJ_LLM_LAYER_URL"], api_key=os.environ["AJ_LLM_LAYER_KEY"])
reply = llm.chat("Summarise this email: ...", system="You are AJ.", purpose="email_summary",
                 task_family="writing", tier="fast", data_class="personal")
reply.text, reply.model, reply.selection, reply.fallback_used, reply.cost_usd
llm.feedback(reply.call_id, correct=True)   # when the app knows the answer was right or wrong
```

```
POST /v1/complete      {"messages":[...], "system":"...", "task_family":"writing", "tier":"fast",
                        "data_class":"personal", "max_tokens":1024, "json_mode":false,
                        "strategy": optional, "providers": optional narrowing, "model": optional pin,
                        "model_pool": optional "private", "all" or "open"}
  → 200 {"text","provider","model","selection","call_id","usage","cost_usd","latency_ms",
         "fallback_used","attempts"}
  → 503 {"error":"quota","attempts":[...]}   (also 400/422/429/502/504 by failure kind)
       503 with `Retry-After: 5` when 200 calls are already being answered
POST /v1/feedback      {"call_id","correct","by"?}   header X-AJ-Graded-By: person (default) or check
GET  /v1/models        leaderboard
GET  /v1/supermarket   every model this app may choose, with price and privacy rating
GET  /v1/status        per provider: key present, approval, available, bench, spend
GET  /healthz          the process is running. For the host's own health check
GET  /readyz           calls can really be answered. For a monitor outside; needs no key
```

**In-process (Python services):** `from aj_llm_layer.gateway import Gateway`, then `Gateway().complete(...)`, `.stream(...)`, `.feedback(...)` and `.leaderboard()`.

## Prompt caching on Claude

Anthropic bills text it has just read at a tenth of the input price or less, but only where a request marks it, and marking costs a quarter more the first time. OpenAI, xAI and DeepSeek do this by themselves. So the Layer marks only text that is likely to come again within five minutes (`providers/prompt_cache.py`):

- the tools and instructions, on a call with tools, in a conversation, or when the same instructions went to the same model in the last five minutes;
- the newest message, on a call with tools, or in a conversation whose instructions don't change.

An app gets the most from it by keeping what changes (the time, the user) at the end of its instructions, below the line `--- CONTEXT FOR THIS USER AND THIS REQUEST ---`: everything above it is then cached. `input_tokens` counts all the text read, the cost follows Anthropic's real bill, and the `llm_call` and `llm_responses` log lines show `cached` and `stored` tokens.

## Tools, thinking and streaming on `/v1/complete` (v0.6)

**Native tool calling.** Send `tools` (name, description, JSON Schema `parameters`) and the model either answers in
prose or asks for tools. The reply then has `finish_reason: "tool_calls"` and `tool_calls` (`id`, `name`,
`arguments`). Run them, then send the conversation back with:

- the model's turn as an assistant message with its `tool_calls` and the reply's `replay`, unchanged;
- a user message with `tool_results` (`call_id`, `content`, optional `is_error`).

`replay` is the provider's own record of that turn: thinking blocks with their signatures, text and tool calls.
Anthropic needs it back unchanged for thinking to carry across a tool loop, so the Layer sends it as is when the
next call goes to the same provider. Any other provider ignores it and rebuilds the turn from `content` and
`tool_calls`, so fallback still works. Keep the conversation append-only: editing an earlier turn breaks Anthropic's
thinking check.

- `tool_choice`: `auto` (default) or `none`. A forced choice isn't offered: current Claude models reject it.
- `json_mode` and `tools` can't be combined.
- A tool call cut off at the token limit is dropped, never returned half-formed; `finish_reason` says `max_tokens`.
- An empty text reply with tool calls is a normal tool turn, not a failed check.

**Thinking.** `effort`: `low | medium | high | xhigh | max`, or leave it out for the provider's default.
Anthropic: `output_config.effort` (current Claude models think adaptively; thinking can't be switched off on
Opus 5.5, so effort is the control). OpenAI: `reasoning_effort` (`xhigh` and `max` become `high`). Thinking
tokens count against `max_tokens`, so a turn that thinks hard needs room.

**Streaming.** `POST /v1/complete/stream` takes the same body and returns server-sent events:

```
event: thinking   the model is reasoning (no content: raw reasoning is never returned)
event: text       {"type":"text","text":"Cash is "}            pieces of the answer, in order
event: tool_call  {"type":"tool_call","tool_call":{...}}      once its arguments are complete
event: done       {"type":"done","result":{CompletionResult}}  same as /v1/complete
event: error      {"type":"error","error":"quota","attempts":[...]}
```

Selection, gates, retry and fallback work as on `/v1/complete` until the first word is sent. After that a
failure ends the stream with an `error` event: the caller has already shown those words, so no other model
takes over mid-answer. A stream that is cut off, or that the app stops, is counted with estimated tokens. An invalid request or bad key gets the usual JSON error before any event.
`LLMClient.stream(request)` and `Gateway.stream(request, app=...)` yield the same events.

## The owner's dashboard

`GET /dashboard` opens a page for the owner. `/login` opens the same page, and `/` leads there, on whichever domain the service answers. It asks for `AJ_LLM_ADMIN_KEY`, keeps it in the tab's memory only (a reload forgets it) and shows:

- **Health bar,** on every page: how things are in a few words; a light each for the gateway, the AI companies, platforms, budgets, keys and history; and one bar for each of the last 24 hours. Green is fine, amber needs a look, red means no answers are getting through, and an empty light means not known. Point at a light or an hour for the detail, or choose a light to open its page. An hour is amber above 3% failed calls (at least three) or when its only calls failed, and red when at least half failed (at least three). Hours are counted from the release that added the bar, so earlier ones are empty. If the page can't reach the gateway, the bar turns red at the next refresh, within a minute. A window between 900 and 1,130 pixels wide leaves out the 24 hours.
- **Live:** the jobs being done now, which platform asked and which model is answering, what just finished and the busiest models of the last five minutes. It is read from the memory of the process that answers, every second while the page is open, so a gateway run as several processes shows one process's calls at a time. Calls that don't go through the Layer aren't on it, nor are the brain's own checks.
- **Platforms:** calls, spend, tokens, errors, p50 and p95 latency, quality, cost per right answer and models used, for each app.
- **Models:** which are used most and which cost most.
- **Brain:** how many calls were chosen on evidence, were trying an untested model, or were forced (the platform named its model, or a company that sells only one at the tier asked for); one real decision explained; the leaderboard per task family; and what changed as grades came in.
- **Savings:** where the same work would cost less on a model that isn't proven worse, with the evidence, and a plan. It is a forecast. Two ranges that overlap don't prove two models equal, and the page says when the grades include the brain's own tests.
- **Calls:** each call's model, company and account (1 or 2, never a key), and every try that was refused or failed before it ended, with why. A platform's page counts single failed tries apart from calls that failed.
- **Keys:** active keys, skipped entries and why, last call, failed sign-ins.
- **Tools and delay**, on each platform's page: tools sent, tools never used, and the delay the Layer adds.
- **Budgets:** each AI company's balance, limit and spend; spend against app budgets and provider limits, and the day each passed 80% and 100%.

It is read-only. Nothing on it can change a key, a budget or routing.

Quality and cost per right answer cover the last 30 days. The trend compares this month with the same days last month. The switch at the top sets what calls, spend, tokens, speed and errors cover: today, the last 7 days or this month. Budgets, savings and "needs a look" don't change with it. Savings and the example decision show a short list first; "Show all" opens the rest.

- **News:** how models compare on price, quality, accounting, votes, use and speed; the best for each job; who leads each public ranking; the latest stories; and models about to retire. The number beside it in the menu, and a short note after signing in, say how many stories are new. What you have seen is remembered in that browser only.

**Where the News page's figures come from.** The brain reads each site once an hour and keeps the result, so the page never waits for another site and a call never waits for the page. If a site fails, its last figures stay, under their own date. Every story and figure links to its source.

| Source | Used for | Needs |
|---|---|---|
| [OpenRouter](https://openrouter.ai/rankings) | prices, new and retiring models, tokens used in a week, time to first word | the last two need `OPENROUTER_API_KEY`; it is only sent to OpenRouter |
| [Artificial Analysis](https://artificialanalysis.ai), through OpenRouter | quality, accounting, coding, law, health and engineering scores | |
| [Arena](https://arena.ai/leaderboard) (CC BY 4.0) | people's votes on text, images and video | |
| [Epoch AI](https://epoch.ai/benchmarks) (CC BY) | its capabilities index | |
| The companies' own feeds and TechCrunch | stories: title, date and link only | |
| [A volunteer-run copy](https://github.com/Olshansk/rss-feeds) | Anthropic, Mistral, Meta, xAI and Cohere, which have no feed. Only links to the company's own site are kept | |

LiveBench, the speech ranking and the other accounting tests are links only, because their terms don't clearly allow their figures to be shown. Stories are kept for 40 days and shown for 30. A price change shows for models that are ranked or that the brain can pick.

The figures come from these endpoints. Each needs the admin key; an app's key gets a 401.

```
GET /v1/admin/usage/overview?period=week        everything the dashboard shows (today, week or month)
GET /v1/admin/usage/daily?days=397&app=calibre  daily totals per app and model
GET /v1/admin/usage/market?status=picked          every model on the market, OpenRouter first, and who sells it
GET /v1/admin/usage/calls?limit=100&app=calibre one row per call, last 30 days
GET /v1/admin/usage/live                         the calls being answered now, and the last five minutes
GET /v1/admin/usage/owner?months=1               what was done with the owner's key, and refused tries of it
GET /v1/admin/usage/news                         what the News page shows, as last read
```

With a `period`, the calls endpoint returns only the calls in it, and how many match and what they cost. Narrow them with `app`, `model`, `result` (`answered` or `failed`), `min_cost` and `q`, which searches the labels: task, purpose, model, source, program and address. "Download for Excel" on the calls page saves up to 10,000 matching calls.

**AI companies** shows each company with a key and whether its last hourly check was answered. One that fails is listed under "needs a look" until a check succeeds, and its calls go to other allowed companies.

**Balances, limits and spend by AI company** are on the Budgets page. They are the companies' own figures, read every five minutes, beside what the Layer itself counted. Companies share different things, and the page says which figure is missing and why. Checked in their documentation on 30 December 2026:

| Company | Balance | Limit | Spend this month |
|---|---|---|---|
| OpenRouter | needs `OPENROUTER_MANAGEMENT_KEY`, and `OPENROUTER_MANAGEMENT_KEY_2` for the second account | each key's own, and what is left of it | each key's |
| OpenAI | not shared | needs `OPENAI_ADMIN_KEY`: the key's own limit, or the account's | needs `OPENAI_ADMIN_KEY`: the whole account's |
| Anthropic | not shared | not shared | needs `ANTHROPIC_ADMIN_KEY`: the whole account's, up to a day behind |
| DeepSeek, Moonshot | yes | not shared | not shared |
| Portkey | not shared | not shared | yes, if the key may read analytics |
| Every other company | not read | not read | not read: only what the Layer counted |

The extra keys can manage an account, so give each the least it needs. OpenRouter's can be limited to Billing, read only ([create it here](https://openrouter.ai/settings/management-keys)). [OpenAI's](https://platform.openai.com/settings/organization/admin-keys) and [Anthropic's](https://platform.claude.com/keys/admin-keys) are full admin keys, and Anthropic's needs an organisation, not an individual account. The Layer only reads with them, sends each to its own company alone, and never uses them for a call. If a company fails to answer, its last figures stay, with their time.

**What is recorded** (`usage.py`): app, provider, model, task family, tier, tokens in and out, cost, latency, how the call ended, why that model was chosen, and the grade once there is one. Each call's row also keeps what the app said the call held (`data_class`: personal, private code or not personal), its short `purpose` label and where the call came from: the `X-AJ-Source` header, the client program and the address. Never a prompt, an answer or a key.

**Say where calls come from.** Send `X-AJ-Source`, such as a repository or a workflow (`LLMClient(..., source="billing worker")` does this). It is a label for the owner to read and is never trusted. Don't put personal data in it or in `purpose`. `AJ_LLM_KEY_NOTES` adds the owner's own note about each key.

| Kept | For |
|---|---|
| One row per call, with its purpose and origin | 30 days (`AJ_LLM_CALL_LOG_DAYS`, 1 to 400) |
| What was done with the owner's key, from which address and program, and every refused try of it | 430 days |
| Daily detail (task family, reason chosen, quarter hour) and failed sign-ins | 62 days |
| Daily totals per app and model, monthly totals per app, model and task family | 430 days (over 13 months) |

- **History needs Redis.** Without `AJ_LLM_STATE_REDIS_URL` it is lost on restart, and the dashboard says so. Use an instance that saves to disk and has the `noeviction` policy, or old totals can vanish early. Allow roughly 0.7 KB per call for the 30 days of rows, about 0.5 KB per call for the 35 days it can be graded, and about 10 MB for 13 months of totals.
- **History starts on the day this is deployed.** Earlier calls can't be recovered.
- **Counting never blocks an answer.** If Redis is down, calls carry on and the dashboard says figures may be missing.
- Days and months are UTC. Costs are token usage at catalogue prices, not the provider's invoice.
- Percentiles come from buckets 12% apart, so they are within about 6% of the exact figure.

**Failed sign-ins per app.** A wrong key can't say whose it is. An app that also sends its name in `X-AJ-App` (`LLMClient(..., app="calibre")` does this) gets its failures counted under that name. So does one whose own entry was skipped, because the key it sends matches that entry. The rest show as "Not matched to an app". The header is never trusted for anything else.

**How a saving is worked out.** For each app, task family and model with at least 30 answered calls this month, the Layer prices the same calls and tokens on every other model. It suggests one only if it is at least 5% cheaper, passes the same bar routing uses, its likely accuracy range reaches the current model's, and it is allowed to see that app's data. Grades for a cheaper model may come from easier calls, so try a few calls before moving them all.

## xAI (Grok) and private source code

AJ approved OpenAI, Anthropic and xAI for private source code on 27 December 2026. Personal data keeps its own rule.

- **Private code is its own data class.** An app sends `data_class: "code"`, and only providers in `AJ_LLM_CODE_PROVIDERS` may see it. Approval for code never counts as approval for personal data.
- **For an app on private models, xAI is used only when a request names it** in `providers`. The Layer never picks it, falls back to it or suggests moving such an app to it. Grok sold through OpenRouter is different: it can [win such work once proven](#every-model-on-the-market-v07). An app on all models can be sent there, within the data approvals above.
- **Reasoning tokens count as output.** xAI bills them, and `max_tokens` limits only the visible answer, so a call can cost more than its `max_tokens` suggests. Set `effort` to keep that down.
- **Retention:** by default xAI keeps API requests and responses for 30 days and doesn't train on them ([xAI's security FAQ](https://docs.x.ai/developers/faq/security)). A team administrator can turn on Zero Data Retention in xAI's console.
- `/v1/responses` doesn't use xAI.

## Configuration (environment variables)

| Variable | Purpose | Default |
|---|---|---|
| `AJ_LLM_GATEWAY_ENABLED` | Turns on `/v1/*` (404 otherwise) | off |
| `AJ_LLM_GATEWAY_KEYS` | Per-app keys `aj_assistant:<key>,calibre:<key>` (32+ chars each). A malformed entry is skipped, with the reason in the log and on the dashboard (never any part of a key); the other apps keep working | no valid entry → 503 |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY` | Provider keys | none → provider skipped |
| `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY`, `MOONSHOT_API_KEY`, `ZAI_API_KEY`, ... | Any other company in `providers.json` (`keys`) | not loaded |
| `OPENROUTER_API_KEY_2`, `DEEPSEEK_API_KEY_2`, ... | A second account at such a company, used when the first turns a call down | one account |
| `AJ_LLM_<PROVIDER>_BASE_URL` | A company's address. Needed for Azure, Amazon Bedrock, Cloudflare and Databricks, where it is your own (`base_url_example`) | from `providers.json` |
| `AJ_LLM_APP_MODELS` | `{"calibre":"private","quadrahelm":"compare"}`: which models each app may use. Added to the built-in rules; unreadable → every app on private | built-in rules above |
| `AJ_LLM_AUTO_PROVIDERS` | Companies the Layer may pick by itself for an app on private models | `openai,anthropic` |
| `AJ_LLM_OPEN_TO_PROVEN` | Whether a proven OpenRouter model may also answer such an app. `off` to stop it | `on` |
| `AJ_LLM_SECOND_KEY_FIRST` | Companies whose second key (`<KEY>_2`) is used first, with the first key as its backup. `none` to use the first key first | `openrouter` |
| `AJ_LLM_OFF_PROVIDERS` | Companies not called directly, even with a key set. `none` to use every company with a key | `qwen,moonshot,zai` |
| `AJ_LLM_BACKUP_PROVIDERS` | Private companies used for a private call only when those have all failed. `none` for no backup | `openrouter` |
| `AJ_LLM_PRIVATE_PROVIDERS` | Companies you confirm as private, such as `mistral` once its training switch is off | none |
| `AJ_LLM_CUSTOM_PROVIDERS` | `{"name":"https://host/v1"}`: other OpenAI-compatible services | none |
| `AJ_LLM_SELECTION` | `routed` (evidence and price) or `ordered` (fixed provider order) | `routed` |
| `AJ_LLM_STRATEGY` | `best_value`, `cost_efficient`, `quality_first`, `balanced`, `latency_sensitive` | `best_value` |
| `AJ_LLM_WRONG_ANSWER_USD` / `AJ_LLM_SECOND_USD` | For `best_value`: what a wrong answer, and a second of waiting, count as | 0.05 / 0.0005 |
| `AJ_LLM_MIN_QUALITY` / `AJ_LLM_MIN_SAMPLES` | Accuracy bar (lower bound) and graded answers needed | 0.8 / 30 |
| `AJ_LLM_EXPLORE_RATE` | Share of calls that try an untested model first | 0.05 |
| `AJ_LLM_CATALOG_PATH` / `AJ_LLM_DISABLED_MODELS` | Own catalogue file / switch models off | built-in / none |
| `AJ_LLM_PERSONAL_DATA_PROVIDERS` | Providers approved for personal data (ADR-025) | `openai` |
| `AJ_LLM_CODE_PROVIDERS` | Providers approved for private source code (`data_class: "code"`). Separate from personal data | same as `AJ_LLM_PERSONAL_DATA_PROVIDERS` |
| `AJ_LLM_SPEND_LIMITS` | `{"openai":20,"anthropic":50}` USD per month | no limit |
| `AJ_LLM_APP_BUDGETS` | `{"aj_assistant":320,"calibre":420}` USD per month for each app. Raises an alert on the dashboard; never blocks a call | no budgets |
| `AJ_LLM_APP_WEEKLY_LIMITS` | `{"quadrahelm":250}` USD per week (from Monday, UTC) for each app. **Stops its calls** once the next one might not fit: `402` with `app_limit` (`429` on `/v1/responses`). An amount that can't be read counts as 0. An app reads its own with `GET /v1/limit`. Needs `AJ_LLM_STATE_REDIS_URL` to survive a restart | no limits |
| `AJ_LLM_DAILY_ALERTS` | `{"caliber_qa":20}` USD for each app in one day (UTC). Raises one alert that day; never blocks a call. `0` switches one off | `caliber_qa` 20 |
| `OPENROUTER_MANAGEMENT_KEY`, `OPENROUTER_MANAGEMENT_KEY_2`, `OPENAI_ADMIN_KEY`, `ANTHROPIC_ADMIN_KEY` | Read the account's balance, limit and spend for the dashboard and alerts. Never used for a call | those figures say which key they need |
| `AJ_LLM_CALL_LOG_DAYS` | Days each call's row is kept, 1 to 400. About 0.7 KB a call | 30 |
| `AJ_LLM_KEY_NOTES` | JSON notes shown beside each key, such as `{"qa": "Code review on GitHub"}` | none |
| `AJ_LLM_BRAIN_USD_PER_DAY` | Most the brain may spend a day on checks and self-tests. 0 switches them off | 0.50 |
| `AJ_LLM_ALERT_URL` | https webhook for alerts, Slack-compatible | no alerts |
| `AJ_LLM_WATCH_URLS` | Addresses of other copies of the Layer to watch, with commas between them. Needs `AJ_LLM_ALERT_URL` | none |
| `AJ_LLM_LOW_CREDIT_USD` | Dollars left at a company that count as low | `10` |
| `AJ_LLM_STATE_REDIS_URL` | Share credit, health, evidence and usage history across replicas and restarts | in-memory |
| `AJ_LLM_STATE_REDIS_MOVE_TO` | Another Redis to copy that history to, once, and then use | none |
| `AJ_LLM_STATE_FROM_ENVIRONMENT` | With the setting above: copy only what this environment has learned about models, never its spend or limits, and keep it as this service's own. `staging` lets production start from what staging learned | copies all, unchanged |
| `AJ_LLM_ADMIN_KEY` | Owner key for the dashboard, its endpoints and the reset endpoint (32+ chars) | all of them off (503) |
| `AJ_LLM_PROVIDER_ORDER` | Loads only these companies, in this order for `ordered` mode | every company with a key |
| `AJ_LLM_<PROVIDER>_MODEL_<TIER>` | `ordered` mode only | cheapest in the tier |

Generate a key: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

**The catalogue needs care.**
- Anthropic prices were checked against Anthropic's pricing page on 2026-11-25.
- `gpt-6.1-terra` was corrected to $1/$5 on 2026-12-28. OpenAI model IDs (`gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-6.2-astra`) are marked `price_verified: false`. Confirm them (roadmap D4) before relying on OpenAI cost ranking.
- OpenRouter prices were read from its live list on 2026-12-28. Other prices added that day come from the LiteLLM list and are marked `price_verified: false`, except DeepSeek's.
- An unknown model ID doesn't break anything. The gateway falls through to the next model.

## Short limits on Claude

Claude's thinking counts towards `max_tokens`. Below 2,048 it gets 1,024 more to think in and thinks at low effort unless the call sets `effort`, on `/v1/complete` as on `/v1/responses`. A short limit used to leave nothing for the answer.

## Going live (each step needs owner approval)

The current steps are in [PRODUCTION.md](PRODUCTION.md). These were the first ones.

1. Merge this PR.
2. Staging:
   - Set the variables on the Render staging service, including a Redis URL so evidence persists.
   - Move the service off the free plan.
   - Deploy.
   - Run `python -m aj_llm_layer.gateway.smoke`, which spends a few tokens per provider.
3. Decide on personal data: keep Anthropic for non-personal data only, or add it to `AJ_LLM_PERSONAL_DATA_PROVIDERS` once a DPA is in place (this amends ADR-025).
4. Point AJ Assistant's calls at `LLMClient` behind a feature flag, staging first. AJ's own model gateway has a hard-coded OpenAI-only rule for sensitive data, which needs the same decision.
5. Production deploy and switch-over.

## Not yet built

- Images and audio.
- Reusing answers to repeated prompts. It would mean keeping replies, which the Layer never does.
