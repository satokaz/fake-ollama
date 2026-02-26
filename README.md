# fake-ollama

**Ollama isn't coming to Solaris. This is what you run instead.**

Pure Python. Zero dependencies. Answers on `localhost:11434` just like the real thing —
while quietly forwarding everything to an OpenAI-compatible backend behind the scenes.

> **Built with vibe coding** — this project was written using [vibe-local](https://github.com/ochyai/vibe-local) itself,
> the very tool it was created to support.

---

## Background — why this exists

I wanted to run [vibe-local](https://github.com/ochyai/vibe-local) on my **Solaris 11.4** workstation.

vibe-local is a free, offline AI coding agent that talks to a local LLM through Ollama.
The problem: **Ollama has no Solaris build** — and probably never will.

My workstation isn't going away, so I had two options:

1. Patch vibe-coder.py to support a second AI backend protocol
2. Make Solaris *look like* a machine that has Ollama

Option 1 means maintaining a fork that diverges from upstream forever.
Option 2 means writing a thin shim once and keeping vibe-coder.py untouched.

So I wrote `fake-ollama.py` — a ~900-line, stdlib-only Python script that:

- answers on `localhost:11434` just like real Ollama would
- accepts the exact same Ollama native HTTP API that vibe-coder.py sends
- translates every request to the OpenAI API format and forwards it to whatever OpenAI-compatible backend I point it at (in my case, a LiteLLM proxy in front of OCI GenAI)

vibe-coder.py has no idea it isn't talking to real Ollama.
The translation is transparent, including streaming tool calls across multiple chunks.

This file lives in `solaris-support/` because it was born as a Solaris workaround —
but there is nothing Solaris-specific in the code itself.
If you are on any platform where Ollama won't run but Python will, this should work.

---

## How it works

```
vibe-coder.py ──── Ollama native API ────→ fake-ollama.py (localhost:11434)
                                                   │
                                       ThreadingMixIn + _ConnectionPool
                                       OPENAI_API_KEY / OPENAI_BASE_URL
                                                   │
                                                   ▼
                                       OpenAI-compatible backend
                                       (LiteLLM / LM Studio / vLLM / …)
```

`fake-ollama.py` listens on the same port as real Ollama (`11434`) and translates
Ollama native API calls into OpenAI API calls on the fly — so `vibe-coder.py`
requires **zero changes**.

---

## Requirements

- Python 3.9 or later
- An OpenAI-compatible backend reachable from the machine

---

## Quick start

```bash
export OPENAI_API_KEY=your-api-key
export OPENAI_BASE_URL=http://your-backend-host:4000

python3 fake-ollama.py serve
```

The server starts on `localhost:11434` by default.

---

## CLI reference

```
fake-ollama serve [--debug|--verbose|--quiet]   Start the Ollama-compatible API server
fake-ollama pull <model>                        No-op (assumes model exists on backend)
fake-ollama list / ls                           List models from backend
fake-ollama version / --version                 Print version string
```

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `OPENAI_API_KEY` | *(required)* | Backend API key |
| `OPENAI_BASE_URL` | `http://localhost:4000` | Full URL of the OpenAI-compatible backend |
| `OLLAMA_HOST` | `localhost` | Bind address for this server |
| `OLLAMA_PORT` | `11434` | Bind port for this server |
| `LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG` / `INFO` / `WARNING` / `ERROR` |

---

## Supported Ollama API endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/version` | Returns `{"version": "0.5.0"}` |
| `GET` | `/api/tags` | Lists models from backend `/v1/models` |
| `POST` | `/api/chat` | Chat completions (streaming + non-streaming, tool calls) |
| `POST` | `/api/tokenize` | Approximate token count (`len(text) // 4`) |
| `POST` | `/api/pull` | No-op success response |
| `POST` | `/api/embed` | Embeddings via backend `/v1/embeddings` (Ollama ≥ 0.4) |
| `POST` | `/api/embeddings` | Embeddings via backend `/v1/embeddings` (legacy) |
| `DELETE` | `/api/delete` | Model deletion (no-op; returns `{"status": "ok"}`) |

---

## Running the tests

```bash
# From the repository root
pytest solaris-support/fake-ollama/tests/

# Skip E2E tests that require a live backend
pytest solaris-support/fake-ollama/tests/ -k "not e2e"
```

58 unit/integration tests, 4 E2E tests (skipped automatically when no backend is reachable).

---

## Integration with vibe-local

When installed via `install.sh` on Solaris, `fake-ollama.py` is copied to
`~/.local/lib/vibe-local/` and launched automatically by `vibe-local.sh`.

To install manually:

```bash
mkdir -p ~/.local/lib/vibe-local
cp fake-ollama.py ~/.local/lib/vibe-local/

# Set credentials
cat >> ~/.config/vibe-local/config <<'EOF'
OPENAI_API_KEY=sk-your-key
OPENAI_BASE_URL=http://your-backend-host:4000
EOF
```

`vibe-local.sh` manages the process lifecycle — `fake-ollama.py` is automatically
stopped when `vibe-local` exits (via `trap EXIT INT TERM`).

---

## Files

```
solaris-support/fake-ollama/
├── README.md               # This file
├── fake-ollama.py          # Main implementation (~900 lines, stdlib only)
├── fake-ollama-design.md   # Architecture & design notes (Japanese)
└── tests/
    └── test_fake_ollama.py # Test suite (62 unit + 4 E2E tests)
```

---

## License

Same as the parent project — see [LICENSE](../../LICENSE).
