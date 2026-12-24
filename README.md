# KIO12 v3 (security review and remediation) for KIO1

KIO12 answers KIO1's `POST /tasks` (workflow contract v1) with two capabilities: **`security_review`** and
**`secure_code_remediation`**. It runs as one container, `kio12`, on the KIO1 Docker network. This repository holds the
service code; the model file (GGUF) is **provided separately**.

> **KIO1 needs a task timeout of at least 600 s** (default: 60 s). See step 6.

## Build and run from a clean clone

You need Docker with Compose v2, `make`, `curl`, the NVIDIA Container Toolkit and one NVIDIA GPU with at least 12 GB
(details: [Requirements](#requirements)). The build itself needs no GPU. Run steps 1 and 3 in the repository root.

**1. Get the Google tokenizer.** This downloads 6 small files (32 MB) of `google/gemma-4-12B-it` from Hugging Face at
a fixed revision (no account needed) into `assets/tokenizer/` and checks their sha256.

```bash
make tokenizer
```

**2. Place the GGUF** (provided separately; not public, do not redistribute). Keep the file name.

| | |
|---|---|
| File name | `kio12-v3-gemma4-12b-ft-plain-e3-Q4_K_M.gguf` |
| Size | 7,381,377,920 bytes (7.4 GB) |
| sha256 | `16887038c42974ed5d9c7e9eb90899fc4aeaf04b1dbf20f84f117a7c3f40d222` |

```bash
sudo mkdir -p /srv/kio12/models
sudo cp /path/to/kio12-v3-gemma4-12b-ft-plain-e3-Q4_K_M.gguf /srv/kio12/models/
echo "16887038c42974ed5d9c7e9eb90899fc4aeaf04b1dbf20f84f117a7c3f40d222  /srv/kio12/models/kio12-v3-gemma4-12b-ft-plain-e3-Q4_K_M.gguf" | sha256sum -c
sudo chmod -R a+rX /srv/kio12/models        # the container user (uid 10012) must be able to read it
```

**3. Build the image** `kio12-v3:handover` (9.1 GB; the model is not in the image). Optionally run the tests in a
container (no GPU, no model).

```bash
make build-handover
make test-container        # optional
```

**4. Configure `.env`.** The defaults fit the steps above. Check `KIO12_GGUF_DIR` (the directory of step 2) and
`KIO12_GPU_DEVICE` (index from `nvidia-smi -L`). Run steps 4 to 7 in `handover/`.

```bash
cd handover
cp .env.example .env && chmod 600 .env
```

**5. Start** on the KIO1 network. The first start checks the GGUF's sha256.

```bash
docker network inspect kio1-network >/dev/null 2>&1 || docker network create kio1-network
docker compose up -d --wait
docker compose ps                                 # kio12 ... (healthy)
```

**6. Register in KIO1 and raise its timeout.** Add the entry from `handover/agents.kio12.json` to KIO1's `agents.json`:

```json
"KIO12": {"endpoint": "http://kio12:8000/tasks"}
```

**Required timeout:** KIO1 waits at most 60 s for a task (`kio1.orchestrator/workflow/planner.py:23`,
`TASK_TIMEOUT_SECONDS = 60`). The same constant sets the HTTP timeout (`planner.py:304`) and the `deadline_at` sent to
the agent (`planner.py:460-463`). With thinking on, a KIO12 review takes **minutes** per code unit, so with 60 s almost
every review ends as KIO1 outcome `unknown`. Allow at least **600 s per code unit**. We tested with this change:

```python
TASK_TIMEOUT_SECONDS = int(os.environ.get("KIO1_TASK_TIMEOUT_SECONDS", "600"))
```

`POST /tasks` needs no token by default, as for KIO3 on the isolated network. To require one:
- set `KIO12_KIO1_TOKEN` in KIO12's `.env`;
- add `"token_env": "<VAR>"` to the entry;
- set `<VAR>` to the same value in the KIO1 container (`planner.py:86-88`).

**7. Run the request check.** It runs in a container on `kio1-network`, so it reaches `kio12` exactly as KIO1 does, and
checks the replies with KIO1's own rules (`planner.py:307-342`). It makes three real reviews of small functions
(a few minutes each), and checks an unsupported capability, a duplicate request, an expired deadline, a header/body key
mismatch and a wrong `agent_id`.

```bash
docker run --rm --network kio1-network -v "$PWD/scripts/kio1_request_check.py:/check.py:ro" \
  --entrypoint python kio12-v3:handover /check.py --mode real --uc2 ''
# ... {"checks": 10, "passed": 10, "failed": []}
```

## Capabilities

| Capability | Result |
|---|---|
| `security_review` | Verdict and findings per code unit; also the model's corrected code when it gives one |
| `secure_code_remediation` | The same fields, but a `vulnerable` verdict always comes with corrected code; without it the task fails with `REMEDIATION_UNAVAILABLE` |

- Both use the same single model call per code unit, so they take the same time. If a step lists both in
  `capabilities`, KIO12 makes one model call and returns the remediation result, which contains the review fields.
  Prefer that to two separate steps.
- The other KIO12 names in KIO1's `capabilities.json` (`remediate_vulnerable_code`, `runtime_security_check`,
  `detect_network_intrusions`, `prioritize_countermeasures`) are not supported and return `UNSUPPORTED_CAPABILITY`.

> **The suggested fix is model output.** `secure_code` is not compiled, tested or checked by KIO12. It can be wrong
> or incomplete, or change behaviour. A person must review and test it before use; do not apply or deploy it
> automatically.

**What runs inside:**
- the model: a fine-tuned Gemma 4 12B, a GGUF file served by Ollama inside the container, thinking on;
- a small API service.

**Ports:**

| Port | Use | Published on the host |
|---|---|---|
| `8000` | KIO1 endpoint (`/tasks`) | Never; reachable only on the Docker network |
| `8001` | Optional Ollama-compatible `/api/chat` with a Bearer token, used by UC2 | Only if you set `KIO12_UC2_PORT` |

The layout follows the KIO3 deployment: service name = DNS name, external network `kio1-network`, no host ports.

## Repository contents

| Path | Purpose |
|---|---|
| `kio12/` | The service: KIO1 endpoint, optional UC2 endpoint, mapping, prompts, answer parser |
| `Dockerfile`, `Makefile` | Image targets `runtime`, `test` and `handover` (runtime + tokenizer); `make help` lists the commands |
| `handover/docker-compose.yml`, `handover/.env.example` | The deployment used above (GPU, external network, read-only model mount, no ports) |
| `handover/docker-compose.uc2-port.yml` | Optional: publish the UC2 endpoint on a host port |
| `handover/agents.kio12.json` | KIO1 registry entry for KIO12 |
| `handover/scripts/kio1_request_check.py` | KIO1-style request checks against a running `kio12` |
| `handover/scripts/verify_handover.sh` | Deployment check in a clean Docker daemon (mock backend; starts a privileged `docker:dind` container) |
| `docker/` | Entry point, Ollama model records, and the development compose files used by `make up` (tokenizer mounted, root `.env`) |
| `tests/` | Tests with the mock backend |

Parts of `kio12/` (`schemas.py`, `tasks.py`, `store.py`) and the compose layout are adapted from
[AI4SWENG-KIO3](https://github.com/ai4sweng/AI4SWENG-KIO3), branch `feat/kio1-integration`, commit `f6ea34a`; the
source files name the KIO3 code they follow.

## Requirements

| Item | Value |
|---|---|
| GPU | 1 NVIDIA GPU. Tested: RTX PRO 4000 Blackwell, 24 GB, driver 595.112.07. Ollama 0.40.21 ships CUDA 12 and CUDA 13 runners |
| Host software | NVIDIA driver, [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/) (`docker run --rm --gpus all ubuntu nvidia-smi` must work), Docker Engine with Compose v2 (tested: 29.10.2 / v5.8.1) |
| VRAM (Q4_K_M) | **8.8 GB**: Ollama runner 8,766 MiB peak at 32K context, measured in this container over a 52 min test; model fully on the GPU. A 12 GB GPU is the practical minimum; do not share it with other models unless the sum fits |
| Disk | Image 9.1 GB. GGUF 7.4 GB. Volumes < 100 MB. Plan ~25 GB including the build cache |
| Network | Build: Docker Hub, Ubuntu packages, PyPI and Hugging Face. Run time: none, no downloads, no telemetry |
| CPU / RAM | Container memory (docker stats) 4.8 GiB after load, peak 10.3 GiB during reviews. This figure includes page cache of the memory-mapped GGUF (7.4 GB), which the kernel can reclaim; we did not test a memory limit. Plan ≥ 12 GB free RAM. CPU load is low (generation runs on the GPU) |

## Operation: start, health check, stop

Run these in `handover/`.

```bash
docker compose up -d --wait                       # KIO1 endpoint only
# or, with the UC2 port:
docker compose -f docker-compose.yml -f docker-compose.uc2-port.yml up -d --wait

docker compose ps                                 # kio12 ... (healthy)
docker exec kio12 python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/health').read().decode())"
# {"status":"ok","agent_id":"KIO12"}
docker compose logs -f kio12                      # IDs, status and durations only; no code is logged
docker compose down                               # stop; volumes are kept
```

**At start-up the container:**
1. checks the GGUF's sha256. Start to healthy took 15.8 s on our machine (file in page cache); it is longer from a cold disk; after that the result is cached by file size and mtime.
2. registers the model in its internal Ollama. **The weights are not copied**; Ollama reads them from the
   read-only mount.
3. starts the API.

`/health` returns 503 until the model is registered. The model loads on the GPU at the **first request**,
which adds **~30 s** once (29.9 s measured); it then stays loaded.

**Changing variant** (only if we also provide the Q8_0 file; Q4_K_M is the measured build):
1. put the other GGUF in `KIO12_GGUF_DIR`;
2. set `KIO12_MODEL_VARIANT` to match;
3. run `docker compose up -d --wait`.

## Example requests and replies

### `security_review`

This is the request KIO1 builds for a step (`planner.py:436-463`). It is sent as `POST http://kio12:8000/tasks`
with headers `Content-Type: application/json` and `Idempotency-Key: <idempotency_key>`.

```json
{
  "schema_version": "1.0",
  "workflow_id": "wf-demo-1",
  "step_id": "s1",
  "agent_id": "KIO12",
  "capability": "security_review",
  "task": "Security review of the given C function.",
  "data": {
    "code": "#include <string.h>\nvoid copy_name(char *dst, const char *src) {\n    char buf[16];\n    strcpy(buf, src);\n    dst[0] = buf[0];\n}\n",
    "language": "C"
  },
  "dependency_results": {},
  "idempotency_key": "3553acb8...850c",
  "deadline_at": "2026-12-24T10:10:00+00:00"
}
```

Reply: HTTP 200 after the review is finished. The shape is shown below.
- The verdict, CWE, lines and texts come from the model.
- The values shown are illustrative (shape taken from our mock-backend test), not a real model answer.

```json
{
  "schema_version": "1.0", "workflow_id": "wf-demo-1", "step_id": "s1", "agent_id": "KIO12",
  "idempotency_key": "3553acb8...850c",
  "status": "succeeded",
  "result": {
    "result_schema": "kio12-security-review/provisional-1",
    "verdict": "vulnerable",
    "reviews": [{
      "unit": {"source": "data.code", "path": null, "language": "C", "code_sha256": "898aacc5..."},
      "verdict": "vulnerable",
      "format_ok": true,
      "findings": [{"cwe_id": "CWE-120",
                    "cwe_name": "Buffer Copy without Checking Size of Input ('Classic Buffer Overflow')",
                    "lines": [4, 4], "severity": "High", "explanation": "<model text>"}],
      "secure_code": "<corrected code from the model>",
      "rationale": null,
      "stats": {"prompt_tokens": 359, "output_tokens": 7600, "done_reason": "stop",
                "duration_ms": 150000, "prompt_variant": 5}
    }],
    "model": {"name": "kio12-v3-gemma4-12b-ft-q4km", "variant": "q4km", "gguf_sha256": "16887038...d222",
              "thinking": true, "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
              "seed": 0, "num_ctx": 32768, "max_output_tokens": 24576, "backend": "ollama"}
  }
}
```

### `secure_code_remediation`

The request is the same; only `capability` changes (and `task`, which KIO1 writes):

```json
{
  "schema_version": "1.0",
  "workflow_id": "wf-demo-1",
  "step_id": "s2",
  "agent_id": "KIO12",
  "capability": "secure_code_remediation",
  "task": "Propose a secure version of the given C function.",
  "data": {
    "code": "#include <string.h>\nvoid copy_name(char *dst, const char *src) {\n    char buf[16];\n    strcpy(buf, src);\n    dst[0] = buf[0];\n}\n",
    "language": "C"
  },
  "dependency_results": {},
  "idempotency_key": "81c0d7e2...4f19",
  "deadline_at": "2026-12-24T10:20:00+00:00"
}
```

Reply (illustrative values, as above):

```json
{
  "schema_version": "1.0", "workflow_id": "wf-demo-1", "step_id": "s2", "agent_id": "KIO12",
  "idempotency_key": "81c0d7e2...4f19",
  "status": "succeeded",
  "result": {
    "result_schema": "kio12-secure-code-remediation/provisional-1",
    "verdict": "vulnerable",
    "reviews": [{
      "unit": {"source": "data.code", "path": null, "language": "C", "code_sha256": "898aacc5..."},
      "verdict": "vulnerable",
      "format_ok": true,
      "findings": [{"cwe_id": "CWE-120",
                    "cwe_name": "Buffer Copy without Checking Size of Input ('Classic Buffer Overflow')",
                    "lines": [4, 4], "severity": "High", "explanation": "<model text>"}],
      "secure_code": "<corrected code from the model>",
      "rationale": null,
      "stats": {"prompt_tokens": 359, "output_tokens": 7600, "done_reason": "stop",
                "duration_ms": 150000, "prompt_variant": 5}
    }],
    "model": {"...": "as above"}
  }
}
```

- **Verdict `secure`:** `succeeded`, with `"secure_code": null` and
  `"note": "No vulnerability was found, so no change is proposed."` in that review.
- **Verdict `vulnerable` without usable corrected code** (missing, empty, or identical to the input): `failed` with
  `REMEDIATION_UNAVAILABLE`. KIO12 never fills in code itself. A `security_review` task on the same code still
  returns the verdict.

### Errors

**Error replies** are still HTTP 200, with `"status": "failed"` and `"error": {"code", "message", "retryable"}`.

| Code | Meaning |
|---|---|
| `UNSUPPORTED_CAPABILITY` | A capability is not `security_review` or `secure_code_remediation` |
| `INVALID_INPUT` | No code found, or more than 4 code units |
| `UNSUPPORTED_LANGUAGE` | The language is not one of the supported 8 |
| `INPUT_TOO_LONG` | The prompt exceeds 32K tokens |
| `DEADLINE_EXCEEDED` | Out of time (retryable) |
| `MODEL_UNAVAILABLE` | The model is not available (retryable) |
| `OUTPUT_TRUNCATED` | The model hit its output limit (24,576 tokens) or the 32K context before finishing its answer. The partial answer is **not** accepted, even if it already contains a verdict. The message says which limit was hit and where it stopped. Not retryable: the same input gives the same output |
| `MODEL_OUTPUT_UNPARSEABLE`, `MODEL_REPEAT_LIMIT` | The model's answer had no verdict, or Ollama aborted a repeating answer |
| `REMEDIATION_UNAVAILABLE` | Only for `secure_code_remediation`: the verdict is `vulnerable`, but the model gave no usable corrected code. Not retryable |
| `INTERNAL_ERROR` | Unexpected error (retryable) |

**Other behaviour:**
- A repeated request with the same idempotency key gets the stored reply. The store survives restarts.
- The same key with a different body is rejected with `IDEMPOTENCY_CONFLICT`.
- A duplicate sent while the first is still running gets HTTP 409.
- **Only complete answers are accepted.** A cut-off answer returns `failed` / `OUTPUT_TRUNCATED`. In our GPU
  test this happened for 3 of 19 reviews:
  - one typical function, where the reasoning used the whole output limit;
  - 2 of the 4 largest inputs (6,400 and 10,600 prompt tokens), cut off mid-answer.
- A complete answer that does not follow the exact answer template but has a `VERDICT` line still succeeds,
  with `"format_ok": false`, no findings, and the raw `answer` text. Exception: for `secure_code_remediation` with a
  `vulnerable` verdict it has no usable code, so it returns `REMEDIATION_UNAVAILABLE`.
- Contract-level problems return HTTP 400/401/413/415, as in KIO3: a bad header, a wrong `agent_id`, or unknown
  fields.

## Typical latency

Measured on 2026-12-18 on our workstation (RTX PRO 4000 Blackwell 24 GB) with the Q4_K_M GGUF, through KIO1
(local copy, task timeout 600 s), one task at a time, 19 `security_review` tasks. `secure_code_remediation` makes the same model call and was not
measured separately:

| Input | Reviews | Median | p90 | Max |
|---|---|---|---|---|
| Typical functions (350-1,030 prompt tokens) | 12 | **109 s** | 173 s | 408 s |
| Long inputs (1,400-16,500 prompt tokens, up to 54 kB of code) | 7 | 237 s | — | 414 s |
| All | 19 | **117 s** | 377 s | 414 s |
| First request after start (model load) | | +30 s once | | |

- Generation speed is ~61 tokens/s. The time is almost all reasoning tokens (mean 6,200 for typical functions),
  and it varies a lot from input to input: 7.5 s to 408 s.
- **Upper bound:** a review stops at 24,576 generated tokens, which is **~7 minutes**. Budget at least
  **600 s per code unit** in KIO1's timeout.
- Requests that do not reach the model take < 0.01 s: validation errors, replays, unsupported capability.
- Units are reviewed one after another, and one review runs at a time per GPU. Parallel KIO1 dispatches to
  KIO12 queue up, and the queueing time counts against each task's deadline.

## Input and output mapping (provisional: please confirm or correct)

The KIO1 contract does not define `data` or `result` for these capabilities (`docs/workflow-contract.md`). This is
what KIO12 currently does. It is one function on our side and easy to change.

**Input:**
1. **Where KIO12 looks for code** (the first that matches wins):
   - `data.code` (+ `data.language`, optional `data.path`);
   - `data.files: [{path, content, language?}]`;
   - fenced code blocks in `task`;
   - code in `dependency_results`: objects with `content`/`code` and `path`/`language`, or fenced blocks in
     strings, e.g. the output of a code-generating KIO.
2. **Languages:** Python, C, C++, SystemC, Verilog, SystemVerilog, VHDL and RISC-V assembly. The language is
   taken from `language`, else the code fence, else the file extension.
3. **One code unit per review:** each file or snippet is reviewed separately, up to 4 per task. They are never
   concatenated.
4. **The `task` text is not given to the model.** The model was trained on a fixed instruction; `task` is
   used only to find code in it.

**Output:**
5. **`result` as shown above:**
   - an overall `verdict`: `vulnerable` if any unit is;
   - per unit: findings (CWE, line range, severity, explanation), corrected code, statistics.
   - `secure_code_remediation` has its own `result_schema` and adds a `note` to secure units.
   - The model's reasoning text is not returned.
6. **A failure of any unit fails the whole task.** There are no partial results.
