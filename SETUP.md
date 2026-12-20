# Run the private MarketLens prototype

This guide covers the existing macOS pilot checkout. The bot uses a fixed
local SEC corpus, cached encoder/vectors, Docker/Weaviate and a private Telegram
chat. These local data/model artifacts are excluded from Git. A fresh clone
needs them restored separately before the commands below can work.

See the [README](README.md) for current capabilities and
[development record](DEVELOPMENT.md) for historical checks and implementation
notes. The separate newer-filings library is still offline and is not enabled
by this setup.

## 1. Prepare the local environment

Use the repository root and a zsh terminal. You need Docker Desktop and the
existing pinned experiment environment described in the
[filing-corpus guide](evaluation/filing_corpus/README.md).

The expected pilot release, model and 128-token vector cache live under
`evaluation/filing_corpus/local/`. Bootstrap imports the existing cached
vectors; the bot refuses to encode missing pilot passages again.

Select the existing interpreter and install the pinned macOS HTTPS dependency:

```zsh
MARKETLENS_PYTHON=evaluation/filing_corpus/local/retrieval_experiments/hybrid-dev-v1/venv/bin/python
"$MARKETLENS_PYTHON" -m pip install -r marketlens_bot/requirements.txt
```

Keep secrets outside the repository. The existing setup uses an owner-only
`~/.config/marketlens/weaviate.env` containing `WEAVIATE_API_KEY`. Its value must
match the key used by the Weaviate container. Set directory/file permissions
to 0700/0600 and load the file only in a trusted local shell. Never paste real
keys or tokens into issues, chats or command output.

State defaults to `~/.local/share/marketlens`; `MARKETLENS_STATE_DIR` can select
another private directory. Preserve its spending and replay-safety records
across restarts and application rollbacks.

## 2. Start Weaviate and verify the pilot

Stop any running MarketLens poller before commands that own its local state.
Keep Docker Desktop open, load the existing key and start the service:

```zsh
set -a
. "$HOME/.config/marketlens/weaviate.env"
set +a
docker compose --env-file "$HOME/.config/marketlens/weaviate.env" up -d weaviate
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot bootstrap
```

Weaviate binds to loopback, requires the configured API key and retains its
index in a named Docker volume. Bootstrap checks the existing 8,279 cached
windows and refuses conflicting collection contents. Preserve this volume.

**Stage 2 — retrieval evidence:** record or refresh the required development
parity check before first startup, or when its input/code identity changes:

```zsh
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot parity --split development
```

All 21 development cases must match the local control. The bot refuses to poll
when the saved parity is missing or stale. This checks retrieval/evidence
consistency; it does not grade generated answers. The fixed pilot remains
12 documents, 3,922 passages, 8,279 cached windows and 21 development questions.

## 3. Connect your private Telegram bot

Create a bot through Telegram's `@BotFather`, open its private chat and send
`/start`. Enter the token without displaying it:

```zsh
read -rs "MARKETLENS_TELEGRAM_TOKEN?Telegram bot token (input hidden): "; echo
export MARKETLENS_TELEGRAM_TOKEN
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot telegram-ids
```

This helper contacts Telegram and prints the numeric chat/sender IDs only
when pending updates contain one unambiguous private `/start` sender. It does
not print message text or acknowledge that update. Enter the returned IDs:

```zsh
read "MARKETLENS_CHAT_ID?Private chat ID: "
export MARKETLENS_CHAT_ID
read "MARKETLENS_SENDER_ID?Telegram sender ID: "
export MARKETLENS_SENDER_ID
```

The sender/chat allowlist limits access to that private conversation. Keep
these exported values and the Weaviate key available in the same terminal.

## 4. Start with local answers

Start the poller with the optional provider disabled for this process:

```zsh
OPENAI_API_KEY= PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot run
```

Reply to the bot's privacy notice with `/privacy accept v1`. Ask a question
including the company and period, such as
`IREN: What was revenue for fiscal year 2025?`. The local path returns supported
calculations or cited excerpts and explains when evidence is insufficient.
Use `/status` to inspect consent and Ctrl-C in the terminal to stop the poller.

The private bot is reached through Telegram. It is not a hosted public service,
and its current filing coverage is limited to the pilot.

## Optional AI explanations

AI explanations require a provider key, verified TLS, a usable Chrony
installation and explicit reply-bound consent. Without usable provider setup,
local answers remain available.

Stop the poller before changing its startup environment. The existing clock
adapter uses Chrony in query-only mode and does not change the system clock:

```zsh
brew install chrony
MARKETLENS_CHRONYD_PATH="$(brew --prefix chrony)/sbin/chronyd"
export MARKETLENS_CHRONYD_PATH
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot clock-check
```

The clock check contacts Cloudflare's authenticated time service. It sends no
question or filing text; the service can observe the network address. It is a
service-readiness check, outside the Stage 1/2/3 evaluation sequence.

Enter the provider key privately, then restart the bot:

```zsh
read -rs "OPENAI_API_KEY?OpenAI API key (input hidden): "; echo
export OPENAI_API_KEY
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot run
```

In Telegram, send `/ai on` and reply to the notice with `/ai confirm v4`.
Consent is off by default. Use `/ai off` to disable future AI requests; it does
not cancel a request already in progress. Once configured and opted in, your
question and selected excerpts can be sent to OpenAI and incur charges.

The current local reservation limits are $0.03 per answer and $5 per Singapore
month. `/budget` shows local spending/reservations. These estimates depend on
configured rates and usage and do not guarantee the final provider bill or cap
other API activity. Failed or uncertain requests can still incur charges.

## State and privacy

The SQLite ledger retains consent, spending and delivery/replay safeguards;
it does not store question or answer text. The local corpus and vector volume
are separate. Telegram retains chat history, and provider retention is outside
the local reset. Read the in-bot privacy/AI notices before consenting.

With the poller stopped, inspect local state with:

```zsh
PYTHONPATH=. "$MARKETLENS_PYTHON" -m marketlens_bot data status
```

`data purge` resets consent and begins a durable drain; `drain` discards queued
Telegram updates before handling resumes. Spending/replay safeguards, the
corpus, cache and vector volume are retained. These operations do not delete
Telegram history or OpenAI data. Consult the source and back up retained state
before maintenance.

For checks, performance measurements and the offline ingestion work, use the
[development record](DEVELOPMENT.md) and [evaluation guide](evaluation/filing_corpus/README.md).
