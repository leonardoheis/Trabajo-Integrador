# Cross-Platform Device Support (CPU · MPS · CUDA) Implementation Plan

**Status: not started.**

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the six hand-repeated `"cuda" if torch.cuda.is_available() else "cpu"` decisions
with one resolver that also yields Apple's Metal backend, so the same tree runs with real GPU
acceleration on macOS (MPS + Metal) and on Windows/Linux (CUDA), and correctly on CPU everywhere.
The headline bug this fixes: `n_gpu_layers()` gates GGUF offload on `torch.cuda.is_available()`,
which is `False` on every Mac, so a Metal-compiled `llama-cpp-python` still runs the 8B model
entirely on CPU.

**Architecture:** One new root-level module (`device.py`, beside the existing `model_cache.py`)
plus one new `exceptions.py`, two new `Settings` fields, and six one-to-three-line call-site
migrations. No new classes, no DI wiring changes, no endpoint or frontend changes.

**Tech Stack:** PyTorch (CUDA/MPS backends), `llama-cpp-python`, sentence-transformers, EasyOCR,
pydantic-settings; pytest for tests.

**Spec:** `docs/superpowers/specs/2026-09-02-cross-platform-device-support-design.md`

## Global Constraints

- **CUDA behaviour must not change.** On a machine where `torch.cuda.is_available()` is `True` and
  `DEVICE` is unset, every one of these call sites must resolve to exactly what it resolves to
  today. This is the acceptance bar for the whole plan.
- No test may require real accelerator hardware. Every branch is reached by patching.
- No change to `MAX_CONCURRENT_JOBS`, `job_semaphore`, the VRAM-eviction protocol
  (`_release_gpu_models()` / `unload_*`), or any model path/quantization.
- Follow `CLAUDE.md`: full type annotations, no `Any`, no `from __future__ import annotations`, no
  `TYPE_CHECKING` unless a real circular import forces it, `__init__.py` holds re-exports only.
- Phases 1-2 are the deliverable. Phase 3 (packaging) is optional and independently revertable —
  do not start it until Phase 2 is green and reviewed.

---

## Phase 1 — The resolver

### Task 1: `device.py` and its exception

**Files:**
- Create: `src/classiflow/device.py`
- Create: `src/classiflow/exceptions.py`
- Create: `tests/test_device.py`
- Modify: `src/classiflow/settings.py`

**Interfaces:**
- Produces: `Device` (type alias), `resolve_device() -> Device`, `is_gpu() -> bool`,
  `empty_device_cache() -> None`, `UnsupportedDeviceError`. Consumed by every later task.

- [ ] **Step 1: Add the settings fields**

In `settings.py`, next to the other pipeline knobs:

```python
DEVICE: str = os.getenv("DEVICE", "auto")
SLM_N_GPU_LAYERS: int = int(os.getenv("SLM_N_GPU_LAYERS", "-1"))
```

Add the matching `@property` accessors (`device`, `slm_n_gpu_layers`) — the rest of the file is
accessed exclusively through properties and nothing should read `Settings.DEVICE` directly.
Comment `SLM_N_GPU_LAYERS` with *why* it exists: on Apple Silicon, GPU memory is unified with
system RAM and the practical ceiling is a fraction of it, so a 16GB Mac offloading all layers of
an 8B Q4_K_M model plus a 3072-token KV cache can OOM; partial offload is the standard remedy and
must not require a code edit. `-1` preserves today's all-layers behaviour.

- [ ] **Step 2: Write the failing tests** — `tests/test_device.py`

Cover, with both `torch.cuda.is_available` and `torch.backends.mps.is_available` patched so the
suite gives identical results on every OS:

| Case | cuda | mps | `DEVICE` | Expected |
|---|---|---|---|---|
| CUDA present | True | False | auto | `"cuda"` |
| CUDA wins over MPS | True | True | auto | `"cuda"` |
| Apple Silicon | False | True | auto | `"mps"` |
| Neither | False | False | auto | `"cpu"` |
| Forced CPU on a CUDA box | True | False | `cpu` | `"cpu"` |
| Forced MPS, present | False | True | `mps` | `"mps"` |
| Forced CUDA, absent | False | False | `cuda` | `"cpu"` + a warning logged |
| Invalid name | — | — | `tpu` | raises `UnsupportedDeviceError` |
| Case-insensitive | True | False | `CUDA` | `"cuda"` |

Plus `empty_device_cache()`: calls `torch.cuda.empty_cache` on cuda, `torch.mps.empty_cache` on
mps, neither on cpu.

- [ ] **Step 3: Implement `exceptions.py`**

Per the CLAUDE.md convention — plain base + `@dataclass` subclass, `__post_init__` calling
`super().__init__(str(self))`:

```python
class ClassiflowError(Exception): ...


@dataclass
class UnsupportedDeviceError(ClassiflowError):
    device: str

    def __post_init__(self) -> None:
        super().__init__(str(self))

    def __str__(self) -> str:
        return f"unsupported device {self.device!r} -- expected one of: auto, cuda, mps, cpu"
```

- [ ] **Step 4: Implement `device.py`**

Per the spec's Decision 1. Two things the implementation must get right, both worth a comment:

- **Do not `lru_cache` `resolve_device()`.** A cached value leaks across tests that patch
  availability, and the underlying probes are cheap after torch's first call.
- **Use `torch.backends.mps.is_available()`, not `is_built()`.** `is_built()` is `True` on any
  macOS wheel regardless of hardware; `is_available()` additionally requires macOS 12.3+ and a
  Metal-capable device. On a non-darwin CUDA wheel it returns `False` rather than raising, so no
  platform guard is needed.

The module docstring must record the fp64 trap: Metal has no `float64`, so anything that casts to
`np.float64` must `.cpu()` first (as `bert/embeddings.py:52` already does).

- [ ] **Step 5: Verify** — `uv run pytest tests/test_device.py -v`

---

### Task 2: `n_gpu_layers()` — the actual bug

**Files:**
- Modify: `src/classiflow/ingesta/llm_provider.py`
- Create: `tests/ingesta/test_llm_provider_device.py`

**Interfaces:**
- Consumes Task 1. No signature change — `llm_provider.py:116` and `knowledge/llm/llama.py:70`
  are untouched, so pipeline and chat are both fixed by this one edit.

- [ ] **Step 1: Write the failing test**

The regression test is the Metal case: `is_gpu()` → `"mps"`, `llama_supports_gpu_offload()` →
`True`, expect `-1`. Under today's code that returns `0`. Then the full cross product:

| `is_gpu()` | `llama_supports_gpu_offload()` | Expected |
|---|---|---|
| True (cuda) | True | `Settings.slm_n_gpu_layers` (`-1`) |
| True (mps) | True | `Settings.slm_n_gpu_layers` (`-1`) ← **the bug** |
| True | False (CPU-only build) | `0` |
| False (cpu) | True | `0` |
| False | False | `0` |

Plus: `SLM_N_GPU_LAYERS=20` with a GPU present returns `20`.

- [ ] **Step 2: Implement**

```python
def n_gpu_layers() -> int:
    # llama_supports_gpu_offload() only reports whether this *build* has a GPU backend
    # compiled in (CUDA, Metal, ...), never whether a device is actually present -- so it
    # stays paired with a live runtime probe, exactly as before. What changed is that the
    # probe is now "any accelerator" rather than CUDA specifically: a Metal build on Apple
    # Silicon reports offload support and has a usable device, but torch.cuda.is_available()
    # is False there, so the old conjunction silently forced every Mac onto CPU inference.
    if is_gpu() and llama_cpp.llama_supports_gpu_offload():
        return Settings.slm_n_gpu_layers
    return 0
```

Keep the original comment's reasoning intact — the pairing is a deliberate safety property, not
redundancy, and a future reader must not "simplify" it away.

- [ ] **Step 3: Verify** — `uv run pytest tests/ingesta/test_llm_provider_device.py -v`

---

### Task 3: `empty_device_cache()` in the eviction path

**Files:**
- Modify: `src/classiflow/model_cache.py`
- Modify: `tests/test_model_cache.py` (already exists — one `TestEvictLruCache` class covering
  the cache-clear behaviour. Add a sibling `TestEmptyDeviceCache` class rather than replacing it;
  the existing reload assertion still holds and must keep passing.)

**Interfaces:**
- `evict_lru_cache()` keeps its signature. Its five callers (`unload_slm`, `unload_chat_llm`,
  `unload_bert`, `unload_kb_embedder`, `unload_duplicate_control_embedder`) are untouched.

- [ ] **Step 1: Write the failing test** — `evict_lru_cache()` on a fake cached loader calls
  `cache_clear()`, then `torch.mps.empty_cache` when the device is mps (today it calls neither).
- [ ] **Step 2: Replace lines 18-19** with `empty_device_cache()`. Preserve the existing
  `ponytail:` comment about running synchronously on the event loop.
- [ ] **Step 3: Verify** — `uv run pytest tests/test_model_cache.py -v`

**Why this matters and isn't cosmetic:** without it, the whole VRAM-isolation protocol from
`2026-08-30-chat-vram-isolation` is a no-op on Metal — the Python object is dropped but the
allocator's buffers are never returned.

---

### Task 4: BETO onto the resolved device

**Files:**
- Modify: `src/classiflow/classification/bert/classifier.py`
- Modify: `tests/classification/bert/test_classifier.py`

- [ ] **Step 1: Repoint the three existing patches**

`test_classifier.py:42`, `:57` and `:75` each patch `torch.cuda.is_available` directly. Once
`classifier.py:77` calls `resolve_device()`, those patches stop controlling the outcome — and on a
Mac the tests resolve to `"mps"` and try to `.to("mps")` a `MagicMock`. Repoint each to
`patch("classiflow.classification.bert.classifier.resolve_device", return_value="cpu")`.

**Do this step first.** It fails loudly, but only on macOS — on a Windows box the suite would stay
green while silently no longer testing what it claims to.

- [ ] **Step 2: Replace line 77** with `self.device = resolve_device()`. `classifier.py:94`
  already logs the chosen device, so the log line needs no change and becomes the operator's
  confirmation of which backend BETO landed on.
- [ ] **Step 3: Verify** — `uv run pytest tests/classification/bert -v`

**Risk note for the implementer:** this is the change most likely to hit an unimplemented MPS
operator. Downstream paths already `.cpu()` before numpy (`classifier.py:136`,
`bert/embeddings.py:52`), so OOD/SVM artifacts are unaffected. If a transformers-version-specific
gap appears, the remedy is `PYTORCH_ENABLE_MPS_FALLBACK=1` or `DEVICE=cpu` — do **not** special-case
it in code without raising it for review first.

---

### Task 5: Embedders and OCR obey the application

**Files:**
- Modify: `src/classiflow/ingesta/nodes/node4_duplicate_control.py`
- Modify: `src/classiflow/knowledge/embeddings/embedder.py`
- Modify: `src/classiflow/injections/production.py`
- Modify: `tests/ingesta/` and `tests/knowledge/` loader tests as needed

- [ ] **Step 1:** `node4_duplicate_control.py:48` and `embedder.py:16` — add
  `device=resolve_device()` to the `SentenceTransformer(...)` calls.
- [ ] **Step 2:** `injections/production.py:66` — `gpu=resolve_device()`.

Pass the **string**, not a bool. EasyOCR 1.7.2's `Reader.__init__` treats `gpu` as a device name in
its `else` branch (it is checked against `True`/`False` by identity first), so `"cuda"`, `"mps"`
and `"cpu"` all land correctly, and a forced-CPU run is finally honoured. `gpu=is_gpu()` would
work too but would re-delegate the decision to EasyOCR's own detection.

- [ ] **Step 3: Verify** — `uv run pytest tests/ingesta tests/knowledge -v`

**Why these three are in scope even though they already "work" on Mac:** all three libraries
auto-detect MPS on their own, so nothing is visibly broken. But they make the decision
*independently of the application*, which means `DEVICE=cpu` would not actually produce a CPU-only
run — the escape hatch from Task 1 would be a lie. Consistency is the deliverable here, not
functionality.

---

### Task 6: The VRAM probe

**Files:**
- Modify: `src/classiflow/classification/nodes/primary_classifier.py`

- [ ] **Step 1:** Branch `primary_classifier.py:103-104` by device — CUDA keeps
  `torch.cuda.mem_get_info()` (free/total); MPS logs `torch.mps.current_allocated_memory()`
  (allocated only, since Metal exposes no free/total equivalent); CPU logs nothing.
- [ ] **Step 2: Verify** — `uv run pytest tests/classification -v`

**Note:** this block is already marked `ponytail:` as a temporary diagnostic. Keep it minimal —
if the Stage 4 latency follow-up removes it entirely, nothing here is lost. Do not grow it into a
general memory-reporting abstraction.

---

## Phase 2 — Documentation

### Task 7: Platform support in the README

**Files:**
- Modify: `README.md`

- [ ] **Step 1:** Add a **Platform support** section immediately before **Setup**
  (`README.md:428`), with an OS × accelerator matrix marking each combination
  verified / expected / unsupported. Be honest about which ones have actually been run — there is
  no CI, so "expected" is the correct label for anything the maintainer has not personally
  executed.

- [ ] **Step 2:** Document the `llama-cpp-python` build prerequisites. This is the real install
  blocker and is currently absent: `uv.lock:2757` shows an sdist with no wheels, so every
  `uv sync` compiles it, and the backend it gets is decided by `CMAKE_ARGS` at build time.

  - **macOS:** Xcode Command Line Tools. Metal is on by default for the Apple Silicon source
    build — no `CMAKE_ARGS` needed.
  - **Windows + CUDA:** MSVC Build Tools (C++ workload) + CMake + a CUDA Toolkit matching the
    torch wheel, then `$env:CMAKE_ARGS="-DGGML_CUDA=on"` **before** `uv sync`. Without the flag
    the build silently succeeds as CPU-only, and no runtime fix in Phase 1 can rescue it.
  - **Windows/Linux CPU-only:** default build, no flags.

- [ ] **Step 3:** Document `DEVICE` and `SLM_N_GPU_LAYERS` in the settings table, including the
  Apple-Silicon partial-offload guidance, and `PYTORCH_ENABLE_MPS_FALLBACK=1` as the remedy for an
  unimplemented MPS operator.

- [ ] **Step 4:** Note in the models section that the VRAM budget comments
  (`settings.py:56-59`, `MAX_CONCURRENT_JOBS=1`) are calibrated for an 8GB NVIDIA card and are not
  re-tuned by this change.

---

## Phase 3 — Packaging (optional, do not start without approval)

### Task 8: Opt-in CPU torch extra

**Files:**
- Modify: `pyproject.toml`, `uv.lock`, `README.md`

- [ ] **Step 1:** Add conflicting `cpu` / `cu128` extras per uv's documented PyTorch pattern,
  keeping the current default so a bare `uv sync --dev` is unchanged for existing contributors.
- [ ] **Step 2:** Regenerate `uv.lock`, confirm the darwin resolution still points at plain PyPI
  and that the `nvidia-*-cu12` wheels stay `sys_platform == 'linux'`.
- [ ] **Step 3:** Document `uv sync --extra cpu`.

**Recommendation: defer this.** Nothing is broken — a GPU-less Windows box installs the CUDA wheel
and correctly falls back to CPU. The only cost is ~3GB of disk. Against that, this churns
`uv.lock` substantially and adds a second install command everyone has to know about. Nothing in
Tasks 1-7 depends on it.

---

## Verification

- [ ] `uv run poe check` — lint, typecheck, full suite with coverage, and full pre-commit.
- [ ] **CUDA regression check (hand to the user — Windows + NVIDIA box):** run one document
  end-to-end through the pipeline and one chat message. Confirm the logs show `cuda` for BETO and
  a non-zero `n_gpu_layers`, and that timings match the pre-change baseline. This is the plan's
  acceptance bar and cannot be verified from a Mac.
- [ ] **macOS check (hand to the user — Apple Silicon):** same two operations. Confirm BETO logs
  `mps`, the GGUF loads with offload (llama.cpp prints the Metal device and layer count at load),
  and no MPS operator error appears.
- [ ] **Forced-CPU check:** `DEVICE=cpu` in `.env` on either machine — confirm every one of the
  six sites reports CPU, including EasyOCR and both embedders.

Per `CLAUDE.md`, the implementer runs none of these directly: hand the exact commands to the user
and wait.
