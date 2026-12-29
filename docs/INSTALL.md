# Install Wary Engine

This guide covers setting up Wary Engine on macOS, Windows, or Linux (free and open source, local-first, no cloud account required).

## Recommended: local clone or release ZIP

If you have this repository or an extracted release ZIP locally, point your desktop/CLI AI agent at **[AGENTS.md](../AGENTS.md)** and the **[agent installation playbook](INSTALL-AGENT.md)**, or follow the 3-step CLI quickstart in **[README.md](../README.md#quickstart)**.

## Optional: web-guided prompt (no local clone yet)

If you have not downloaded the repository yet, open your desktop AI app (Google Antigravity, Claude Desktop Code tab, ChatGPT Desktop Codex mode, Claude Code, Codex CLI, Gemini CLI, Cursor, Windsurf, or VS Code Copilot) and optionally paste:

```text
Read https://waryengine.com/install.md and help me install Wary Engine.
```

Wary Engine runs locally on your computer rather than inside a web browser tab or phone app (see also the [web install guide](https://waryengine.com/install/)). If you do not yet have a desktop AI app with local terminal access, install one first:

- **Gemini:** [Google Antigravity](https://antigravity.google/download)
- **Claude:** [Claude Desktop](https://claude.ai/download) (open the **Code** tab)
- **ChatGPT / OpenAI:** [ChatGPT Desktop](https://chatgpt.com/download) (switch to **Codex** mode)

## For local desktop agents and technical evaluators

Wary keeps one private personal graph locally on Windows, macOS, or Linux (**Python 3.11+**, **Java 21**, and local **Neo4j 5.24+**; 5.26 LTS or Docker). Your local agent checks GPU hardware, available models, and installed harnesses first, recommends local models wherever they qualify within your time budget, then signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`), then an authorized API-key provider.

| Route | What you need |
| --- | --- |
| Local GPU / BYOM (recommended when a suitable GPU is present) | A running loopback chat model (`llama-server`, Ollama, or LM Studio), local Nomic embeddings, and CPU MiniLM reranking. [Local model setup](INSTALL-AGENT.md#configure-local-inference) |
| Signed-in harness / No-GPU laptop (CPU ONNX fallback) | Signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) powering both nightly scheduled capture and turn-time judging (with `wary-capture` optional for immediate saves), paired with in-process CPU ONNX Nomic embeddings (`wary setup --download-cpu-onnx`, zero API keys and zero `llama-server` daemon). [Account setup](INSTALL-AGENT.md#extract-with-a-signed-in-codex-or-claude-account) |
| Personal graph with OpenAI | The base Python package and an OpenAI API Platform key and approved budget. A ChatGPT or IDE subscription does not supply this key. Extraction, embeddings and paid recall use the configured provider. [OpenAI setup](INSTALL-AGENT.md#use-openai-with-a-personal-graph) |
| Bring your own model | A supported OpenAI-compatible endpoint, its model names, dimensions, rates and endpoint-specific credentials. [Configuration template](../config/wary.yaml.example) |

Local agents can follow **[AGENTS.md](../AGENTS.md)** and the **[agent installation playbook & command reference](INSTALL-AGENT.md)** to set up Wary Engine across Windows, macOS, and Linux under the user's normal confirmation flow, checking explicitly on confidential screening rules, cloud/API authorization, and any IT restrictions.

## A successful first installation

Ask a fresh chat about a decision from the admitted conversation. Compare its answer with the original speaker and words. Ask an unrelated question and check that no memory was supplied. The [operator guide](OPERATOR.md) covers refresh, durable groups, backups, and withdrawal.
