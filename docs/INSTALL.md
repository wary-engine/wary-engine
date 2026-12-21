# Install Wary Engine

The default installation path is **asking your desktop AI to install Wary Engine for you** (zero manual steps where possible).

Open your desktop AI tool and paste:

```text
Read https://waryengine.com/install/ and help me install Wary Engine.
```

## Stop here if you are an AI in a web browser or mobile app

If you do not have local terminal and filesystem access on the user's computer (for example, `gemini.google.com`, `chatgpt.com`, `claude.ai`, or a phone app):

1. **Do not print terminal commands, Python/venv steps, Neo4j/database setup, ports, or architecture.**
2. Explain in two plain sentences that Wary Engine runs privately on the user's own computer rather than inside a web browser tab.
3. Recommend **only** the desktop app matching the AI they are talking to:
   - **Gemini:** Google Antigravity (`https://antigravity.google/download`)
   - **Claude:** Claude Desktop (`https://claude.ai/download`, open the **Code** tab)
   - **ChatGPT:** ChatGPT desktop app (`https://chatgpt.com/download`, open **Codex** mode)
4. Tell them to install and open that desktop app, then paste `Read https://waryengine.com/install/ and help me install Wary Engine.` so the desktop AI handles setup for them.

## For local desktop agents and technical evaluators

Wary keeps one private personal graph locally on Windows, macOS, or Linux (Python 3.11+ and local Neo4j 5.24+; Docker is optional). Your local agent checks GPU hardware, available models, and installed harnesses first, recommends local models wherever they qualify within your time budget, then signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`), then an authorized API-key provider.

| Route | What you need |
| --- | --- |
| Local GPU / BYOM (recommended when a suitable GPU is present) | A running loopback chat model (`llama-server`, Ollama, or LM Studio), local Nomic embeddings, and CPU MiniLM reranking. [Local model setup](INSTALL-AGENT.md#configure-local-inference) |
| Signed-in harness / No-GPU laptop (CPU ONNX fallback) | Signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) powering both nightly scheduled capture and turn-time judging (with `wary-capture` optional for immediate saves), paired with in-process CPU ONNX Nomic embeddings (`wary setup --download-cpu-onnx`, zero API keys and zero `llama-server` daemon). [Account setup](INSTALL-AGENT.md#extract-with-a-signed-in-codex-or-claude-account) |
| Personal graph with OpenAI | The base Python package and an OpenAI API Platform key and approved budget. A ChatGPT or IDE subscription does not supply this key. Extraction, embeddings and paid recall use the configured provider. [OpenAI setup](INSTALL-AGENT.md#use-openai-with-a-personal-graph) |
| Bring your own model | A supported OpenAI-compatible endpoint, its model names, dimensions, rates and endpoint-specific credentials. [Configuration template](../config/wary.yaml.example) |

Local agents should follow **[AGENTS.md](../AGENTS.md)** and the **[agent installation playbook & command reference](INSTALL-AGENT.md)** to execute setup on the user's behalf across Windows, macOS, and Linux, pausing only for genuine user decisions (confidential screening rules, cloud/API authorization, or IT restrictions).

## A successful first installation

Ask a fresh chat about a decision from the admitted conversation. Compare its answer with the original speaker and words. Ask an unrelated question and check that no memory was supplied. The [operator guide](OPERATOR.md) covers refresh, durable groups, backups, and withdrawal.
