# Ollama setup (local VLM runtime)

The plate reading step runs a vision language model (Qwen 3.5, Qwen 3.8 or Qwen3-VL) locally through
[Ollama](https://ollama.com). Ollama is a separate application, a local server on
`http://localhost:11434`. It is **not** installed or versioned by `uv`. The Python code only
talks to it over HTTP. That is why its version and the model versions are recorded
here (and, later, in every extraction run; see [Versions](#versions-and-reproducibility)).

## 1. Choose where the models go (do this first)

The models are large (see the table in step 4), and drive C: is tight (about 34 GB free in Nov 2026).
Store them on X: by setting `OLLAMA_MODELS` **before** the first download.
Run this in PowerShell:

```powershell
New-Item -ItemType Directory -Force X:\ollama\models
[Environment]::SetEnvironmentVariable("OLLAMA_MODELS", "X:\ollama\models", "User")
```

The folder is deliberately outside the repository. Ollama reads the variable at startup, so
if Ollama is already running, quit it from the tray icon and start it again.

## 2. Download and install

Option A, the installer:
1. Download **OllamaSetup.exe** from <https://ollama.com/download/windows>.
2. Run it. It needs no admin rights and installs per user into
   `%LOCALAPPDATA%\Programs\Ollama`, then starts Ollama in the tray.

Option B, winget (in PowerShell):

```powershell
winget install --id Ollama.Ollama
```

Requirements: Windows 10 22H2 or newer. No GPU is needed. On this PC Ollama runs on the
CPU, because the AMD R9 380 is not usable for this. After the planned RTX 3060 is
installed, Ollama uses it automatically once the NVIDIA driver is present.

**Known problem with the AMD R9 380 (Nov 2026, Ollama 0.40.16):** Ollama finds the card through
Vulkan and offloads part of the model to it. Loading then crashes:
`vkQueueSubmit: Invalid queue` in `%LOCALAPPDATA%\Ollama\server.log`, and the API returns
HTTP 500 with `llama-server process has terminated: exit status 0xc0000409`. The fix is
to force CPU-only per request with the option `"num_gpu": 0`. The project's scripts do this by
default (`extract-plates --num-gpu 0`). For manual `curl` tests, add
`"options": {"num_gpu": 0}`. `ollama run` has no flag for this; use `/set parameter num_gpu 0`
inside the session. After the switch to an NVIDIA card, use `--num-gpu -1` (Ollama decides).

## 3. Check the installation

Open a **new** terminal so it picks up the PATH and `OLLAMA_MODELS`:

```powershell
ollama --version
curl http://localhost:11434/api/version
echo $env:OLLAMA_MODELS          # should print X:\ollama\models
```

Use a recent release: Qwen3-VL support and its fixes arrived in the 0.12.x series
(late 2025). If loading an image fails with a vision encoder error, update Ollama.

## 4. Download the models

The spike compares three models (about 46 GB in total, stored on X:):

```powershell
ollama pull qwen3.5:35b-a3b  # 22 GB, main candidate for the full run
ollama pull qwen3.8:27b      # 18 GB, quality reference (test set only)
ollama pull qwen3-vl:8b-instruct  # ~6 GB, baseline (NOT the default tag, see below)
ollama list                  # shows name, ID (digest), size
```

| Model | Download | Type | Role | Expected speed on the CPU (estimate) |
|---|---|---|---|---|
| `qwen3.5:35b-a3b` | 22 GB | MoE, 3B parameters active per token | **main candidate**: all 482 images | ~1 min per image |
| `qwen3.8:27b` | 18 GB | dense, newest generation | **quality reference**: ~25-image test set only | ~5–10 min per image |
| `qwen3-vl:8b-instruct` | ~6 GB | dense, previous generation | **baseline** | ~1–2 min per image |

All three take image input. The sizes come from the Ollama library pages (Nov 2026), and
`ollama list` shows the exact ones. The speeds are rough estimates that the spike will
measure. They follow from memory bandwidth: with DDR4-2133, a CPU can read roughly
1–2 tokens per second from a dense 27B model. A MoE model reads only its active 3B per
token, so it runs at small-model speed with large-model quality.

Other options, not pulled for now:
- `qwen3-vl:30b`: MoE with 3B active, 20 GB. The older generation of `qwen3.5:35b-a3b`.
- `qwen3-vl:4b`: 3.3 GB. Only worth trying if speed becomes the problem.
- There is no 20B Qwen 3.8; the library lists only 27B tags (`-q8_0` 30 GB, `-bf16` 56 GB).
  The `-mlx` and `nvfp4` tags are for Apple Silicon or NVIDIA GPUs.

**Thinking mode:** Qwen 3.5 and 3.8 can "think" (reason in text) before answering. On a
CPU, that adds hundreds of slow output tokens per image, so the spike script switches it off
(`"think": false` in the API request).

For `qwen3-vl`, `think: false` has **no effect**: the default tag `qwen3-vl:8b` is the
thinking build and reasons anyway. Measured on 2026-11-17 (Rostock sample, CPU): about 2000
thinking tokens per call at 2.8 tokens/s, so 35 minutes per image instead of a few. With the
project's output cap (`num_predict` 1024), the call ends as an error "answer cut off ...
(thinking N chars, content 0 chars)". Use the `-instruct` tag (`qwen3-vl:8b-instruct`).
The image processing itself is not the bottleneck: about 80 s for a 1024 px image
(about 1200 tokens).

**Decision (2026-11-17): `qwen3-vl:8b` (thinking) is not investigated further.**
- It never produced a usable saved answer in three runs (timeout, aborted, output cap),
  so there is no quality data to compare. Thinking costs about 2000 tokens per call,
  about 35 minutes per image on the CPU.
- `qwen3-vl:8b-instruct` reads every coordinate digit on both sample plates correctly
  in 5–11 minutes per image (prompts p2 and p3).
- A fair comparison would need prompt p3 with an output cap of about 4096 tokens: 40+
  minutes per image. That is not worth it as long as the instruct variant reads correctly.
  Reconsider only if the instruct variant fails on plates where reasoning could plausibly
  help.

**RAM:** the largest model needs about 25 GB while running. With 32 GB, load only one model
at a time. The spike script runs the models one after another, and Ollama unloads a model
after 5 minutes idle (`keep_alive`). Close memory-heavy programs during long runs.

## 5. Quick manual test

Use the project's command. It sets CPU-only mode (see the known problem in step 2):

```powershell
uv run extract-plates --model qwen3.5:35b-a3b --file photo.jpg
```

With the plain Ollama CLI, start an interactive session and switch the GPU off first. The
CLI picks up image paths that appear in the prompt:

```text
ollama run qwen3.5:35b-a3b --think=false
>>> /set parameter num_gpu 0
>>> Transcribe all text on the plate in this image verbatim: C:\path\to\photo.jpg
```

Expect this to take minutes on the CPU. The first call also loads the model into RAM
(22 GB, which takes a while from disk). The project's scripts call the HTTP API with fixed
settings (temperature 0, context size, `num_gpu` 0, JSON schema output) passed per request,
so no global Ollama configuration is needed besides `OLLAMA_MODELS`.

## Versions and reproducibility

Ollama is outside `uv`'s control. Three things pin down a result:

| What | How to check | Where it is recorded |
|---|---|---|
| Ollama version | `ollama --version` or `GET /api/version` | table below; per extraction run (planned) |
| Model **digest** | `ollama list` (ID column) or `POST /api/show` | table below; per extraction run (planned) |
| Python client and libraries | `uv.lock` | git |

The model *tag* (`qwen3-vl:8b`) can point to a different build after a later
`ollama pull`. The **digest** identifies the exact weights. The extraction step will therefore
query `/api/version` and the model digest at the start of each run, and store both with every
row in the `extraction` table. That way, every result in the database says exactly which
runtime and weights produced it.

Ollama for Windows updates itself: it downloads new versions in the background and
installs them when restarted. When the version changes, add a row below. If the spike
results look different afterwards, compare against the previous version.

### Tested setup

| Date | Ollama | Model | Digest (ID) | Hardware | Notes |
|---|---|---|---|---|---|
| 2026-11-16 | 0.40.16 | `qwen3.5:35b-a3b` | `72aac7c28be8` | i5-6600, 32 GB DDR4-2133, CPU (`num_gpu` 0) | main candidate, 22 GB |
| 2026-11-16 | 0.40.16 | `qwen3.8:27b` | `aaee06c39dcf` | i5-6600, 32 GB DDR4-2133, CPU (`num_gpu` 0) | quality reference, 17 GB |
| 2026-11-16 | 0.40.16 | `qwen3-vl:8b` | `9cf69da2b16d` | i5-6600, 32 GB DDR4-2133, CPU (`num_gpu` 0) | default tag = *thinking* variant, ignores `think: false`; replaced by `-instruct` |
| 2026-11-17 | 0.40.16 | `qwen3-vl:8b-instruct` | `70e58e37beb1` | i5-6600, 32 GB DDR4-2133, CPU (`num_gpu` 0) | baseline, 6.2 GB |

## Hardware

- Current PC: Intel i5-6600, GIGABYTE GA-Z170-Gaming K3 (PCIe 3.0 x16), 32 GB DDR4-2133
  (4×8 GB, dual channel; upgraded Nov 2026), 256 GB SSD, be quiet! Straight Power 10 600 W,
  GPU AMD R9 380 4 GB (not usable, see step 2).
- Planned: a used **RTX 3060 12 GB**. The PSU is sufficient (~170 W, usually one 8-pin plug)
  and PCIe 3.0 is fine. Remove the AMD driver with DDU first. A larger SSD for the models
  would help.
- 12 GB runs an 8B model such as Qwen3-VL-8B quantized fully on the GPU; the 35B/27B models
  only partly. 24 GB (RTX 3090) would be needed for 32B models.

## Uninstall

Use Windows Settings, then Apps, then Ollama, then Uninstall. Then delete `X:\ollama\models` and the user
environment variable `OLLAMA_MODELS`.
