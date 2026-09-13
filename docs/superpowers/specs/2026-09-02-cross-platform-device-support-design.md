# Cross-Platform Device Support (CPU · MPS · CUDA) — Design Spec

## Status

Draft — pending user review.

## Context

Classiflow currently has exactly one accelerator decision, repeated by hand in six places:

```python
"cuda" if torch.cuda.is_available() else "cpu"
```

That covers Windows/Linux + NVIDIA (the machine the project was developed on) and degrades to CPU
everywhere else. It never yields Apple's Metal backend, so on macOS every model — BETO, both
sentence-transformers embedders, EasyOCR's detector/recognizer, and the two GGUF models under
llama.cpp — runs on CPU even when the machine has a perfectly usable GPU.

The most damaging instance is `ingesta/llm_provider.py:17-23`:

```python
def n_gpu_layers() -> int:
    if torch.cuda.is_available() and llama_cpp.llama_supports_gpu_offload():
        return -1
    return 0
```

`torch.cuda.is_available()` is `False` on every Mac. So even when `llama-cpp-python` has been
built with Metal (which is the *default* for the source build on Apple Silicon, so this is the
common case, not an exotic one), the conjunction is `False` and the 8B GGUF loads with
`n_gpu_layers=0`. A Mac user gets full CPU inference on a ~4.9GB Q4_K_M model with no warning and
no way to override it. Both GGUF consumers route through this one function
(`llm_provider.py:116`, `knowledge/llm/llama.py:70`), so the single fix covers pipeline *and*
chat.

The intent behind that conjunction is sound and must be preserved: `llama_supports_gpu_offload()`
reports only whether *this build* has a GPU backend compiled in, never whether a device is
actually present. It needs to be paired with a live runtime probe. The bug is that the probe is
CUDA-specific rather than "is there any accelerator".

### What is already correct — do not touch

- **Torch wheel selection by platform.** `pyproject.toml:81-89` routes torch to the cu128 index
  for `sys_platform != 'darwin'` and to plain PyPI for darwin. `uv.lock` resolves this cleanly
  (`2.11.0+cu128` vs `2.12.1`), and the `nvidia-*-cu12` transitive wheels are marked
  `sys_platform == 'linux'`, so a macOS sync never pulls them.
- **Windows process/stream handling.** `api/runner.py:11-14` and `api/app.py:28-34` re-`dup` the
  inherited fds because W&B's captured handles raise `OSError [WinError 1]` in the spawned
  subprocess, with `errors="replace"` guarding cp1252. `frontend/runner.py:11-15` resolves
  `npm.cmd` through `shutil.which` and avoids `shell=True`.
- **No POSIX-only APIs.** No `fcntl`, `signal`, `os.setsid`, or `preexec_fn` anywhere in `src/`.
  Every path is built with `pathlib`.
- **CPU never crashes.** Every CUDA call already sits behind an `is_available()` guard.

This spec therefore does **not** introduce cross-platform support from nothing. It replaces a
binary CUDA/CPU decision with a three-way one, and closes the packaging/documentation gaps that
make a from-scratch install fail on a machine that isn't the original dev box.

### Inventory — every device decision point

| # | Site | Today | Problem |
|---|---|---|---|
| 1 | `ingesta/llm_provider.py:17-23` `n_gpu_layers()` | `torch.cuda.is_available() and llama_supports_gpu_offload()` | Metal builds get `n_gpu_layers=0`. Feeds both `llm_provider.py:116` and `knowledge/llm/llama.py:70`. |
| 2 | `classification/bert/classifier.py:77` | `self.device = "cuda" if ... else "cpu"` | BETO never reaches MPS. Also the value logged at `:94`. |
| 3 | `model_cache.py:18-19` `evict_lru_cache()` | `torch.cuda.empty_cache()` | MPS allocator is never drained, so eviction frees the Python object but not the Metal buffers. |
| 4 | `injections/production.py:66` | `easyocr.Reader(..., gpu=True)` | Hardcoded. EasyOCR 1.7.2 (the pinned version) falls back to MPS on `gpu=True` — confirmed in the v1.7.2 source — so OCR is in fact the **only** component already GPU-accelerated on a Mac today. But it cannot be forced off, and it disagrees with whatever the rest of the app decided. |
| 5 | `ingesta/nodes/node4_duplicate_control.py:39-51` `get_sentence_model()` | no `device=` argument | sentence-transformers auto-detects (so MPS is used), but the app has no say — a forced-CPU run would silently still use the GPU. |
| 6 | `knowledge/embeddings/embedder.py:12-19` `get_sentence_model()` | no `device=` argument | Same as #5. |
| 7 | `classification/nodes/primary_classifier.py:103-104` | `torch.cuda.mem_get_info()` | CUDA-only API. The probe is silently dead on MPS, where the equivalent is `torch.mps.current_allocated_memory()`. |
| 8 | `classification/bert/embeddings.py:19-21,49` | `LoadedModel.device: str` | Already parameterised — the caller supplies it. No change needed; listed for completeness. |

Note that #4, #5 and #6 are not *broken* on macOS — their libraries auto-detect MPS on their own.
They are listed because they make the device decision **independently of the application**, which
is exactly what breaks the escape hatch in Decision 2 below. Consistency is the goal, not just
functionality.

### Install-time gaps (independent of the runtime code)

- **`llama-cpp-python` ships sdist only** (`uv.lock:2757` — a 70MB `.tar.gz`, no wheels). Every
  `uv sync` compiles it. That needs CMake plus a C/C++ toolchain, and the backend it compiles is
  decided by `CMAKE_ARGS` at build time. None of this appears in the README, whose setup section
  (`README.md:429-433`) is `uv sync --dev` and nothing else. A Windows contributor without MSVC
  Build Tools gets a compiler error; a Windows contributor *with* them but without
  `-DGGML_CUDA=on` gets a silent CPU-only build that no runtime fix can rescue.
- **Non-NVIDIA Windows/Linux downloads ~3GB of CUDA wheels for nothing.** The marker is
  `sys_platform != 'darwin'`, not "has an NVIDIA GPU". It works (CPU fallback is correct), it is
  purely wasteful.
- **No CI.** `.github/workflows/` does not exist. No platform is verified except the maintainer's
  local machine, so any of this can regress unnoticed.

## Goals

1. One place decides the accelerator; every model loader asks that place.
2. macOS Apple Silicon gets real GPU acceleration for GGUF (Metal) and torch (MPS).
3. CUDA behaviour on Windows/Linux is bit-for-bit unchanged when a CUDA device is present.
4. A user can force a specific backend (notably CPU) without editing code.
5. A from-scratch install on each supported platform is documented and reproducible.

## Non-goals

- ROCm / DirectML / Intel XPU. The resolver's shape leaves room for them; no support is written.
- Making the pipeline *fast* on CPU or MPS. Correct device selection only — the VRAM budget
  comments in `settings.py:56-59` stay calibrated for an 8GB NVIDIA card.
- Adding CI. Called out as a gap; scoped out of this change.
- Multi-GPU / device index selection (`cuda:1`).

## Decisions

### 1. `src/classiflow/device.py` — the single resolver

New module at package root, beside `model_cache.py`. Root placement mirrors `model_cache.py`,
which is the existing precedent for a cross-cutting torch helper imported by `ingesta/`,
`classification/`, and `knowledge/` alike. Putting it under any one of those packages would force
the other two to import across sibling trees.

```python
Device = Literal["cuda", "mps", "cpu"]


def resolve_device() -> Device:
    """The accelerator every model loader should use.

    Deliberately NOT lru_cache'd: the call is cheap after torch's first probe, and a
    cached value would leak across tests that patch availability (see Risk 4).
    """
    forced = Settings.device.lower()
    if forced != "auto":
        return _validated(forced)
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def is_gpu() -> bool:
    return resolve_device() != "cpu"


def empty_device_cache() -> None:
    """Drain the active backend's caching allocator. No-op on CPU."""
    device = resolve_device()
    if device == "cuda":
        torch.cuda.empty_cache()
    elif device == "mps":
        torch.mps.empty_cache()
```

`torch.backends.mps.is_available()` (not `is_built()`) is the right probe: `is_built()` is true on
any macOS wheel, `is_available()` additionally requires macOS 12.3+ and a Metal-capable device.
Both `torch.mps` and `torch.backends.mps` exist on the pinned torch (verified on 2.8+; the lock
resolves 2.12.1 for darwin), and on a non-darwin CUDA wheel `torch.backends.mps.is_available()`
returns `False` rather than raising — so no platform guard is needed around it.

`_validated()` raises `UnsupportedDeviceError` for an unknown string, and logs a warning +
falls back to `"cpu"` when the forced device is a valid name but is not actually available.
Forcing a device that isn't there should be loud but not fatal — the common case is a stale `.env`
carried between machines. The exception lives in a new `src/classiflow/exceptions.py` beside
`device.py`, following the per-service `exceptions.py` convention in CLAUDE.md (plain base class,
`@dataclass` subclass, `__post_init__` calling `super().__init__(str(self))`).

### 2. Settings escape hatch

Two new fields in `settings.py`:

```python
DEVICE: str = os.getenv("DEVICE", "auto")             # auto | cuda | mps | cpu
SLM_N_GPU_LAYERS: int = int(os.getenv("SLM_N_GPU_LAYERS", "-1"))
```

`DEVICE` exists because auto-detection is wrong often enough to matter: an MPS run that hits an
unimplemented operator, a CUDA card busy with something else, an A/B of CPU vs GPU output. It is
also the only way to make Decisions 4-6 (EasyOCR, both embedders) obey the application instead of
their libraries' own auto-detection.

`SLM_N_GPU_LAYERS` matters specifically for Metal. On CUDA, "offload everything or nothing" is a
reasonable binary because VRAM is a separate, known pool. On Apple Silicon, GPU memory is unified
with system RAM and the practical ceiling is a *fraction* of it (`recommendedMaxWorkingSetSize`);
a 16GB Mac offloading all 32 layers of an 8B Q4_K_M model plus a 3072-token KV cache is a real
OOM risk. Partial offload (`n_gpu_layers=20`) is the standard remedy and must be reachable without
a code change. `-1` keeps today's meaning (all layers) as the default.

### 3. `n_gpu_layers()` rework

```python
def n_gpu_layers() -> int:
    # llama_supports_gpu_offload() only reports whether this *build* has a GPU backend
    # compiled in (CUDA, Metal, ...), never whether a device is actually present -- so it
    # stays paired with a live runtime probe, exactly as before. What changes is that the
    # probe is now "any accelerator" (device.is_gpu()) rather than CUDA specifically: a
    # Metal build on Apple Silicon reports offload support and has a usable device, but
    # torch.cuda.is_available() is False there, so the old conjunction silently forced
    # every Mac onto CPU inference.
    if is_gpu() and llama_cpp.llama_supports_gpu_offload():
        return Settings.slm_n_gpu_layers
    return 0
```

Preserves the original safety property, extends the probe, and threads the partial-offload setting
through. No call site changes (`llm_provider.py:116`, `knowledge/llm/llama.py:70`).

### 4. Call-site migrations

| Site | Change |
|---|---|
| `bert/classifier.py:77` | `self.device = resolve_device()` |
| `model_cache.py:18-19` | `empty_device_cache()` |
| `injections/production.py:66` | `gpu=resolve_device()` — a **string**, not a bool. Verified against the pinned v1.7.2 tag: `Reader.__init__` identity-checks `gpu` against `True`/`False` first and treats any other value as a device name (`else: self.device = gpu`), so `"cuda"`/`"mps"`/`"cpu"` all land correctly and a forced CPU is finally honoured. **Sharp edge:** that `else` branch skips EasyOCR's own availability check — it trusts the caller. Safe here, because `resolve_device()` only returns `"mps"` when `torch.backends.mps.is_available()` and downgrades a forced-but-absent device to `"cpu"` first, but it moves responsibility for the guard into our resolver. Worth a comment at the call site. |
| `node4_duplicate_control.py:48` | add `device=resolve_device()` to the `SentenceTransformer(...)` call |
| `knowledge/embeddings/embedder.py:16` | add `device=resolve_device()` |
| `primary_classifier.py:103-104` | branch the probe: CUDA keeps `mem_get_info()` (free/total); MPS logs `torch.mps.current_allocated_memory()` (allocated only — Metal exposes no free/total equivalent); CPU logs nothing. |

The BETO change is the one with real behavioural risk on Mac — see Risk 1.

### 5. Packaging: an opt-in CPU extra

Recommended, but **lower priority than the runtime work and separable from it** — nothing is
broken today, it is only wasteful.

Keep the existing default (cu128 for non-darwin, PyPI for darwin) so `uv sync --dev` keeps working
unchanged for everyone. Add a conflicting `cpu` extra using uv's documented PyTorch pattern:

```toml
[project.optional-dependencies]
cpu = ["torch>=2.7.1"]
cu128 = ["torch>=2.7.1"]

[tool.uv]
conflicts = [[{ extra = "cpu" }, { extra = "cu128" }]]
```

with `[tool.uv.sources]` keyed on the extra. A contributor on a GPU-less Windows box then runs
`uv sync --extra cpu` and saves ~3GB.

The cost is honest and worth stating: this churns `uv.lock` substantially and adds a second
install command to document. If the team decides the 3GB is acceptable, dropping this decision
costs nothing else in the spec — nothing in Decisions 1-4 depends on it.

### 6. Documentation

README gains a **Platform support** section immediately before **Setup**:

- A matrix of OS × accelerator × status (verified / expected / unsupported).
- Build prerequisites for `llama-cpp-python`, which is the actual install blocker:
  - **macOS**: Xcode Command Line Tools. Metal is on by default for the Apple Silicon source
    build — no `CMAKE_ARGS` needed.
  - **Windows + CUDA**: MSVC Build Tools (C++ workload) + CMake + a CUDA Toolkit matching the
    torch wheel, then `$env:CMAKE_ARGS="-DGGML_CUDA=on"` **before** `uv sync`.
  - **Windows/Linux CPU-only**: default build, no flags.
- The `DEVICE` and `SLM_N_GPU_LAYERS` settings, with the Apple-Silicon partial-offload note.
- `PYTORCH_ENABLE_MPS_FALLBACK=1` as the documented remedy for an unimplemented MPS operator.

## Risks

1. **MPS operator coverage for BETO.** Moving `AutoModelForSequenceClassification` to `mps` is the
   riskiest change here. Standard BERT forward passes are well covered, and the codebase's own
   downstream paths already `.cpu()` before touching numpy (`classifier.py:136`,
   `bert/embeddings.py:52`), so the OOD/SVM artifacts are unaffected. Residual risk is a
   transformers-version-specific gap. *Mitigation:* `DEVICE=cpu` is a one-line `.env` escape, and
   the resolver logs the chosen device at load (`classifier.py:94` already logs it).
2. **fp64 on MPS.** Metal does not support `float64`. `bert/embeddings.py:52` casts to `float64`
   *after* `.cpu()`, so it is safe as written — but this is a trap for future code and belongs in
   the module docstring of `device.py`.
3. **Unified-memory OOM on Metal.** Addressed by `SLM_N_GPU_LAYERS` (Decision 2). Not addressed
   automatically — no VRAM-budget auto-tuning is in scope.
4. **Test patching moves.** `tests/classification/bert/test_classifier.py:42,57,75` each patch
   `torch.cuda.is_available` directly. Once `classifier.py` calls `resolve_device()`, those
   patches no longer control the outcome, and on a developer's Mac the tests would resolve to
   `"mps"` and try to move a `MagicMock` onto a Metal device. They must be repointed at
   `classiflow.device.resolve_device`. This is a hard failure, not a subtle one — but it fails
   only on macOS, so it would pass CI-less review on a Windows box.
5. **`Settings.device` name collision.** `settings.py` uses pydantic-settings; `model_config` is
   already declared, and pydantic reserves the `model_` prefix — `device` is unreserved and safe,
   but the property accessor convention used throughout that file (`slm_seed`, `chat_model_path`)
   must be followed rather than reading `Settings.DEVICE` directly.

## Test strategy

- **New `tests/test_device.py`** — `resolve_device()` across the matrix (cuda available; cuda
  absent + mps available; neither; each forced value; a forced-but-absent value falling back with
  a warning; an invalid value raising). Both `torch.cuda.is_available` and
  `torch.backends.mps.is_available` are patched, so the suite is platform-independent — it must
  produce identical results on the maintainer's Windows box and on a Mac.
- **New `tests/ingesta/test_llm_provider_device.py`** — `n_gpu_layers()` over the cross product of
  `is_gpu()` × `llama_supports_gpu_offload()`, plus the `SLM_N_GPU_LAYERS` passthrough. The
  Metal-build-on-Mac case (offload supported, device `mps`) is the regression test for the actual
  bug.
- **`tests/test_model_cache.py`** — `empty_device_cache()` calls the right backend's
  `empty_cache()` and is a no-op on CPU.
- **Migration of the three existing patches** in `tests/classification/bert/test_classifier.py`.
- No test may call a real accelerator. Everything is patched; the suite stays CPU-only in the
  sense that matters (it never needs hardware), while exercising all three branches.

## Out of scope

ROCm/DirectML/XPU · CI workflows · multi-GPU · CPU/MPS performance tuning · changing
`MAX_CONCURRENT_JOBS` or the VRAM-eviction protocol · quantization changes.
