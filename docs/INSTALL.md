# Install Wary Engine

Wary keeps one personal graph in a local Neo4j database. Check the GPU, available models and local services first. Recommend a local model for each role it can perform within the time budget. For remaining roles try an authorized signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) account, then an API-key provider. Judging and extraction have separate qualification tests and can use different models. The walkthrough starts with a disposable database and one conversation you approve.

| Route | What you need |
| --- | --- |
| Local GPU / BYOM (recommended when a suitable GPU is present) | A running loopback chat model (`llama-server`, Ollama, or LM Studio), local Nomic embeddings, and CPU MiniLM reranking. [Local model setup](INSTALL-HUMAN.md#configure-local-inference) |
| Signed-in harness / No-GPU laptop (CPU ONNX fallback) | Signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) powering both nightly scheduled capture and turn-time judging (with `wary-capture` optional for immediate saves), paired with in-process CPU ONNX Nomic embeddings (`wary setup --download-cpu-onnx`, zero API keys and zero `llama-server` daemon). [Account setup](INSTALL-HUMAN.md#extract-with-a-signed-in-codex-or-claude-account) |
| Personal graph with OpenAI | The base Python package and an OpenAI API Platform key and approved budget. A ChatGPT or IDE subscription does not supply this key. Extraction, embeddings and paid recall use the configured provider. [OpenAI walkthrough](INSTALL-HUMAN.md#use-openai-with-a-personal-graph) |
| Bring your own model | A supported OpenAI-compatible endpoint, its model names, dimensions, rates and endpoint-specific credentials. [Configuration template](../config/wary.yaml.example) |

Use **[AGENTS.md](../AGENTS.md)** or the **[agent-assisted guide](INSTALL-AGENT.md)** to let your AI harness drive setup on Windows, macOS, or Linux, or follow the **[human walkthrough](INSTALL-HUMAN.md)** manually. Both cover setup, screening, byte-pinned admission, cost preview and source-backed recall. Python 3.11+ and local Neo4j 5.24+ are required. Docker is optional.

## A successful first installation

Ask a fresh chat about a decision from the admitted conversation. Compare its answer with the original speaker and words. Ask an unrelated question and check that no memory was supplied. The [operator guide](OPERATOR.md) covers refresh, durable groups, backups and withdrawal.
