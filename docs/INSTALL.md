# Install Wary Engine

This guide covers the steps to get Wary Engine set up on Mac, Windows, or Linux (free and open source, no cloud account). We recommend using a desktop AI agent to run the installation for you.

Open your desktop AI tool and paste:

```text
Read https://waryengine.com/install.md and help me install Wary Engine.
```

## Desktop AI apps (browser tabs cannot install local software)

Wary Engine runs locally on your computer rather than inside a web browser tab or phone app. If you do not yet have a desktop AI app with local terminal access, open one first (or visit [https://waryengine.com/install/](https://waryengine.com/install/)):

- **Gemini:** [Google Antigravity](https://antigravity.google/download)
- **Claude:** [Claude Desktop](https://claude.ai/download) (open the **Code** tab)
- **ChatGPT / OpenAI:** [ChatGPT Desktop](https://chatgpt.com/download) (switch to **Codex** mode)

Also works in Claude Code, Codex CLI, Gemini CLI, Cursor, Windsurf, and VS Code Copilot. Once inside the desktop app, paste `Read https://waryengine.com/install.md and help me install Wary Engine.` and let the agent handle setup.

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
