# Gemini Nano Banana 3 — API Guardrails & Best Practices

Reference manual for `nano-banana-studio` (`model="gemini-nano-banana-3"`, `Interactions API` `v1beta`).

---

## 1. Full Mode & Parameter Matrix

| Mode (`nb_cli.py`) | `input` Structure | `generation_config` | `response_format` | Hard Constraints |
| :--- | :--- | :--- | :--- | :--- |
| `generate` | `[text]` | `{"thinking_level": "minimal"\|"medium"\|"high"}` | `type="image"`, `image_size="1K"\|"2K"\|"4K"\|"8K"`, `mime_type`, optional `aspect_ratio`, optional `background="transparent"` | `transparent` requires `image/png`; uppercase `K` only |
| `edit` | `[image..., text]` + optional `previous_interaction_id` | `{"thinking_level": ...}` | Same as `generate` | Pass `--prev-id` to avoid re-uploading intermediate images |
| `replace` (Hard Mask) | `[base_image (ref=base_image), mask (ref=mask), text]` | `{"thinking_level": "high"}` (recommended) | `type="image"`, `image_size`, `mime_type` | Lossless PNG mask, 1:1 with **EXIF-transposed** `base_image`; `>127` editable, `<=127` locked |
| `segment` (Single) | `[clean_image, text]` | `{"thinking_level": "high"}` | `type="image"`, `image_size`, `mime_type="image/png"`, `background="transparent"` | No `checkerboard` / `white background` in prompt |
| `segment` (Dual Redbox) | `[clean_image, marked_redbox_image, text]` | `{"thinking_level": "high"}` | `type="image"`, `image_size`, `mime_type="image/png"`, `background="transparent"` | Prompt must instruct extracting from Image 1 using Image 2's red box only, excluding red pixels |
| `decompose` | `[image, text]` | `{"thinking_level": "high"}` | `type="image"`, `image_size`, `mime_type="image/png"`, `background="auto"` | **NEVER** set `background="transparent"`; parse `interaction.steps` (`step.type == "model_output"`) |
| `upscale` | `[image]` (**no text!**) | `{"image_config": {"task": "upscale"}}` | `type="image"`, `image_size="2K"\|"4K"\|"8K"`, `mime_type` | **NEVER** pass text prompt or `aspect_ratio`; 1K→8K must run 2 steps (`1K→2K→8K`) |

---

## 2. Common API Pitfalls & Remedies

### 2.1 Forbidden / Ineffective Parameters
- **NEVER** pass `max_output_tokens`: can truncate or fail image responses in `Interactions API`.
- **DO NOT** rely on `temperature` or `top_p`: they do not control image diffusion quality; control reasoning/fidelity with `thinking_level` (`minimal` for fast drafts, `medium` for standard generation, `high` for complex edits, masks, segmentation, and layer decomposition).
- **NEVER** use lowercase `1k`/`2k`/`4k`/`8k` in `image_size` — always uppercase (`"1K"`, `"2K"`, `"4K"`, `"8K"`).

### 2.2 EXIF Orientation Trap (Hard Mask & Redbox)
Smartphone photos (JPEG/HEIC) often store pixels rotated 90°/270° with an EXIF `Orientation` tag (e.g. `6` or `8`). If the browser displays the rotated image while Python reads raw un-transposed dimensions, the exported mask will be transposed (`H×W` vs `W×H`) and fail 1:1 matching.
- `nb_cli.py` always applies `ImageOps.exif_transpose()` before serving `/image` to `selector.html` and before encoding `base_image` to the API, guaranteeing exact 1:1 pixel alignment.

### 2.3 Transient Errors & Timeout
- Client timeout must be `300_000` ms (300s) because `4K`/`8K` generation, `thinking_level="high"`, and multi-layer `decompose` can take 30–120+ seconds.
- Retry `503 UNAVAILABLE` and `429 RESOURCE_EXHAUSTED` with exponential backoff + jitter (handled automatically by `nb_cli.py`, up to 5 attempts).

---

## 3. Transparent PNG & Layer Recomposition Tips

### 3.1 Clean Alpha Cutouts (`generate --transparent` / `segment`)
- **Do NOT** mention `"transparent checkerboard"`, `"white background"`, or `"isolated on white"` — these bias the model toward painting fake checkerboards or white halos.
- **Do** describe clean edges, natural lighting, and subject boundaries:
  - Good: `"The ceramic espresso cup and saucer only, crisp edges, preserve natural specular highlights."`
- For semi-transparent objects (glass, smoke, hair), use `--thinking high` and `--size 2K` or `4K`.

### 3.2 Re-compositing Decomposed Layers (`decompose`)
`decompose` outputs `layer_0.png` (typically background) through `layer_N.png` (mid-ground, foreground objects, text overlays):
1. Inspect each `layer_*.png` before compositing — `layer_0.png` is usually the opaque background plate, while upper layers carry RGBA alpha channels.
2. You can edit a single layer independently with `nb_cli.py edit` or `replace`, then composite back bottom-to-top using Pillow `Image.alpha_composite(canvas, layer)`:
   ```python
   from PIL import Image
   layers = [Image.open(f"out/layers/layer_{i}.png").convert("RGBA") for i in range(n)]
   canvas = layers[0]
   for fg in layers[1:]:
       canvas = Image.alpha_composite(canvas, fg)
   canvas.save("out/recomposed.png")
   ```

---

## 4. Watermark, Logo & Unwanted Text Removal Prompt Templates

When removing watermarks, timestamps, or stray objects while keeping the rest of the scene untouched, prefer **`replace` (Hard Mask)** with `--interactive` over global `edit`.

### 4.1 Hard Mask Watermark / Timestamp Removal (`replace`)
Paint slightly outside the watermark edges (3–8 px feather margin) in `--interactive` mode, then use:
```text
Remove the watermark and text inside the masked area completely. Seamlessly reconstruct the underlying texture, lighting, grain, and color continuity from the surrounding unmasked pixels with zero artifacts or blurring.
```

### 4.2 Hard Mask Stray Object / Passerby Removal (`replace`)
```text
Remove the person/object inside the masked region. Naturally inpaint the occluded background geometry, floor/wall perspective lines, shadows, and ambient lighting so it blends seamlessly with the locked surrounding scene.
```

### 4.3 Hard Mask Product / Element Swap (`replace`)
```text
Replace the masked region with <NEW_OBJECT>. Match the exact camera perspective, focal blur, directional shadows, color temperature, and film grain of the locked surrounding scene.
```

### 4.4 Crowded-Scene Dual-Image Cutout (`segment --interactive`)
Draw a tight red box around the target in the interactive canvas and keep `--prompt` focused on the distinguishing attributes of the boxed target (e.g., `"The silver wristwatch on the left person's wrist"`). The CLI automatically wraps it with the dual-image exclusion instruction so red-box pixels never bleed into the alpha cutout.

---

## 5. Debug Mode Pricing Reference (`gemini-nano-banana-3`)

Standard Interactions API pricing used by `nb_cli.py` (`debug_cost`, enabled by default; disable with `--no-debug`):

| Item | Rate | Typical Tokens / Image | Est. Cost (USD) |
| :--- | :--- | :--- | :--- |
| Output Image **1K** | \$30.00 / 1M img tokens | 1,120 | ~\$0.0336 |
| Output Image **2K** | \$30.00 / 1M img tokens | 1,680 | ~\$0.0504 |
| Output Image **4K** | \$30.00 / 1M img tokens | 3,780 | ~\$0.1134 |
| Output Image **8K** | \$30.00 / 1M img tokens | 11,340 | ~\$0.3402 |
| Input (Text + Ref Images) | \$1.50 / 1M tokens | ~1,120 / ref image | ~\$0.0017 / image |
| Text & Thinking Output | \$7.50 / 1M tokens | varies by `thinking_level` | metered |

- Multi-layer `decompose` bills per generated layer image.
- Two-step `upscale` (`1K → 2K → 8K`) sums both steps (`2K` + `8K`, ~\$0.39+).

