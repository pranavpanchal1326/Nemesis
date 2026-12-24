# Model Inventory

Every model NEMESIS runs, why it was chosen, what it costs, and what its licence
permits. Cached into the `modelcache` Docker volume so the stack runs with no
internet (§6.6, §38.1).

```bash
nem models          # fetch and verify
nem models-verify   # verify from cache with the network disabled
```

## Inventory

| Model | Purpose | Size | Device | Licence |
|---|---|---|---|---|
| **CLIP ViT-B-32** (`laion2b_s34b_b79k`) | Zero-shot classification (§43.1) + image embeddings for dedup Stage 2 (§14.1) | ~600 MB | CPU | MIT (code), CC-BY-4.0 (LAION weights) |
| **multilingual-e5-small** (`intfloat`) | Text embeddings for dedup Stage 2 across Hindi/Marathi/English (ADR-0003) | ~470 MB | CPU | MIT |
| **faster-whisper small** (int8) | Voice-complaint transcription (§8.4) | ~500 MB | CPU | MIT |
| **BlazeFace short-range** (`.tflite`) | Face blurring before any persistence (§22.1) | 224 KB | CPU | Apache-2.0 |
| **llama3.1:8b** (Ollama, host) | Investigation Agent reasoning (§12.4) | ~4.9 GB | **GPU** | Llama 3.1 Community Licence |

Cached weights total **~3.0 GB**; the Ollama model lives in the host's own store.

## Licence note for commercialisation

Four of the five are permissive (MIT / Apache-2.0 / CC-BY). **`llama3.1:8b` is
not.** The Llama 3.1 Community Licence requires attribution, carries an
acceptable-use policy, and requires a separate licence from Meta above 700 M
monthly active users. That threshold is irrelevant at pilot scale but is a real
term to record before a B2G procurement review, where licence provenance gets
audited.

If a fully permissive stack is ever required, the swap point is
`NEMESIS_OLLAMA__MODEL` — Qwen2.5 (Apache-2.0) is the blueprint's own stated
alternative (§8.4) and needs no code change.

## Device allocation (ADR-0002)

```
RTX 5060, 8 GB VRAM  ->  Ollama only
Ryzen 7, 8 cores     ->  CLIP, Whisper, e5, MediaPipe, SSIM
```

The dGPU is Blackwell (sm_120), unsupported by stable CUDA 12.4 torch wheels,
and `llama3.1:8b` already consumes ~5.5 GB of its VRAM under context. §27.1
budgets classification as CPU-bound, which this CPU meets.

## Verification is not a file check

`fetch_models.py` loads and executes every model rather than checking that files
exist. A present file proves nothing — truncated downloads, incompatible weight
formats, and missing companion files all surface only at inference time.

| Model | What the smoke test proves |
|---|---|
| CLIP | Both towers run a forward pass and agree on 512 dimensions, matching the `halfvec(512)` column the dedup index is built on |
| e5 | **Cross-lingual ordering**: the same complaint in Hindi and English scores closer than an unrelated complaint. This is the exact check `all-MiniLM-L6-v2` fails, and failing it silently is what would break dedup for Hindi/Marathi reporters |
| Whisper | Full CTranslate2 load path executes; a broken int8 conversion fails here |
| MediaPipe | The Tasks runtime initialises and detects on a real frame |
| Ollama | The configured model is actually present on the host |

Measured on the reference machine: cross-lingual similarity **0.884** vs
unrelated **0.814** — correct ordering, and the margin is a useful baseline to
watch if the model is ever changed.

## Air-gap proof

The meaningful test is not "offline flag set" but "no network interface":

```bash
docker run --rm --network none \
  -e HF_HOME=/models/hf -e TORCH_HOME=/models/torch -e XDG_CACHE_HOME=/models/cache \
  -v aicivicoperationsagent_modelcache:/models -w /app \
  aicivicoperationsagent-worker-ml python scripts/fetch_models.py --verify
```

Expected result: **all four cached models pass, Ollama fails.** That failure is
correct — Ollama is a host network service, not a cached weight. Anything else
passing would mean a hidden network dependency.

## Measured performance (Phase 9)

Two of these models now have numbers rather than reputations. Both are
reproduced by one command and both are published whether or not they flatter the
choice:

```bash
nem f1
```

| Model | What was measured | Result |
|---|---|---|
| **multilingual-e5-small** | Per-category precision/recall/F1 over a stratified held-out set of authored citizen-voice complaints in `en`/`hi`/`mr` | macro **F1 0.595**, micro 0.629, coverage 0.72, on the curves a new municipality is provisioned with (ADR-0084); 0.677 when each report is scored on its own language's prompts, as the pipeline does; p95 67 ms per example against §27.1's 10 s budget |
| **BlazeFace short-range** | §22.1 distant-face recall as a function of face width, on a controlled stimulus in a 640×480 frame | **recall 1.00 at 80 px, 0.00 at 72 px** on its own — 12.5% of that frame, not a size; with `trust/tiling.py`, 1.00 from 20 px in any frame |
| **CLIP ViT-B-32** | *Accuracy not measured.* No licence-clean corpus of photographed civic defects exists here, and scoring against rendered scenes would measure the renderer. The gate does prove the tower runs end to end on a real submission | — |

### Inference cost, per model

Measured on the reference CPU, single forward pass, model load excluded:

| Pass | p50 | p95 | Note |
|---|---:|---:|---|
| `encode_text` (e5) | 34 ms | 34 ms | one complaint |
| `encode_image` (CLIP) | 112 ms | 129 ms | one 64×64 RGB frame |
| `transcribe` (Whisper), 7 s of English | 6.6 s | 7.1 s | five runs, on a shared machine |
| `transcribe`, 28 s of English | 7.5 s | 9.0 s | the same |
| `transcribe`, 56 s of English | 14.9 s | 16.8 s | two windows, so twice |

**Whisper reads thirty seconds at a time, and pays for all thirty whatever is in
them**: 4 s, and then 32 ms for every token it writes. Tokens are where languages
part. By its own tokenizer, the corpus's English runs to 1.3 a word, Hindi to 4.8
and Marathi to 7.4, so a full window should take about 14 s in Hindi and 18 in
Marathi. Those two are worked out, at 2.2 words a second, and not timed: there is
no licensed speech here in either (G3).

**So a voice note is thirty seconds** (`NEMESIS_PERCEPTION__MAX_AUDIO_SECONDS`).
One window fits the 30 s §27.1 gives the whole pipeline in every language, and two
do not. The 10 s given to classifying is another matter: about eleven seconds of
Marathi uses that up on this CPU. The recorder stops itself at the limit, so
nothing said into this product is cut. A longer clip sent some other way is heard
up to it, and its `media_transcribed` event says `cut_short`.

This section used to say 1.15× real time and a breach at about eight seconds. Both
were one two-second clip, stretched, and the clip was a tone rather than speech.
It also said 300 s was the most we would transcribe. Nothing read that setting. An
hour of speech fits the upload limit and is 120 windows, eight minutes at the
least, in a task that is stopped after four and a half with nothing kept.

Transcription is still the first thing to shed when the ml queue backs up, and
`perception_audio_transcription` is the kill switch for it.

Full report, per-locale breakdown, confusion pairs and the caveats that matter:
[`docs/reports/perception-f1.md`](reports/perception-f1.md).

## The distant-face limitation, and how it was closed

`blaze_face_short_range` is tuned for faces within roughly 2 m of the camera.
Street photography of infrastructure defects often contains **small, distant
bystanders**, which is precisely the population §22.1 requires be blurred.
MediaPipe 1.x's Tasks API no longer ships the legacy full-range detector.

**The limit was written down wrong.** Phase 9 measured it in a 640×480 frame —
found at 80 px, missed at 72 — and it has been quoted as "80 px" since. The model
scales whatever it is given to 128×128, so it is a share of the frame and not a
size: about 11% of the width, whatever the width. In a photograph 4032 px wide
that is **444 px**, which is the person being photographed and nobody else.

`trust/tiling.py` looks at the picture whole and then in overlapping windows, each
small enough that a 20 px face fills its eighth, and looks twice more at anything
it finds. Same model. Measured 2026-12-20 through the registered detector, on one
real face placed in textured scenes, six per size. A face counts when **all of it**
is under the blur, not when a box overlaps it:

| Faces wholly blurred, by width | 16 px | 20 px | 24–900 px | Time per photo |
|---|---|---|---|---|
| 1600×1200 | 0.33 | **1.00** | 1.00 | 0.6 s |
| 4032×3024 | 0.33 | **1.00** | 1.00 | 4.6 s |

20 px is the promise (`face_detector_min_face_pixels`): EN 62676-4 puts
recognising somebody you know at 125 px per metre, and a face is about 16 cm wide.
It is a promise about the copy we keep, which is why that copy's long edge is
capped at 4096 px before anything is looked for. Another 360 placements at 800×600,
from 20 to 140 px and wherever the windows happened to cut them, were all wholly
blurred too.

**It blurs some gravel too.** On the same scenes with nobody in them it found
nothing at 1600×1200. At 4032×3024 it found nothing on brick or grass and 49 on
gravel, in a scene that is one texture laid out twelve times, so about four places.
Two more looks would have left 28. They are not there because each is also a chance
to drop a real face.

What this does not establish is recall on real bystanders — turned away, in
shadow, half behind a bus. That needs the photograph corpus (G1). The curve in
[`reports/perception-f1.md`](reports/perception-f1.md) is the old detector's and
stands until `nem f1` is next run. Photographs redacted before this carry a
`detector_id` with no `+tiled:` in it, so they can be found and done again.

## Changing a model

1. Update `nemesis.config.ModelSettings` — never a call site.
2. Write an ADR if the change alters embedding dimensions, licensing, or device
   allocation. A dimension change is a schema migration, not a config tweak.
3. Run `nem models`; the smoke tests will reject a model whose dimensions
   disagree with the database columns.
4. Re-run `nem f1` and compare against `docs/reports/perception-f1.md`. A
   model swap without a measured comparison is a guess, and this is the
   comparison — the report records the `model_ids` every number was produced
   with, so the two runs are attributable rather than merely adjacent.
