# Development record

Implementation notes, experiment results and operational history moved from
README on 20 December 2026. This preserves the previous detail for contributors
without making it the project's introduction.

For the current product summary, read [README](README.md). For the maintained
macOS pilot setup, read [SETUP](SETUP.md). The [project plan](PROJECT_PLAN.md)
explains the roadmap and evaluation gates.

The record below contains successive development snapshots. Statements such as
"not yet" and "the next change" describe their original point in development;
later results may supersede them. Historical commands are reference material,
not a request to repeat evaluations, spend money or contact services. Local
`docs/` guides and run artifacts mentioned below remain ignored and are not
available in a GitHub clone.

## Find a topic

- [Library foundation](#historical-implementation-overview)
- [Release selection](#local-release-selection)
- [Selected-release keyword search](#selected-release-keyword-search)
- [Offline hybrid search](#offline-selected-release-hybrid-search)
- [Local query encoding](#local-query-encoding-adapter)
- [Single-filing checkpoint](#offline-single-filing-retrieval-checkpoint)
- [Evaluation materials](#evaluation-materials)
- [Prototype history](#local-prototype-status)

## Historical implementation overview

The evaluation and source-audit milestone is complete. The local Telegram Q&A prototype in `marketlens_bot/` has returned its first checked calculation through Telegram. This verifies one answer path, not general answer quality or production readiness. There is no production ingestion service, price dataset, or forecast backtest yet.

The development results support the private Telegram prototype, with remaining answer-validation failures handled explicitly. This is not a production-readiness or general accuracy claim. Scheduled news/event monitoring, alerts, new-company ingestion, and forecasting are deferred. The selected local vector database is Weaviate; the prototype retains the evaluated application-side lexical/dense fusion. The existing local encoder and cache remain fixed pilot inputs.

Implementation of a separate newer-filings library has begun in
`marketlens_ingest/`. Its current offline foundation creates source/version
identities, derives passages, plans SEC URLs, parses supplied recent SEC
submissions metadata as unverified discovery leads, and identifies embedding windows.
It can retain supplied metadata and selected primary-document bytes as a
recheckable local intake. A separate encoding helper can call the supplied
local encoder for cache-missing windows. A supervised synthetic run of the
cached encoder completed with 12 windows, verified cache reuse and about 504 MiB
worker peak RSS. That small sample does not establish real-filing capacity.
A bounded SEC transport can fetch only a caller-supplied list of structured
requests when explicitly invoked; its software checks use mocked responses.
Two separately approved manual requests have now saved one IREN submissions
snapshot and one selected primary HTML filing locally. No CLI executes those
requests yet. Local release records
and selection are available as Python helpers; newer-filings service publication
and Telegram integration remain unfinished.
An in-memory draft records source observations and passage/window hashes; it
can be staged in a separate private directory and rechecked against supplied
bytes and the window plan, but cannot be activated. Experimental extractors
record table/row/cell and XBRL context/unit candidates without validating
visibility, financial facts,
periods or citations. A separate helper can link matching context/unit IDs
within one document, but those links are not verified financial facts. A
strict XML helper can check a limited set of company identifiers, periods and
units; it does not establish that a reported number is correct. A
collection planner can compare a supplied snapshot against cached vectors; it
does not itself contact Weaviate or make a release ready. A separate read-only
adapter can request a local operational collection snapshot when invoked; it
can also request scoped vector candidates, but cannot create a collection or
write vectors. The draft index checks those candidates against the local plan;
it is not connected to the bot.
The fixed pilot continues to be the only runtime corpus.
Each batch accepts at most three supplied records. An offline helper can combine
verified batches into a larger draft, subject to an 18 MB combined raw-byte
limit. A private staging helper can save and reload that draft. An offline
bridge can run keyword search or a local hybrid reference over explicitly selected
source versions. The hybrid reference uses supplied vectors and a supplied
collection snapshot; it does not query Weaviate. A separate local lifecycle can
seal and select one staged draft, while keeping answer permission false.
Another draft-only helper can use a supplied read-only Weaviate reader for the
same selection; it has not been checked against the running service.
Offline draft-only keyword and dense-reference searches can return source-linked
evidence leads from supplied documents and vectors; they are not connected to
Telegram or answer generation. A draft hybrid ranker can combine keyword leads
with verified read-only Weaviate candidates. A minimal draft evidence envelope
checks source metadata and exact quotes, but table-aware packing and answer
validation are not implemented.

To print an example SEC metadata plan without a network request or filing
download, use:

```bash
python3 -m marketlens_ingest plan-discovery --ticker IREN --form 10-K \
  --from-date 2025-01-01 --to-date 2025-12-31
```

The command does not authorize or execute collection. The transport has offline
URL, deadline, retry and byte-limit checks. One metadata and one HTML acquisition
have succeeded under a tightened one-attempt profile; broader live compatibility
and real-filing resource checks remain unverified.

**Stage 1 — software rules and local resource measurement:** to repeat the
synthetic-only encoder check using the existing pinned environment:

```bash
python3 -m marketlens_ingest resource-check \
  --python evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
```

This loads the cached model without downloading it, uses temporary synthetic
vectors, and makes no SEC, Weaviate or paid API request. Defaults: 120 seconds
wall time, 60 seconds worker CPU, a sampled 2 GiB worker RSS threshold, a sampled
10 MB temporary-file threshold, a 5 MB logical cache cap and at most 64 windows.
Process-memory measurement must be available; the supervisor stops if it is
not. RSS/directory sampling can miss short spikes. The command reports JSON
and removes temporary files. It does not assess retrieval or answer quality.

### Local release selection

`marketlens_ingest/lifecycle.py` adds Python helpers for one staged draft of
one to three supplied source records. `publish_release()` rechecks the retained
HTML, source observations, passages/windows, encoder identity, cached vectors
and every member of a supplied collection snapshot. It seals a hash-named JSON
record in `releases/` without selecting it. `verify_release()` repeats those
checks. `select_release()` explicitly updates one `active.json` containing both
active and previous release hashes; `read_selected_release()` rechecks the
active target, and `rollback_release()` rechecks only the retained immediate
previous target before switching back. All five require supplied source/cache/
snapshot inputs and a logical draft-byte limit. No function grants answer permission.

Publication and selection share the staging lock. Metadata is never overwritten
by the API. Files are flushed before publication; the pointer is replaced
atomically and its directory is flushed. `SelectionUncertainError` means the
pointer is visible but durability was not confirmed: reread it with inputs for
the visible active release, then explicitly reselect that ID to retry the
directory flush. Do not assume the old pointer survived. Missing/corrupt state
is refused rather than reset; retained data is never deleted automatically.

Use existing private, owned directories with absolute paths containing no
symlink components (including ancestor aliases). The lifecycle also rejects
hard-linked/non-private files, unexpected staged files, invalid hashes, and
paths overlapping the fixed pilot. It opens files relative to pinned directory
handles. Hashes detect inconsistent contents; they do not authenticate against
an owner rewriting the entire store. Up to 128 release records or interrupted
record temporaries, each at most 8 MB, may be retained; this is a logical bound,
not a filesystem quota. Combined-draft publication, CLI wiring, collection
writes, live snapshot freshness, physical crash/reboot testing, filing-scale
resources, newer-filings answers and Telegram integration remain unverified or
unimplemented. The fixed pilot remains 12 documents, 3,922 passages, 8,279 cached
windows and 21 development questions. Complete the newer-filing path and make
a separately verified release available through bot retrieval before the
bounded LangGraph/LangChain milestone for on-demand routing, evidence checks,
answer/calculation selection and citation validation. This is a deliberate
learning and portfolio objective as well as a product milestone. The current
bot remains a direct one-pass flow; neither framework is integrated yet.
Monitoring and alerts remain a separate later workflow.

**Stage 1 — software rules:** from the repository root, the focused synthetic
checks use temporary directories, fake vectors/tokenization and fake snapshots:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_release test_ingestion_staging \
  test_ingestion_collection test_ingestion_lifecycle -v
```

The assistant ran these 33 checks successfully. They make no SEC, Weaviate,
Telegram, embedding-model or paid-provider request. Independent code review
found no reproducible blocker. This is local software evidence, not Stage 2
retrieval quality or Stage 3 answer readiness. No Stage 3 command was run for
this step; there is no newer-library answer harness yet. The existing pilot
fake-provider command remains `PYTHONPATH=tests python3 -m unittest test_bot_answer test_bot_generation -v`;
it does not validate the new release path. Stop at that later answer gate before
running it or proposing any live generation.

### Selected-release keyword search

`marketlens_ingest/retrieval.py` now connects local selection to keyword
evidence. Opening `SelectedReleaseKeywordSearch` privately copies bounded
supplied source records and verifies the active release, staged files, vectors
and supplied collection snapshot under the existing lifecycle lock. It keeps
the exact verified draft in memory. Searches choose one company and optionally
explicit source-version IDs or a filing accession, then return matching passages,
source URLs/dates/locators and the pinned release/collection/scope identities.
The existing keyword ranking and minimal evidence checks are reused.

An open A session intentionally keeps using its verified A copy after selecting
B or rolling back. Explicitly open a new session to follow the current
selection. Caller input or result mutations cannot alter the private copy;
changing the supplied encoder identity is rejected. Missing or tampered disk
inputs prevent a new session from opening. Searches use the loaded source copy,
so later disk changes do not silently change an existing session's evidence.
Opening and searching do not modify release selection or source/cache files.

The complete returned envelope, including release/collection/scope metadata and
both hashes, is limited to 16,000 bytes. No matches returns empty evidence;
invalid input raises an error. Answer permission stays false and table context
remains unverified. There is no CLI/bot connection, period filter, automatic
latest-filing resolution, vector ranking, collection query or generated answer
in this bridge. The session supports the current single-draft limit of three
source records and 5,000 windows, with at most 100 KB of flat primitive source
metadata per record. Real capacity, latency, source support and retrieval quality
remain unmeasured; the supplied snapshot is not live collection freshness proof.

**Stage 1 — software rules:** from the repository root:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_lifecycle test_ingestion_lexical \
  test_ingestion_evidence test_ingestion_retrieval -v
```

The focused synthetic run passed 37/37, including 14 new bridge cases. It uses
temporary directories, fake tokenization/vectors and fake snapshots. No SEC,
Weaviate, model, Telegram, broad evaluation or Stage 3 request ran.

### Offline selected-release hybrid search

`SelectedReleaseHybridSearch` is an opt-in companion to the keyword session.
Its opening verifies the selected release and privately retains the text and
the exact parsed cache vectors together. Existing sessions stay on their opened
release across selection or rollback; reopen to follow the current pointer.
The keyword-only API and result bytes are preserved, and it retains no vectors.

Each hybrid request supplies the question and an exact three-field query
envelope: `question_sha256` (literal UTF-8 question), `encoder_sha256` (canonical
encoder identity) and `vector` (384 finite, L2-normalized values). The bridge
checks the identities and makes an immutable float32 vector copy before either
search arm. This supplied-vector method performs no query encoding. These declared hashes check byte
consistency; they do not prove a real model produced the vector or that it
captures the question's meaning. The current tests supply synthetic vectors.

Both arms use the same explicit company/source-version/accession scope.
Keyword search takes up to 50 passages; local cosine search scores all eligible
windows, takes the maximum per original passage, then takes up to 50 passages.
The existing weighted reciprocal-rank fusion combines them with 0.75 keyword /
0.25 dense weights and lexical floor 3, returning at most the requested 3–10
passages. Those weights are ranking settings, not probabilities. Conflicts or
invalid inputs raise errors without a silent fallback. Vector similarity still
ranks weak candidates; it does not establish relevance or answer support.

The source-linked evidence envelope includes release, collection, scope,
question/encoder/vector hashes and ranking policy before hashing and enforcing
the whole 16,000-byte limit. Answer permission remains false and table context
remains unverified. Searches do not reread source/cache data or contact Weaviate.
The existing three-record/5,000-window limits remain; retained-vector memory,
filing-scale latency, real retrieval quality, live collection freshness, real-filing
query encoding and answer readiness remain unverified or future work.

**Stage 1 — software rules:** from the repository root:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_lifecycle test_ingestion_dense test_ingestion_hybrid \
  test_ingestion_retrieval test_ingestion_selected_hybrid -v
```

The focused synthetic run passed 46/46, including 14 new selected-release hybrid
cases. A saved 3,486-byte keyword result remained byte-identical after the
refactor. These checks do not measure semantic retrieval or answer quality.
No live service/model, broad evaluation or Stage 3 generation ran.

### Local query-encoding adapter

An already opened `SelectedReleaseHybridSearch` now also offers
`search_with_local_query(ticker, question, *, version_ids=None, accession=None,
period=None, limit=10, max_bytes=16000)`. It uses the same supplied encoder whose
identity was checked when the session opened. It does not construct a model.

1. Check the question, company/source scope, result limit and minimum complete
   evidence-envelope size before inference. Unsupported periods still fail.
2. Check the encoder's pinned identity and token capacity. Tokenize the literal
   question: it must be nonempty, valid UTF-8, at most 2,000 bytes, and fit the
   pinned token capacity. No shortening, rewriting or truncation occurs.
3. Call the supplied encoder's `encode_query(question)` once. Recheck identity
   and capacity around tokenization and inference; errors propagate without a
   model or keyword fallback.
4. Validate the 384 finite, L2-normalized values and copy them to immutable
   float32. Bind that vector to the literal question and pinned encoder hashes.
5. Pass the automatic query envelope to the existing supplied-vector `search()`.
   Ranking, source scope, provenance, whole-result byte cap and false answer
   permission remain the same. Old sessions stay pinned until explicitly reopened.

`encoding.encode_local_query()` handles steps 2–4 without saving a query cache
or changing passage vectors. The old keyword and supplied-vector APIs remain
available. Identity checks require a trustworthy supplied implementation; they
do not prove model honesty or semantic relevance. The adapter repeats some
tokenization/source checks to reuse existing safety rules; it claims no speedup
and imposes no inference CPU/time/memory limit.

**Stage 1 — software rules:** repository root, `python3`:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_encoding test_ingestion_lifecycle test_ingestion_dense \
  test_ingestion_hybrid test_ingestion_retrieval \
  test_ingestion_selected_hybrid test_ingestion_query_encoding -q
```

The focused run passed 64/64, including 14 new fake-encoder cases. It checks
automatic/manual evidence byte equality, input boundaries, pre-inference
rejection, identity/capacity mutation, invalid vectors, scope, pinning and no
local writes. All documents, vectors and collection snapshots are synthetic;
temporary directories hold the release/cache fixtures. That initial adapter
step loaded no real encoder; the separate bounded check below now covers a
small real-encoder sample. Retrieval quality and newer-filing answer readiness
remain unverified. Stage 2/3 have not run for this step;
the newer-library answer-generation gate has not been reached. Telegram and
the fixed pilot remain separate.

### Supervised real-encoder query smoke check

`query-smoke-check` is a separate opt-in check. It loads the verified cached
encoder once and uses only one fictional HTML document and three fixed
synthetic questions. In a resolved private temporary directory it encodes
passages, verifies warm-cache reuse, builds a fake collection snapshot and
publishes/selects a temporary release. Each question then goes through direct
encoding plus supplied-vector search and through the text-query adapter.
Complete result bytes must match. Five invalid requests must stop before query
inference; source/cache/selection inputs and source-window call counts must
stay unchanged. Answer permission remains false throughout.

**Stage 1 — software rules:** repository root, `python3`, fake-only controls:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_resources test_ingestion_encoding test_ingestion_lifecycle \
  test_ingestion_selected_hybrid test_ingestion_query_encoding \
  test_ingestion_query_smoke -q
```

This passed 63/63, including 11 new runner cases. The old `resource-check`
keeps its existing defaults/schema; new smoke limits cannot exceed the caps
below. A missing/malformed/inconsistent report or failed cleanup cannot pass.

**Stage 1 — software rules and local resource measurement:** actual command:

```bash
python3 -m marketlens_ingest query-smoke-check \
  --python evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python \
  --wall-seconds 120 --cpu-seconds 60 --max-rss-mib 2048 --max-windows 16
```

The single approved run passed on 2026-12-20. It used 12 passages/windows from
7,252 fictional HTML bytes. All three question pairs matched; exactly six
query calls ran, all five invalid requests were rejected, warm reuse encoded
zero windows, and all temporary files were removed.

| Measurement | Observed | Limit/check |
|---|---:|---|
| Worker wall time | 6.390 s | 120 s supervisor deadline |
| Worker CPU | 2.586 s | 60 s OS limit and reported CPU check |
| Worker sampled/high-water RSS | 493 MiB | 2 GiB sampled threshold and post-run peak check |
| Final temporary bytes | 171,252 | 10 MB live sampled threshold; final size is not peak |
| Synthetic vector cache | 110,869 bytes | 5 MB logical limit |
| Passage windows | 12 | At most 16 |
| Evidence per question | 5,264 bytes | At most 16,000 |

The worker also uses a 1 MB OS per-file limit and one Torch thread. RSS/disk
sampling may miss brief spikes and is not a hard quota. Offline model settings
and Python socket blocking cover loading and the full exercise; this is not an
OS network sandbox. No SEC, service, Weaviate, provider or Telegram call occurs.
Required process-memory counters were unavailable in the default sandbox, so
the real run used approved OS-counter access without weakening limits.

The small JSON report and source/command manifest are retained under ignored
`docs/resource-checks/query-encoder-2026-12-20-v1*.json`; synthetic release/vector
files are gone. This checks compatibility on one tiny sample. Real filing-scale
resources, semantic retrieval quality, live collection freshness, financial
fact/table validation and answers remain unverified. Stage 2/3 did not run.

### Offline single-filing retrieval checkpoint

Two separate opt-in commands now prepare a future trial on one supplied real
primary filing: `filing-preflight` and `filing-retrieval-check`. This increment
was verified with fake encoders and synthetic files only. The IREN 8-K filed
on 1 December 2026 and matching metadata have since been saved locally under
separate request approvals. Its selection file, real preflight and Stage 2
execution remain pending; no real model has run on this filing.

Preflight checks exact HTML/metadata/selection bindings, plans the complete
draft and returns a hash-bound passage catalog without vector inference.
Oversized inputs stop before encoding. Retrieval requires a source-review
attestation and three questions bound to that catalog: two supported narrative
cases with exact reference quotations and one unsupported case. It creates a
temporary selected release from a fake collection snapshot, compares keyword
and hybrid evidence in the same source scope, then scores reference coverage
after all searches. Reference annotations never enter ranking or packing.

The report separates ranked passage presence, packed passage retention,
exact-quote retention and source metadata retention. Unsupported questions
always require manual support review. Execution PASS means integrity/resource
checks completed; retrieval quality stays `not_established` and answer
permission stays false. No running Weaviate service or bot is connected.

The initial caps remain: 1 MB each for HTML/metadata, 16 KB each for selection/
questions, 16 complete windows, 120 s worker wall, 60 s CPU, 2 GiB sampled RSS,
10 MB sampled logical temporary bytes, 5 MB logical vector cache and 16,000
bytes per evidence result. Preflight may load the cached encoder/tokenizer;
it does not perform vector inference. CPU/per-file limits use OS controls;
RSS/disk sampling can miss spikes and excludes filesystem allocation overhead.
Inputs and implementation hashes are checked again after the worker, and
temporary cleanup is checked after context exit. Sources remain unchanged.

**Stage 1 — software rules:** repository root, fake-only controls:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_ingestion_filing_checkpoint test_ingestion_intake test_ingestion_resources \
  test_ingestion_query_smoke test_ingestion_selected_hybrid \
  test_ingestion_retrieval test_ingestion_encoding -q
```

The focused run passed 72/72, including 17 new checkpoint cases. Existing
synthetic-check defaults and retrieval/release behavior remain unchanged.
The local walkthrough at `docs/filing-checkpoint.md` describes the required
selection/questions schemas and future Stage 1 preflight and Stage 2 commands.
Prepare the exact source selection and review references before Stage 2. Stage 3 has
not been reached; financial facts/tables, source authenticity, real-filing
resources and semantic quality remain unverified.

### Selected real-input checkpoint — 20 December 2026

The selected source is IREN's 1 December 2026 8-K, accession
`0001140361-26-046374`, primary document `ef20086906_8k.htm`. The separately
approved acquisitions used one GET each, zero retries, verified HTTPS, no
redirects or compression, a 1,000,000-byte accepted body cap plus one probe
byte, and 60-second per-URL/batch limits. The saved submissions JSON is 55,486
bytes; the saved HTML is 47,550 bytes. Their local receipts retain hashes,
source URLs, acquisition times and limits without the private User-Agent.

Original bytes, receipts, attempt guards, local guides and resource reports
remain ignored under `docs/`; the cached model and fixed pilot remain ignored
under `evaluation/filing_corpus/local/`. They are not included in Git and must
be retained separately when moving to another checkout. The identifying
User-Agent is configured outside the repository in a private local file.

The next proposed step is to verify the local inputs, create their exact
`selection.json`, and run the existing bounded offline preflight. The user
deferred that execution at this checkpoint. The filing body has not been
reviewed or tokenized; window fit and relevance remain unknown. No real-filing
preflight, Stage 2 retrieval, Stage 3 generation, live collection write or
Telegram integration has occurred for the new library. Answer permission
remains false.

## Evaluation materials

- [Q&A benchmark](evaluation/qa_benchmark.jsonl): 30 questions with reference answers, citations, periods, units, and calculation rules.
- [Historical event catalog](evaluation/forecast_events.csv): 36 event clusters for later forecast evaluation.
- [Evaluation protocol](evaluation/forecast_protocol.md): scoring, point-in-time rules, and 5-session and 20-session forecast horizons.
- [Source audit](evaluation/source_audit.md): observed source coverage, constraints, open decisions, and verification notes.
- [Filing Q&A evaluation](evaluation/filing_corpus/README.md): the fixed SEC pilot, retrieval comparisons, and answer checks.
- [Project plan](PROJECT_PLAN.md): product goals and planned build sequence.

The event catalog has no price labels yet, so forecast performance has not been evaluated. The Q&A benchmark is a frozen test set; it is not the live document corpus used by a future retrieval system.

## Project principles

- Cite evidence and identify the company, reporting period, units, and source version.
- Keep reported facts distinct from interpretation and calculations.
- Preserve publication and observation times so historical evaluations do not use later information.
- Report missing evidence and forecast uncertainty clearly.

MarketLens is being built to learn about RAG, evaluation harnesses, agentic workflows, and related AI engineering tools. The project plan keeps the implementation choices open until source constraints are better understood.

## Hybrid retrieval

For filing questions, MarketLens is evaluating a search approach that combines
exact wording with meaning-based matching. The goal is to find relevant filing
passages while preserving financial labels, reporting periods, units and source
citations in the evidence given to an answerer.

The evaluated approach is being connected to the private prototype through a
local Weaviate collection. Its import uses the existing cached windows; the bot
must pass the development parity check before it will poll Telegram. Evidence
coverage and answer quality are measured separately. Native Weaviate hybrid
search and adding companies are future work.

## Local prototype status

The user reported that the offline software checks passed: 23 state, Telegram,
Weaviate-index and readiness checks, plus five routing, citation, abstention and
fake-provider checks. The pinned Weaviate 1.40.3 image is running locally, and
the cache-only bootstrap confirmed all 8,279 existing cached windows. The user
then reported that Weaviate matched all 21 development retrieval cases after
the dense check was narrowed to the actual top-50 candidate list. This verifies
retrieval and evidence-pack parity for those cases, not answer correctness or
performance. One focused software regression test for that cutoff was added
after the earlier test runs; the user then ran it and reported that it passed.
Live OpenAI generation is enabled in the code. The user ran the activation
checks successfully; earlier live Telegram explanation attempts reached the output
limit, and a later user-triggered question returned a cited AI explanation.
This is one example, not a general answer-quality evaluation. It requires an API
key, a usable Chrony installation, and fresh reply-bound `/ai confirm v4`
consent. Otherwise questions use checked local calculations or cited filing
excerpts. The prototype uses a private sender and chat allowlist and a local
SQLite ledger. It keeps no question or answer text in that ledger.

The GPT-6 Luna adapter now makes one Responses request per attempt and reserves
for up to 40,000 input and 25,000 output tokens before sending. This uses the
32 KB request limit plus an 8,000-token formatting allowance; at the configured
conservative rates it reserves $0.0265 per attempt. A citation retry is allowed
only if the first settled cost leaves room for another full reservation within
the approved $0.03 per-answer cap. This is a local byte-based estimate,
not an OpenAI tokenizer guarantee. The $5 monthly cap is unchanged. The real
HTTP transport is enabled in code. The runtime provider factory returns no
provider if the API key, Chrony, or verified TLS setup is unavailable, so local
answers remain usable. AI notice version 4 revokes older AI consent when state
is opened while retaining privacy consent and budget records.
The user previously ran 42 Stage 1 software checks and 10 Stage 3 fake-provider
answer checks after the budget change. The newer Stage 1 run below also covers
the clock adapter and v3 consent migration.

An authenticated clock adapter supports both a separate readiness check and
the guarded provider construction path. It runs Chrony once in query-only mode
against Cloudflare's NTS service,
accepts only a parsed offset within one second, and never adjusts the Mac clock.
The check sends no question or filing excerpt, but Cloudflare can see the Mac's
internet address. One authenticated source does not independently prove that
the source's time is accurate. The runtime provider factory connects
`ChronyNTSClock` to `ClockGuard` when configured. A time sample is requested
only when an opted-in provider begins dispatch, not when the bot starts.

Install Chrony yourself, then run this standalone clock-service check from the
repository root. It is a time-only smoke check, not Stage 1, 2, or 3:

```bash
brew install chrony
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
MARKETLENS_CHRONYD_PATH="$(brew --prefix chrony)/sbin/chronyd" \
  PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot clock-check
```

A pass means Chrony completed its authenticated NTS check and estimated the
Mac's clock offset at no more than one second. A missing executable, network
failure, malformed response, or larger offset fails closed. The command neither
sets the system clock nor contacts Telegram, Weaviate, or OpenAI.
Chrony gets up to 15 seconds to obtain a sample; the wrapper allows 17 seconds
for it to exit.
Chrony's [`-Q` mode](https://chrony-project.org/doc/4.9/chronyd.html) reports
the offset without adjusting the clock; Cloudflare's
[NTS documentation](https://developers.cloudflare.com/time-services/nts/)
describes the TLS key
exchange and authenticated time packets used by this configuration.

After that, run **Stage 1 — software rules** for the new clock adapter and the
consent, state, and provider contracts. This uses a fake Chrony process and
makes no time-service, Telegram, or OpenAI requests:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_bot_trusted_clock test_bot_state test_bot_telegram test_bot_provider -v
```

The user ran this clock check successfully with an estimated offset within one
second and then ran the Stage 1 command above; all 50 tests passed before the
runtime factory was added. They cover the clock adapter, consent migration,
state ledger, Telegram rules, and existing fake-provider safeguards. They do
not call Telegram or OpenAI. The earlier Stage 3 fake-provider answer run
passed 10 checks before the runtime-factory integration test. Later the user
ran four focused Stage 1 factory checks and one Stage 3 integration check; all
passed with fake clocks/transports and no live OpenAI request.

The next safety change asks OpenAI for the standard service tier explicitly and
checks the returned tier before settling a reservation. After a response, a
separate clock check verifies that the request began and finished in the same
Singapore month. If the month or charge is uncertain, its reservation remains
and counts against every month's available local budget. `/budget` shows that
global unresolved total. The user ran 53 Stage 1 and four Stage 3 checks for
these safeguards; all passed. The later live-activation changes need the
user-run checks below.
The reservation uses a byte-based token estimate and dated prices; it cannot
guarantee the final OpenAI bill if actual usage, rates, or service tier differ
from the assumptions.

**Stage 1 — software rules** (budget, clock and Telegram behavior; local fakes):

```bash
PYTHONPATH=tests python3 -m unittest test_bot_provider test_bot_state test_bot_telegram -v
```

The activation also adds a cited local fallback when an OpenAI explanation
fails. Because `answer.py` is part of the parity identity, rerun **Stage 2 —
retrieval evidence** once before restarting the bot. Stop any running bot with
Ctrl-C first; keep Docker Desktop open. This uses the same 21 development
questions and existing vectors, and makes no OpenAI request:

```bash
set -a
. "$HOME/.config/marketlens/weaviate.env"
set +a
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
docker compose --env-file "$HOME/.config/marketlens/weaviate.env" up -d weaviate
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot parity --split development
```

The user ran these activation checks: 59 Stage 1 checks passed, all 21 Stage 2
development parity cases matched, and 15 Stage 3 checks passed. Those checks made no
live OpenAI request. A later user-triggered question returned a cited explanation.

**Stage 3 — answer generation** (fake-provider answers and citations):

```bash
PYTHONPATH=tests python3 -m unittest test_bot_answer test_bot_generation -v
```

The user has now shared a live Telegram response for IREN FY2025 revenue:
USD 501.023 million, period FY ended 2025-06-30, US GAAP, cited to the IREN-S1
10-K. The response included the corrected selected-filing coverage date
(2025-08-28). This confirms one local calculation, source citation and coverage
display path. It does not verify broad natural-language explanations, which
remain unavailable without an answer provider.

The bot process expects `WEAVIATE_API_KEY`, `MARKETLENS_TELEGRAM_TOKEN`,
`MARKETLENS_CHAT_ID`, and `MARKETLENS_SENDER_ID` in its environment. The local
Weaviate key is stored outside the repository in the owner-only file
`~/.config/marketlens/weaviate.env`; load it into a shell with the commands
below. Never paste keys or tokens into issue reports or test output. State
defaults to `~/.local/share/marketlens`; set `MARKETLENS_STATE_DIR` to select
another owner-only directory.

The current code expects the existing pilot release and 128-token cache under
`evaluation/filing_corpus/local/`, with the pinned experiment virtual
environment described in the filing-corpus README. It refuses to encode the
passages again if the cache is missing. Weaviate's image is pinned in
`compose.yaml`, binds to `127.0.0.1`, requires an API key, and keeps its data in
a named volume. Cache import and the 21-case development parity have been
verified with Docker and the local model environment. The user-run Mac benchmark
passed startup, retrieval, queue and sampled-memory gates; its limitations are
recorded in the learning log. Holdout regression remains a separate optional
check and is not a substitute for the fixed development parity.

From the repository root, load the private key file, start Weaviate, then use
the existing experiment interpreter:

```bash
set -a
. "$HOME/.config/marketlens/weaviate.env"
set +a
docker compose --env-file "$HOME/.config/marketlens/weaviate.env" up -d weaviate
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot bootstrap
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot parity --split development
```

The bootstrap imports cached vectors only and refuses a mismatched collection.
The parity command compares the same 21 development questions with the local
control and records a content-free result. It checks vector scores, passage
ranking and bounded evidence packing; it does not measure answer correctness.
The nine exposed holdouts can be checked separately with
`PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot parity --split holdout`;
they are regression checks, not a blind evaluation. Do not interpret parity as
answer quality.

The authenticated clock module does not change retrieval code or the inputs to
the saved parity identity, so the already reported 21/21 result remains the
relevant Stage 2 evidence; do not rerun it for this clock-only change.

### Measure local prototype readiness

The performance benchmark uses only the saved query-only projection from the
fixed 21-question development run. It does not load answer labels, rebuild the
corpus, re-encode passages, write vectors, call Telegram, or call OpenAI. It
restarts Weaviate five times and starts a fresh app worker each time; host OS
caches remain warm. The worker uses a temporary SQLite state directory and
removes it when done. The named Weaviate volume is preserved. Stop the polling
bot with Ctrl-C before running it. Keep Docker Desktop open and the Weaviate
service started.

From the repository root:

```bash
set -a
. "$HOME/.config/marketlens/weaviate.env"
set +a
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot.perf_benchmark \
  --cold-starts 5 --repetitions 30
```

Before the Docker measurement, run **Stage 1 — software rules** for the
query-only input guard, p95 calculation, memory cap, and balanced queue schedule:

```bash
PYTHONPATH=tests python3 -m unittest test_bot_perf_benchmark -v
```

The user ran this command twice; all six Stage 1 checks passed on both runs.
The user also completed the documented Stage 2 Mac benchmark and all four
performance targets passed. The measured startup, retrieval, queue and memory
results and their limits are recorded in `docs/learning-log.md`.

The command checks the fixed readiness targets: app startup at most 60 seconds,
warm retrieval-through-pack p95 at most 500 ms, two sequential local checked
answers p95 at most 1.5 seconds, and sampled app plus Weaviate memory at most the
smaller of 2 GiB or 25% of physical Mac RAM. The queue simulation prefixes each
question with its ticker to satisfy the bot's current routing rule, then sends
synthetic updates through the local Poller, Bot, and temporary SQLite ledger.
The Telegram client uses a stub that discards reply text and makes no network
request. The report
states its sample counts and memory method; Docker Desktop VM overhead is not
included. Startup ends when the local answerer, verified collection, and Poller
objects are ready; it excludes a parity recheck and the first Telegram poll.
This performance run does not repeat retrieval parity or establish
answer-generation quality. It never removes the Weaviate volume; do not use
`docker compose down -v` for this measurement.

### Connect a private Telegram account

Create a bot through Telegram's `@BotFather`, keep its token private, open the
new bot's private chat, and send `/start`. With the Weaviate service running
and the development parity command already passed, read the bot token without
echoing it and ask the setup helper for the numeric allowlist IDs:

On macOS, install the pinned Telegram dependency into the existing experiment
environment once. It lets the Telegram connection use macOS certificate trust
while retaining certificate and hostname verification:

```bash
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
"$MARKETLENS_PYTHON" -m pip install -r marketlens_bot/requirements.txt
```

Then enter the Telegram token and look up the IDs:

```bash
read -rs "MARKETLENS_TELEGRAM_TOKEN?Telegram bot token (input hidden): "; echo
export MARKETLENS_TELEGRAM_TOKEN
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot telegram-ids
```

The helper prints IDs only when the pending updates identify exactly one
private `/start` sender. It does not print message text or acknowledge the
update; Telegram confirms updates only after a later `getUpdates` call uses a
higher offset ([Bot API](https://core.telegram.org/bots/api#getupdates)). If
the helper reports that there is no unique sender, check that only your
private `/start` is pending and retry. Enter the printed numbers and start the
bot in the same shell:

```bash
read "MARKETLENS_CHAT_ID?Private chat ID: "
export MARKETLENS_CHAT_ID
read "MARKETLENS_SENDER_ID?Telegram sender ID: "
export MARKETLENS_SENDER_ID
read -rs "OPENAI_API_KEY?OpenAI API key (leave empty for local-only answers): "; echo
export OPENAI_API_KEY
MARKETLENS_CHRONYD_PATH="$(brew --prefix chrony)/sbin/chronyd"
export MARKETLENS_CHRONYD_PATH
set -a
. "$HOME/.config/marketlens/weaviate.env"
set +a
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot run
```

On first contact, reply to the bot's privacy notice with `/privacy accept v1`.
OpenAI consent is off by default; send `/ai on` and reply to the resulting
notice with `/ai confirm v4` to opt in. Once configured and opted in, a company
question and selected filing excerpts can be sent to OpenAI and incur charges.
Use `/ai off` to disable future AI requests. Without a configured provider or
consent, the bot uses checked local calculations or cited excerpts. Stop the
local process with Ctrl-C. Do not paste keys into chat or commit them.
OpenAI describes API training and retention defaults in its
[data controls documentation](https://developers.openai.com/api/docs/guides/your-data).

Before the Telegram setup, the user can run the focused **Stage 1 — software
rules** check for the new ID helper:

```bash
PYTHONPATH=tests python3 -m unittest test_bot_telegram.TelegramIdentityTests -v
```

The user-run Stage 3 fake-provider checks verify answer validation rules, not
answers from the real provider. The activation checks passed, but the bot has
not yet been exercised with a live OpenAI request.

The following checks require no OpenAI key or provider network calls. From
the repository root, run **Stage 1 — software rules** for the provider, spending
ledger and Telegram polling, then **Stage 3 — answer generation** for fake
provider responses and citation/abstention handling:

```bash
PYTHONPATH=tests python3 -m unittest \
  test_bot_trusted_clock test_bot_state test_bot_telegram test_bot_provider -v
PYTHONPATH=tests python3 -m unittest test_bot_answer test_bot_generation -v
```

The prior `answer.py` change invalidated the saved parity identity even though
the retrieval settings and cached corpus did not change. The user reran the
**Stage 2 — retrieval evidence** check and all 21 development cases matched.
The local fallback changes `answer.py`, which is included in the parity
identity. Rerun the 21-question Stage 2 parity command before restarting the
bot; no corpus rebuild or new vectors are needed:

```bash
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot parity --split development
```

These checks do not establish live answer quality or measure Mac performance.
The provider no longer makes a separate token-count request. It reserves using
the maximum accepted request size and a large formatting allowance, then settles
to reported usage. The reservation is deliberately conservative and may exceed
the provider invoice; it cannot cap other API activity or control invoice
timing. Requests above the size or remaining budget bound fail closed; if an
OpenAI explanation fails, the bot returns a local calculation or cited
excerpts when possible. It says when no request was sent, or warns that a
request may have been charged once transmission was entered.

The command `python -m marketlens_bot data status` describes retained state.
`data purge` resets consent and enters a durable drain mode; `drain` discards
queued Telegram updates before normal handling resumes. These commands retain
spending and replay safeguards, the Weaviate volume, corpus and cache. They do
not delete Telegram chat history or OpenAI data. Stop the bot before these
operations; the single process lock prevents simultaneous ownership. Stopping
or rolling back the application must preserve the ledger and vector volume.

The first user-triggered live explanation fell back to cited excerpts; its exact failure was not retained. New fixed-message diagnostics describe the failure stage without displaying provider output or exception text. They require user-run checks and a refreshed development parity record before restart.
