# Ollama model operations on aiLaptop (7.1 GiB RAM, CPU-only)

## Rules for this box
- Ollama listens on Tailscale only: `http://<ai-laptop-ip>:11434` (`OLLAMA_HOST=<ai-laptop-ip>:11434` in `/etc/ollama/ollama.env`).
- `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_CONTEXT_LENGTH=8192`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_KEEP_ALIVE=5m`.
- One 7B-8B Q4 model loads ~5-6 GiB RAM and leaves ~1 GiB available; avoid running two large models or memory-heavy builds simultaneously. Swap is ~19 GiB and survives brief spikes.
- Always pass `OLLAMA_HOST=http://<ai-laptop-ip>:11434` to CLI, or call the HTTP API directly; `127.0.0.1:11434` is not bound.

## Installed lineup (2026-12-29)
| Model | Size | Use |
|---|---|---|
| `huihui_ai/deepseek-r1-abliterated:8b` | 5.0 GB | Uncensored reasoning/chat. Emits `<think>` tokens; ~3.5 tok/s on CPU; slow for tool loops. |
| `qwen2.5-coder:7b` | 4.7 GB | Default tool agent model; good coding/tool calling. |
| `qwen3:4b` | 2.5 GB | Fast general/pure chat. |
| `hf.co/bartowski/mlabonne_gemma-3-4b-it-abliterated-GGUF:Q4_K_M` | 3.3 GB | Uncensored chat; no tool support. |
| `hf.co/bartowski/Qwen2.5-Coder-3B-Instruct-abliterated-GGUF:Q4_K_M` | 1.9 GB | Fast uncensored coding chat. |
| `artifish/llama3.2-uncensored:latest` | 2.2 GB | Small uncensored general chat. |

## Common commands
```bash
export OLLAMA_HOST=http://<ai-laptop-ip>:11434
ollama list
ollama ps
curl -s http://<ai-laptop-ip>:11434/api/tags | python3 -m json.tool | head -40
# pull (run in background for large models)
nohup ollama pull huihui_ai/deepseek-r1-abliterated:8b > /tmp/pull_ds8b.log 2>&1 &
tail -c 300 /tmp/pull_ds8b.log
# quick non-streaming test
curl -s -m 180 http://<ai-laptop-ip>:11434/api/generate \
  -d '{"model":"huihui_ai/deepseek-r1-abliterated:8b","prompt":"Say hello in one sentence.","stream":false,"options":{"num_predict":400}}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("response","")[:1000])'
```
- `deepseek-r1-abliterated` needs a higher `num_predict` (e.g. 400-800) to get past reasoning tokens; with 80 tokens the response can be empty/length-limited.
- Check memory before pulling/loading: `free -h`; check disk: `df -h /` (models live in `/usr/share/ollama/.ollama/models`).
- Restart Ollama if env changed: `sudo -n systemctl daemon-reload && sudo -n systemctl restart ollama`, then `systemctl is-active ollama`.
- Drop-ins on `ollama.service`: `01-lowram.conf`, `restart.conf` (`Restart=always`, `StartLimitIntervalSec=0`). Keep them.
