# MarketLens

MarketLens is a private Telegram assistant for researching public companies
using cited filings and company releases.

The initial pilot covers **Nebius Group (NBIS), IREN (IREN), and AST SpaceMobile
(ASTS)**. Support for more companies is planned as the filing library expands.

## Current status

**Private prototype, in active development.** The Telegram question-and-answer
flow works with a fixed historical SEC filing library. It supports selected
local calculations, cited excerpts and optional AI explanations.

| Available now | In development | Planned later |
|---|---|---|
| Private Telegram Q&A over the pilot filings | A bounded LangChain/LangGraph orchestrator for on-demand Q&A, plus a separate library for newer filings | Source monitoring and alerts, more companies, then experimental forecasting |

The planned LangChain/LangGraph orchestrator is not yet connected to the bot.
The newer-filings library is being checked offline and is also not connected to
Telegram. The bot's current coverage is limited to its loaded pilot filings;
it does not automatically include the latest filings. Answer quality has been
evaluated on a small development set, so review the cited sources.

## What you can do

- Ask questions about a covered company and reporting period.
- Follow citations back to the filing passages used in a reply.
- Get checked calculations for supported financial questions.
- Opt in to AI explanations, or use local calculations and excerpts.
- Receive an explicit limitation when evidence is missing or an answer fails
  validation.

## Getting started

The prototype is self-hosted, with setup documented for macOS, Python and local
Docker/Weaviate. The pilot filings, cached model, vectors and private credentials
are local artifacts excluded from Git; cloning this repository alone is not a
complete installation.

1. Follow [SETUP.md](SETUP.md) to prepare the existing pilot environment and
   connect a private Telegram bot.
2. Send `/start`, then reply to its privacy notice with `/privacy accept v1`.
3. Ask a question that names the company and period, for example:
   `IREN: What was revenue for fiscal year 2025?`

Useful Telegram commands:

| Command | Purpose |
|---|---|
| `/status` | Check bot and consent status |
| `/ai on` | Request the notice for opting in to AI explanations |
| `/ai off` | Disable future AI requests |
| `/budget` | Inspect local spending and reservation status |

AI explanations require provider setup and explicit consent. They send your
question and selected filing excerpts to OpenAI and can incur charges. Local
reservation limits are estimates; see [setup and privacy](SETUP.md#optional-ai-explanations)
for the configuration and boundaries.

## Roadmap

1. Complete the bounded newer-filing work and connect a separately verified
   release to bot retrieval, preserving the fixed pilot snapshot.
2. Integrate a bounded LangChain/LangGraph orchestrator into on-demand cited Q&A.
3. Add source monitoring, deduplicated alerts and broader company coverage.
4. Explore forecasting after source and chronological evaluation gates are met.

Forecasting remains future work. Any forecast will need its horizon, evidence,
assumptions, uncertainty and information cutoff.

## Documentation

- [Setup and operation](SETUP.md) — local requirements, configuration and running
  the private bot.
- [Development record](DEVELOPMENT.md) — implementation details, historical
  checks and experiment commands previously kept in this README.
- [Project plan](PROJECT_PLAN.md) — intended behavior, roadmap and evaluation gates.
- [Filing evaluation](evaluation/filing_corpus/README.md) — pilot coverage,
  retrieval comparisons and answer-quality evidence.
