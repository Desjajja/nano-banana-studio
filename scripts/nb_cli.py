#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "google-genai>=1.0.0",
#   "Pillow>=10.0.0",
#   "python-dotenv>=1.0.0",
# ]
# ///
"""
Nano Banana Studio CLI — Unified wrapper for Gemini Nano Banana 3 (Interactions API v1beta)
with Human-in-the-Loop HTML5 Canvas interactive selection (--interactive).
"""

from __future__ import annotations

import argparse
import base64
import datetime
import io
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageOps

SCRIPT_DIR = Path(__file__).resolve().parent
SELECTOR_HTML_PATH = SCRIPT_DIR / "selector.html"

MODEL_NAME = "gemini-nano-banana-3"
API_VERSION = "v1beta"
CLIENT_TIMEOUT_MS = 300_000
VALID_SIZES = ("1K", "2K", "4K", "8K")
TRANSPARENT_FORBIDDEN_WORDS = ("checkerboard", "white background", "checkered background")

# Standard API pricing (USD per 1M tokens) for Gemini Nano Banana 3
PRICE_INPUT_PER_M = 1.50
PRICE_TEXT_THOUGHT_PER_M = 7.50
PRICE_IMAGE_OUTPUT_PER_M = 30.00
IMAGE_OUTPUT_TOKENS_BY_SIZE: dict[str, int] = {
    "1K": 1120,
    "2K": 1680,
    "4K": 3780,
    "8K": 11340,
}
DEFAULT_INPUT_IMAGE_TOKENS = 1120  # ~$0.00168 per reference image tile estimate
USD_TO_CNY = 7.20


# ---------------------------------------------------------------------------
# Environment & Image Utilities
# ---------------------------------------------------------------------------


def load_env_files() -> None:
    """Load .env.local and .env from CWD and project root without overriding existing env vars."""
    candidates = [
        Path.cwd() / ".env.local",
        Path.cwd() / ".env",
        SCRIPT_DIR.parent / ".env.local",
        SCRIPT_DIR.parent / ".env",
    ]
    seen: set[Path] = set()
    try:
        from dotenv import load_dotenv  # type: ignore

        for p in candidates:
            rp = p.resolve()
            if rp not in seen and rp.is_file():
                seen.add(rp)
                load_dotenv(dotenv_path=rp, override=False)
        return
    except ImportError:
        pass

    # Lightweight fallback parser when python-dotenv is not installed
    for p in candidates:
        rp = p.resolve()
        if rp in seen or not rp.is_file():
            continue
        seen.add(rp)
        for raw_line in rp.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def resolve_api_key() -> str:
    """Resolve Gemini API key from supported environment variables."""
    load_env_files()
    for var in ("GOOGLE_AI_STUDIO_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    raise RuntimeError(
        "Missing API key. Set GOOGLE_AI_STUDIO_API_KEY, GEMINI_API_KEY, or GOOGLE_API_KEY "
        "(environment variable or .env.local / .env)."
    )


def load_exif_corrected_image(image_path: Path) -> Image.Image:
    """Open an image and apply EXIF orientation transpose so pixel dimensions match visual display."""
    if not image_path.is_file():
        raise FileNotFoundError(f"Image not found: {image_path}")
    with Image.open(image_path) as img:
        corrected = ImageOps.exif_transpose(img)
        if corrected.mode not in ("RGB", "RGBA"):
            corrected = corrected.convert("RGB")
        else:
            corrected = corrected.copy()
    return corrected


def image_to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_image_part(
    img: Image.Image,
    reference_type: Literal["base_image", "mask"] | None = None,
) -> dict[str, Any]:
    """Build an Interactions API image input part from an EXIF-corrected PIL Image."""
    png_bytes = image_to_png_bytes(img)
    part: dict[str, Any] = {
        "type": "image",
        "data": base64.b64encode(png_bytes).decode("ascii"),
        "mime_type": "image/png",
    }
    if reference_type is not None:
        part["annotations"] = [
            {
                "type": "image_metadata",
                "reference_type": reference_type,
            }
        ]
    return part


def validate_mask_dimensions(base_img: Image.Image, mask_path: Path) -> Image.Image:
    """Verify mask/marked image matches EXIF-corrected base image 1:1 in pixel dimensions."""
    if not mask_path.is_file():
        raise FileNotFoundError(f"Mask/marked image not found: {mask_path}")
    with Image.open(mask_path) as m:
        mask_img = ImageOps.exif_transpose(m).copy()
    if mask_img.size != base_img.size:
        raise ValueError(
            f"Dimension mismatch: base image (EXIF-corrected) is {base_img.width}x{base_img.height}, "
            f"but '{mask_path}' is {mask_img.width}x{mask_img.height}. Must match 1:1."
        )
    return mask_img


HARD_MASK_MIN_PIXELS = 512 * 512
HARD_MASK_MAX_PIXELS = 2048 * 2048
HARD_MASK_MAX_EDGE = 2048
HARD_MASK_MAX_ASPECT = 8.0


def prepare_hard_mask_base_image(img: Image.Image) -> tuple[Image.Image, dict[str, Any]]:
    """
    Ensure base_image satisfies Hard Mask API constraints:
    - Aspect ratio <= 8:1
    - Pixel budget between 512x512 and 2K (<= 2048x2048 and max edge <= 2048)
    Automatically scales proportionally with LANCZOS if out of range.
    """
    w, h = img.size
    ratio = max(w, h) / max(1, min(w, h))
    if ratio > HARD_MASK_MAX_ASPECT:
        raise ValueError(
            f"Hard Mask base_image aspect ratio {ratio:.2f}:1 exceeds maximum 8:1 ({w}x{h})."
        )

    pixels = w * h
    scale = 1.0
    if pixels > HARD_MASK_MAX_PIXELS or max(w, h) > HARD_MASK_MAX_EDGE:
        scale_px = (HARD_MASK_MAX_PIXELS / pixels) ** 0.5
        scale_edge = HARD_MASK_MAX_EDGE / max(w, h)
        scale = min(scale_px, scale_edge)
    elif pixels < HARD_MASK_MIN_PIXELS:
        scale = (HARD_MASK_MIN_PIXELS / pixels) ** 0.5

    if abs(scale - 1.0) > 1e-4:
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))
        # Guard against rounding slightly over 2K budget
        while nw * nh > HARD_MASK_MAX_PIXELS or max(nw, nh) > HARD_MASK_MAX_EDGE:
            nw = max(1, nw - 1)
            nh = max(1, nh - 1)
        resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
        print(
            f"[info] Resized base_image to fit Hard Mask 512..2K budget: {w}x{h} -> {nw}x{nh}",
            file=sys.stderr,
            flush=True,
        )
        return resized, {"resized": True, "original_size": [w, h], "adjusted_size": [nw, nh]}

    return img, {"resized": False, "original_size": [w, h], "adjusted_size": [w, h]}


def binarize_mask_image(mask_img: Image.Image) -> Image.Image:
    """Convert mask image to strict lossless binary (0 or 255) grayscale PNG."""
    gray = mask_img.convert("L")
    return gray.point(lambda p: 255 if p > 127 else 0, mode="L")


def ensure_mask_has_white_pixels(mask_img: Image.Image) -> None:
    """Verify Hard Mask contains at least one white (>127) pixel to prevent 400 INVALID_ARGUMENT."""
    _min_v, max_v = mask_img.convert("L").getextrema()
    if max_v <= 127:
        raise ValueError(
            "Hard Mask must contain at least one white (>127) pixel. "
            "Draw at least one box or brush stroke before submitting."
        )


def warn_transparent_prompt(prompt: str) -> None:
    lower = prompt.lower()
    hits = [w for w in TRANSPARENT_FORBIDDEN_WORDS if w in lower]
    if hits:
        print(
            f"[warn] Prompt contains terms that degrade alpha transparency: {', '.join(hits)}. "
            "Prefer describing only the subject with no background description.",
            file=sys.stderr,
        )


def validate_response_format(
    size: str,
    mime_type: str,
    transparent: bool = False,
    background: str | None = None,
    aspect_ratio: str | None = None,
) -> dict[str, Any]:
    if size not in VALID_SIZES:
        raise ValueError(f"Invalid image_size '{size}'. Must be uppercase: {', '.join(VALID_SIZES)}.")
    bg = "transparent" if transparent else background
    if bg == "transparent" and mime_type == "image/jpeg":
        raise ValueError("background='transparent' cannot be combined with mime_type='image/jpeg'. Use 'image/png'.")

    fmt: dict[str, Any] = {
        "type": "image",
        "image_size": size,
        "mime_type": "image/png" if bg == "transparent" else mime_type,
    }
    if bg is not None:
        fmt["background"] = bg
    if aspect_ratio:
        fmt["aspect_ratio"] = aspect_ratio
    return fmt


# ---------------------------------------------------------------------------
# Gemini Nano Banana 3 Client & Retry Wrapper
# ---------------------------------------------------------------------------


def create_client() -> Any:
    """Initialize Google GenAI client pinned to v1beta with 300s timeout."""
    api_key = resolve_api_key()
    try:
        from google import genai  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Missing dependency 'google-genai'. Run with `uv run scripts/nb_cli.py ...` "
            "or install via `pip install google-genai Pillow python-dotenv`."
        ) from exc

    return genai.Client(
        api_key=api_key,
        http_options={"api_version": API_VERSION, "timeout": CLIENT_TIMEOUT_MS},
    )


def _is_retryable_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 503):
        return True
    msg = str(exc).upper()
    if any(token in msg for token in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
        return True
    return False


def call_interaction_with_retry(
    client: Any,
    *,
    input_payload: Any,
    generation_config: dict[str, Any],
    response_format: dict[str, Any],
    previous_interaction_id: str | None = None,
    max_retries: int = 5,
    base_delay: float = 2.0,
) -> Any:
    """Call client.interactions.create with exponential backoff on 429/503."""
    kwargs: dict[str, Any] = {
        "model": MODEL_NAME,
        "input": input_payload,
        "generation_config": generation_config,
        "response_format": response_format,
    }
    if previous_interaction_id:
        kwargs["previous_interaction_id"] = previous_interaction_id

    for attempt in range(max_retries):
        try:
            return client.interactions.create(**kwargs)
        except Exception as exc:
            if not _is_retryable_error(exc) or attempt == max_retries - 1:
                raise
            delay = base_delay * (2**attempt) + random.uniform(0.2, 1.0)
            print(
                f"[retry] Transient API error ({exc.__class__.__name__}: {exc}). "
                f"Attempt {attempt + 1}/{max_retries}, retrying in {delay:.1f}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
    raise RuntimeError("Unreachable retry loop exit.")


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _decode_image_data(data: Any) -> bytes | None:
    if data is None:
        return None
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        if data.startswith("data:") and "," in data:
            data = data.split(",", 1)[1]
        return base64.b64decode(data)
    return None


def _collect_images_from_items(items: Any) -> list[tuple[bytes, str]]:
    found: list[tuple[bytes, str]] = []
    if not items:
        return found
    for item in items:
        item_type = _get_field(item, "type")
        if item_type == "image":
            raw = _decode_image_data(_get_field(item, "data"))
            if raw:
                mime = _get_field(item, "mime_type", "image/png") or "image/png"
                found.append((raw, mime))
            continue

        # Handle nested inline_data or content/parts containers
        inline = _get_field(item, "inline_data")
        if inline is not None:
            raw = _decode_image_data(_get_field(inline, "data"))
            if raw:
                mime = _get_field(inline, "mime_type", "image/png") or "image/png"
                found.append((raw, mime))

        for nested_key in ("outputs", "content", "parts"):
            nested = _get_field(item, nested_key)
            if isinstance(nested, list):
                found.extend(_collect_images_from_items(nested))
    return found


def extract_images_from_interaction(interaction: Any, *, multi_step: bool = False) -> list[tuple[bytes, str]]:
    """
    Extract image bytes from an Interactions API response.
    For layer decomposition (multi_step=True), walks interaction.steps where step.type == 'model_output'.
    """
    images: list[tuple[bytes, str]] = []
    steps = _get_field(interaction, "steps") or []
    outputs = _get_field(interaction, "outputs") or []

    if multi_step:
        for step in steps:
            if _get_field(step, "type") == "model_output":
                images.extend(_collect_images_from_items([step]))
        if not images and outputs:
            images.extend(_collect_images_from_items(outputs))
    else:
        if outputs:
            images.extend(_collect_images_from_items(outputs))
        if not images and steps:
            for step in steps:
                if _get_field(step, "type") == "model_output":
                    images.extend(_collect_images_from_items([step]))

    if not images:
        raise RuntimeError("No image output returned by Gemini Nano Banana 3 interaction.")
    return images


def default_dated_output_path(
    *,
    command: str,
    input_image: Path | None = None,
    suffix_tag: str = "",
    mime_type: str = "image/png",
    is_dir: bool = False,
) -> Path:
    """
    Build default daily-archived output path under <base_dir>/out/YYYY-MM-DD/.
    - If input_image is given: <input_image.parent>/out/YYYY-MM-DD/...
    - Otherwise (e.g. text-to-image generate): <cwd>/out/YYYY-MM-DD/...
    """
    now = datetime.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H%M%S")
    base_dir = input_image.resolve().parent if input_image is not None else Path.cwd()
    out_dir = base_dir / "out" / date_str
    stem = input_image.stem if input_image is not None else "gen"
    tag = f"_{suffix_tag}" if suffix_tag else ""
    if is_dir:
        return out_dir / f"{stem}_{command}{tag}_{time_str}"
    ext_map = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    ext = ext_map.get(mime_type, ".png")
    return out_dir / f"{stem}_{command}{tag}_{time_str}{ext}"


def open_in_default_viewer(path: Path) -> None:
    """Open generated image (or output folder) in the OS default viewer (Preview on macOS)."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        print(f"[warn] Could not open '{path}' in default viewer: {exc}", file=sys.stderr)


def save_image_bytes(raw_bytes: bytes, output_path: Path, open_viewer: bool = False) -> dict[str, Any]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(raw_bytes)
    with Image.open(output_path) as img:
        info = {
            "path": str(output_path.resolve()),
            "width": img.width,
            "height": img.height,
            "format": img.format,
            "mode": img.mode,
        }
    if open_viewer:
        open_in_default_viewer(output_path)
    return info


def _extract_modality_tokens(entries: Any) -> dict[str, int]:
    """Parse Interactions API *_tokens_by_modality (list of {modality, tokens/token_count} or dict)."""
    result: dict[str, int] = {}
    if not entries:
        return result
    if isinstance(entries, dict):
        for k, v in entries.items():
            if isinstance(v, (int, float)) and v >= 0:
                result[str(k).lower()] = int(v)
        return result
    if isinstance(entries, list):
        for item in entries:
            mod = _get_field(item, "modality")
            cnt = _get_field(item, "tokens")
            if cnt is None:
                cnt = _get_field(item, "token_count")
            if mod is not None and isinstance(cnt, (int, float)) and cnt >= 0:
                key = str(getattr(mod, "value", mod)).lower()
                # Normalize enum strings like "modality.image" -> "image"
                if "." in key:
                    key = key.rsplit(".", 1)[-1]
                result[key] = result.get(key, 0) + int(cnt)
    return result


def _extract_usage_tokens(interaction: Any) -> dict[str, int]:
    """Extract exact token usage from Interactions API interaction.usage."""
    usage = _get_field(interaction, "usage") or _get_field(interaction, "usage_metadata")
    if not usage:
        return {}

    def pick(*keys: str) -> int:
        for k in keys:
            v = _get_field(usage, k)
            if isinstance(v, (int, float)) and v >= 0:
                return int(v)
        return 0

    out_by_mod = _extract_modality_tokens(_get_field(usage, "output_tokens_by_modality"))
    out_img = out_by_mod.get("image", 0) or pick("output_image_tokens", "image_output_tokens")
    out_text = out_by_mod.get("text", 0)

    return {
        "input_tokens": pick("total_input_tokens", "input_tokens", "prompt_token_count"),
        "cached_tokens": pick("total_cached_tokens", "cached_content_token_count"),
        "thought_tokens": pick("total_thought_tokens", "total_thoughts_tokens", "thoughts_tokens", "thoughts_token_count"),
        "output_tokens": pick("total_output_tokens", "output_tokens", "candidates_token_count"),
        "output_image_tokens": out_img,
        "output_text_tokens": out_text,
    }


def build_cost_summary(
    *,
    output_sizes: list[str],
    input_image_count: int = 0,
    prompt_chars: int = 0,
    interactions: list[Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Calculate debug cost breakdown for Gemini Nano Banana 3 Interactions API calls.
    Directly uses exact API-returned token counts from interaction.usage (including
    total_input_tokens, total_thought_tokens, and output_tokens_by_modality) multiplied
    by the documented per-1M-token USD unit prices; falls back to tier estimates only in dry-run
    or when usage metadata is absent.
    """
    actual_in = 0
    actual_thought = 0
    actual_out_img = 0
    actual_out_text = 0
    actual_out_total = 0
    has_actual_usage = False

    for inter in interactions or []:
        u = _extract_usage_tokens(inter)
        if any(u.values()):
            has_actual_usage = True
            actual_in += u.get("input_tokens", 0)
            actual_thought += u.get("thought_tokens", 0)
            actual_out_img += u.get("output_image_tokens", 0)
            actual_out_text += u.get("output_text_tokens", 0)
            actual_out_total += u.get("output_tokens", 0)

    est_image_tokens = sum(IMAGE_OUTPUT_TOKENS_BY_SIZE.get(s, 1680) for s in output_sizes)
    image_tokens = actual_out_img if actual_out_img > 0 else est_image_tokens

    est_in_tokens = input_image_count * DEFAULT_INPUT_IMAGE_TOKENS + max(0, prompt_chars // 3)
    input_tokens = actual_in if actual_in > 0 else est_in_tokens

    # Text & thinking output tokens are both billed at $7.50 / 1M tokens
    if actual_out_text > 0 or actual_thought > 0:
        text_thought_tokens = actual_out_text + actual_thought
    elif actual_out_total > image_tokens:
        text_thought_tokens = actual_out_total - image_tokens
    else:
        text_thought_tokens = 0

    input_usd = (input_tokens / 1_000_000) * PRICE_INPUT_PER_M
    thought_usd = (text_thought_tokens / 1_000_000) * PRICE_TEXT_THOUGHT_PER_M
    image_usd = (image_tokens / 1_000_000) * PRICE_IMAGE_OUTPUT_PER_M
    total_usd = input_usd + thought_usd + image_usd
    total_cny = total_usd * USD_TO_CNY

    label = "实际花费" if (has_actual_usage and not dry_run) else "预估花费"
    return {
        "mode": "dry_run_estimate" if dry_run else ("api_usage" if has_actual_usage else "tier_estimate"),
        "model": MODEL_NAME,
        "output_sizes": output_sizes,
        "output_image_count": len(output_sizes),
        "tokens": {
            "input": input_tokens,
            "text_and_thinking": text_thought_tokens,
            "image_output": image_tokens,
        },
        "cost_usd": round(total_usd, 6),
        "cost_cny_approx": round(total_cny, 4),
        "summary": (
            f"本次生图{label}: ${total_usd:.4f} (约 ¥{total_cny:.2f}) | "
            f"输出规格: {' + '.join(output_sizes)} ({len(output_sizes)}张) | "
            f"Tokens(in/think+text/img): {input_tokens}/{text_thought_tokens}/{image_tokens}"
        ),
    }


def emit_result(payload: dict[str, Any], cost_info: dict[str, Any], debug: bool = True) -> None:
    """Print JSON result to stdout and (when debug=True) attach cost info + stderr summary."""
    if debug:
        payload["debug_cost"] = cost_info
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if debug:
        print(f"[debug-cost] {cost_info['summary']}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Human-in-the-Loop Local HTML5 Canvas Interactive Selector
# ---------------------------------------------------------------------------


def run_interactive_selector(
    image_path: Path,
    mode: Literal["mask", "redbox"],
    output_path: Path,
    prompt: str = "",
    open_browser: bool = True,
    timeout: int = 600,
    annotated_output_path: Path | None = None,
    base_img_override: Image.Image | None = None,
    center_default: bool = False,
) -> dict[str, Any]:
    """
    Start an ephemeral localhost HTTP server serving selector.html and the EXIF-corrected image.
    Blocks until the user submits or cancels in the browser, then writes 1:1 PNG(s) to disk.
    """
    if not SELECTOR_HTML_PATH.is_file():
        raise FileNotFoundError(f"Selector HTML not found: {SELECTOR_HTML_PATH}")

    base_img = base_img_override if base_img_override is not None else load_exif_corrected_image(image_path)
    base_png_bytes = image_to_png_bytes(base_img)
    selector_html_bytes = SELECTOR_HTML_PATH.read_bytes()

    done_event = threading.Event()
    result_box: dict[str, Any] = {
        "status": "timeout",
        "image_bytes": None,
        "annotated_bytes": None,
        "global_prompt": prompt,
        "lock_background": True,
        "center": center_default,
        "regions": [],
        "action_count": 0,
        "error": None,
    }

    config_payload = json.dumps(
        {
            "mode": mode,
            "width": base_img.width,
            "height": base_img.height,
            "filename": image_path.name,
            "prompt": prompt,
            "center": center_default,
        }
    ).encode("utf-8")

    class SelectorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, data: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                self._send_bytes(selector_html_bytes, "text/html; charset=utf-8")
            elif self.path == "/config":
                self._send_bytes(config_payload, "application/json; charset=utf-8")
            elif self.path == "/image":
                self._send_bytes(base_png_bytes, "image/png")
            else:
                self._send_bytes(b"Not Found", "text/plain; charset=utf-8", HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if self.path == "/cancel":
                result_box["status"] = "cancelled"
                self._send_bytes(b'{"ok":true}', "application/json; charset=utf-8")
                done_event.set()
                return

            if self.path == "/submit":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length)
                    payload = json.loads(raw.decode("utf-8"))
                    data_url: str = payload.get("image_base64", "")
                    if not data_url.startswith("data:image/png;base64,"):
                        raise ValueError("Expected data:image/png;base64,... payload")
                    b64_part = data_url.split(",", 1)[1]
                    png_bytes = base64.b64decode(b64_part)

                    with Image.open(io.BytesIO(png_bytes)) as received:
                        received_img = received.copy()
                    if received_img.size != base_img.size:
                        raise ValueError(
                            f"Submitted image size {received_img.size} != base image size {base_img.size}"
                        )

                    lock_bg = bool(payload.get("lock_background", True))
                    if mode == "mask":
                        final_img = binarize_mask_image(received_img)
                        if lock_bg:
                            ensure_mask_has_white_pixels(final_img)
                        final_bytes = image_to_png_bytes(final_img)
                    else:
                        final_bytes = png_bytes

                    # Optional 1:1 numbered annotation guide PNG (for Visual Prompting mode)
                    ann_url = payload.get("annotated_base64")
                    ann_bytes: bytes | None = None
                    if isinstance(ann_url, str) and ann_url.startswith("data:image/png;base64,"):
                        ann_raw = base64.b64decode(ann_url.split(",", 1)[1])
                        with Image.open(io.BytesIO(ann_raw)) as ann_img:
                            if ann_img.size != base_img.size:
                                raise ValueError(
                                    f"Annotated guide size {ann_img.size} != base image size {base_img.size}"
                                )
                        ann_bytes = ann_raw

                    result_box["status"] = "submitted"
                    result_box["image_bytes"] = final_bytes
                    result_box["annotated_bytes"] = ann_bytes
                    if isinstance(payload.get("global_prompt"), str):
                        result_box["global_prompt"] = payload["global_prompt"].strip()
                    result_box["lock_background"] = lock_bg
                    result_box["center"] = bool(payload.get("center", center_default))
                    regions = payload.get("regions")
                    if isinstance(regions, list):
                        result_box["regions"] = regions
                    result_box["action_count"] = int(payload.get("action_count", 0))
                    self._send_bytes(b'{"ok":true}', "application/json; charset=utf-8")
                    done_event.set()
                except Exception as exc:
                    result_box["status"] = "error"
                    result_box["error"] = str(exc)
                    err_body = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    self._send_bytes(err_body, "application/json; charset=utf-8", HTTPStatus.BAD_REQUEST)
                return

            self._send_bytes(b"Not Found", "text/plain; charset=utf-8", HTTPStatus.NOT_FOUND)

    server = ThreadingHTTPServer(("127.0.0.1", 0), SelectorHandler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print(f"[interactive] Selector running at: {url}", file=sys.stderr, flush=True)
    print(
        f"[interactive] Mode: {mode} | Base image (EXIF-corrected): {base_img.width}x{base_img.height}",
        file=sys.stderr,
        flush=True,
    )
    if open_browser:
        webbrowser.open(url)

    try:
        completed = done_event.wait(timeout=timeout)
    except KeyboardInterrupt:
        result_box["status"] = "cancelled"
        completed = True
    finally:
        server.shutdown()
        server.server_close()

    if not completed or result_box["status"] == "timeout":
        raise TimeoutError(f"Interactive selection timed out after {timeout}s.")
    if result_box["status"] == "cancelled":
        raise RuntimeError("Interactive selection was cancelled by the user.")
    if result_box["status"] != "submitted" or not result_box["image_bytes"]:
        raise RuntimeError(f"Interactive selection failed: {result_box.get('error')}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(result_box["image_bytes"])

    with Image.open(output_path) as saved:
        saved_size = saved.size
        saved_format = saved.format
        saved_mode = saved.mode

    if saved_size != base_img.size:
        raise ValueError(f"Saved selection size {saved_size} != base size {base_img.size}")

    annotated_file: str | None = None
    if result_box["annotated_bytes"]:
        ann_out = annotated_output_path or output_path.with_name("annotated.png")
        ann_out.parent.mkdir(parents=True, exist_ok=True)
        ann_out.write_bytes(result_box["annotated_bytes"])
        annotated_file = str(ann_out.resolve())

    return {
        "mode": mode,
        "base_image": str(image_path.resolve()),
        "base_size": [base_img.width, base_img.height],
        "selection_file": str(output_path.resolve()),
        "selection_size": [saved_size[0], saved_size[1]],
        "selection_format": saved_format,
        "selection_mode": saved_mode,
        "exact_1to1_match": saved_size == base_img.size,
        "annotated_file": annotated_file,
        "global_prompt": result_box["global_prompt"],
        "lock_background": result_box["lock_background"],
        "center": result_box["center"],
        "regions": result_box["regions"],
        "action_count": result_box["action_count"],
    }


def _describe_region_position(bbox: list[int], width: int, height: int) -> str:
    """Convert pixel bbox [x1, y1, x2, y2] to natural spatial zone + percentage range."""
    x1, y1, x2, y2 = bbox
    cx = ((x1 + x2) / 2.0) / max(1, width)
    cy = ((y1 + y2) / 2.0) / max(1, height)

    v_zone = "Top" if cy < 0.33 else ("Bottom" if cy > 0.67 else "Middle")
    h_zone = "left" if cx < 0.33 else ("right" if cx > 0.67 else "center")
    zone = "Center" if (v_zone == "Middle" and h_zone == "center") else f"{v_zone}-{h_zone}"

    px1, px2 = round(x1 * 100 / max(1, width)), round(x2 * 100 / max(1, width))
    py1, py2 = round(y1 * 100 / max(1, height)), round(y2 * 100 / max(1, height))
    return f"{zone} masked region (x: {px1}%-{px2}%, y: {py1}%-{py2}%)"


def build_multiregion_prompt(
    *,
    global_prompt: str,
    regions: list[dict[str, Any]],
    has_annotated_guide: bool,
    lock_background: bool,
    image_size: tuple[int, int],
) -> str:
    """Compose a clear prompt strictly matching official 2-image Hard Mask or 2-image Visual Prompting."""
    annotated_regions = [r for r in regions if (r.get("comment") or "").strip()]
    if not has_annotated_guide and not annotated_regions:
        if not global_prompt.strip():
            raise ValueError("Provide a global prompt or at least one region annotation.")
        return global_prompt.strip()

    width, height = image_size
    lines: list[str] = []

    if lock_background:
        # Strict 2-image Hard Mask: Image 1 (base_image) + Image 2 (binary mask)
        if annotated_regions:
            lines.append("Inside the masked regions, apply the following localized edits:")
            for r in annotated_regions:
                bbox = r.get("bbox")
                comment = (r.get("comment") or "").strip()
                if isinstance(bbox, list) and len(bbox) == 4:
                    loc = _describe_region_position(bbox, width, height)
                else:
                    loc = f"Masked region #{r.get('id')}"
                lines.append(f"- {loc}: {comment}")
    else:
        # Strict 2-image Visual Prompting: Image 1 (clean original) + Image 2 (annotated redbox guide)
        if has_annotated_guide:
            lines.append(
                "Image 1 is the clean original image. Image 2 shows numbered red boxes (#1, #2, ...) strictly "
                "as spatial guides to locate each edit below — DO NOT draw any red boxes, dashed lines, "
                "or region numbers in the final output."
            )
        if annotated_regions:
            lines.append("\nRegion-specific edits:")
            for r in annotated_regions:
                rid = r.get("id")
                comment = (r.get("comment") or "").strip()
                lines.append(f"- Region #{rid}: {comment}")

    if global_prompt.strip():
        if lines:
            lines.append(f"\nGlobal instruction: {global_prompt.strip()}")
        else:
            lines.append(global_prompt.strip())

    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_generate(args: argparse.Namespace) -> int:
    if args.transparent:
        warn_transparent_prompt(args.prompt)

    response_format = validate_response_format(
        size=args.size,
        mime_type=args.mime_type,
        transparent=args.transparent,
        aspect_ratio=args.aspect_ratio,
    )
    generation_config = {"thinking_level": args.thinking}
    input_payload = [{"type": "text", "text": args.prompt}]

    output_path = (
        Path(args.output)
        if args.output
        else default_dated_output_path(command="generate", mime_type=response_format["mime_type"])
    )

    if args.dry_run:
        cost = build_cost_summary(output_sizes=[args.size], prompt_chars=len(args.prompt), dry_run=True)
        emit_result(
            {
                "dry_run": True,
                "command": "generate",
                "model": MODEL_NAME,
                "planned_output": str(output_path.resolve()),
                "generation_config": generation_config,
                "response_format": response_format,
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    interaction = call_interaction_with_retry(
        client,
        input_payload=input_payload,
        generation_config=generation_config,
        response_format=response_format,
    )
    images = extract_images_from_interaction(interaction)
    saved = save_image_bytes(images[-1][0], output_path, open_viewer=args.open_output)
    cost = build_cost_summary(
        output_sizes=[args.size],
        prompt_chars=len(args.prompt),
        interactions=[interaction],
    )
    emit_result(
        {
            "command": "generate",
            "interaction_id": _get_field(interaction, "id"),
            "output": saved,
        },
        cost,
        debug=args.debug,
    )
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    if not args.image and not args.prev_id:
        raise ValueError("Provide at least one --image or --prev-id for 'edit'.")
    if args.transparent:
        warn_transparent_prompt(args.prompt)

    response_format = validate_response_format(
        size=args.size,
        mime_type=args.mime_type,
        transparent=args.transparent,
        aspect_ratio=args.aspect_ratio,
    )
    generation_config = {"thinking_level": args.thinking}

    input_parts: list[dict[str, Any]] = []
    for img_str in args.image:
        img = load_exif_corrected_image(Path(img_str))
        input_parts.append(make_image_part(img))
    input_parts.append({"type": "text", "text": args.prompt})

    first_input = Path(args.image[0]) if args.image else None
    output_path = (
        Path(args.output)
        if args.output
        else default_dated_output_path(command="edit", input_image=first_input, mime_type=response_format["mime_type"])
    )

    if args.dry_run:
        cost = build_cost_summary(
            output_sizes=[args.size],
            input_image_count=len(args.image),
            prompt_chars=len(args.prompt),
            dry_run=True,
        )
        emit_result(
            {
                "dry_run": True,
                "command": "edit",
                "model": MODEL_NAME,
                "planned_output": str(output_path.resolve()),
                "previous_interaction_id": args.prev_id,
                "image_count": len(args.image),
                "generation_config": generation_config,
                "response_format": response_format,
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    interaction = call_interaction_with_retry(
        client,
        input_payload=input_parts,
        generation_config=generation_config,
        response_format=response_format,
        previous_interaction_id=args.prev_id,
    )
    images = extract_images_from_interaction(interaction)
    saved = save_image_bytes(images[-1][0], output_path, open_viewer=args.open_output)
    cost = build_cost_summary(
        output_sizes=[args.size],
        input_image_count=len(args.image),
        prompt_chars=len(args.prompt),
        interactions=[interaction],
    )
    emit_result(
        {
            "command": "edit",
            "interaction_id": _get_field(interaction, "id"),
            "previous_interaction_id": args.prev_id,
            "output": saved,
        },
        cost,
        debug=args.debug,
    )
    return 0


def cmd_replace(args: argparse.Namespace) -> int:
    image_path = Path(args.image)
    raw_base_img = load_exif_corrected_image(image_path)
    base_img, budget_info = prepare_hard_mask_base_image(raw_base_img)

    annotated_img: Image.Image | None = None
    lock_background = True
    regions: list[dict[str, Any]] = []
    effective_global_prompt = (args.prompt or "").strip()

    output_path = (
        Path(args.output)
        if args.output
        else default_dated_output_path(command="replace", input_image=image_path, mime_type=args.mime_type)
    )

    if args.interactive:
        mask_out = Path(args.mask_output) if args.mask_output else output_path.with_name(f"{output_path.stem}_mask.png")
        ann_out = Path(args.annotated_output) if args.annotated_output else output_path.with_name(f"{output_path.stem}_annotated.png")
        sel_info = run_interactive_selector(
            image_path=image_path,
            mode="mask",
            output_path=mask_out,
            prompt=effective_global_prompt,
            open_browser=not args.no_browser,
            timeout=args.selector_timeout,
            annotated_output_path=ann_out,
            base_img_override=base_img,
        )
        mask_path = Path(sel_info["selection_file"])
        mask_img = binarize_mask_image(validate_mask_dimensions(base_img, mask_path))
        if sel_info.get("annotated_file"):
            annotated_img = validate_mask_dimensions(base_img, Path(sel_info["annotated_file"]))
        effective_global_prompt = sel_info.get("global_prompt", effective_global_prompt)
        lock_background = bool(sel_info.get("lock_background", True))
        regions = sel_info.get("regions") or []
    else:
        if not args.mask:
            raise ValueError("Provide either --interactive or --mask <path>.")
        if not effective_global_prompt:
            raise ValueError("--prompt is required when not using --interactive.")
        mask_path = Path(args.mask)
        mask_img = binarize_mask_image(validate_mask_dimensions(base_img, mask_path))
        sel_info = {
            "mode": "mask",
            "base_image": str(image_path.resolve()),
            "base_size": [base_img.width, base_img.height],
            "selection_file": str(mask_path.resolve()),
            "selection_size": [mask_img.width, mask_img.height],
            "exact_1to1_match": True,
            "annotated_file": None,
            "global_prompt": effective_global_prompt,
            "lock_background": True,
            "regions": [],
        }

    if lock_background:
        ensure_mask_has_white_pixels(mask_img)

    sel_info["budget_adjustment"] = budget_info

    final_prompt = build_multiregion_prompt(
        global_prompt=effective_global_prompt,
        regions=regions,
        has_annotated_guide=(not lock_background and annotated_img is not None),
        lock_background=lock_background,
        image_size=(base_img.width, base_img.height),
    )

    # Adaptive thinking_level: default 'medium' for simple single-region edits, 'high' for multi-region/complex edits
    annotated_count = sum(1 for r in regions if (r.get("comment") or "").strip())
    if args.thinking is not None:
        thinking_level = args.thinking
    else:
        is_complex = len(regions) > 1 or annotated_count > 1 or (not lock_background) or len(effective_global_prompt) >= 120
        thinking_level = "high" if is_complex else "medium"

    response_format = validate_response_format(size=args.size, mime_type=args.mime_type)
    generation_config = {"thinking_level": thinking_level}

    if lock_background:
        # Strict official 2-image Hard Mask spec: base_image + binary mask + text
        input_parts: list[dict[str, Any]] = [
            make_image_part(base_img, reference_type="base_image"),
            make_image_part(mask_img, reference_type="mask"),
            {"type": "text", "text": final_prompt},
        ]
        input_img_count = 2
        strategy = "hard_mask_2img"
    else:
        # Strict 2-image Visual Prompting (unmasked): clean original + annotated guide + text
        input_parts = [make_image_part(base_img)]
        if annotated_img is not None:
            input_parts.append(make_image_part(annotated_img))
        input_parts.append({"type": "text", "text": final_prompt})
        input_img_count = 2 if annotated_img is not None else 1
        strategy = "visual_prompting_2img"

    if args.dry_run:
        cost = build_cost_summary(
            output_sizes=[args.size],
            input_image_count=input_img_count,
            prompt_chars=len(final_prompt),
            dry_run=True,
        )
        emit_result(
            {
                "dry_run": True,
                "command": "replace",
                "model": MODEL_NAME,
                "planned_output": str(output_path.resolve()),
                "edit_strategy": strategy,
                "input_image_count": input_img_count,
                "effective_prompt": final_prompt,
                "selection": sel_info,
                "generation_config": generation_config,
                "response_format": response_format,
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    interaction = call_interaction_with_retry(
        client,
        input_payload=input_parts,
        generation_config=generation_config,
        response_format=response_format,
    )
    images = extract_images_from_interaction(interaction)
    saved = save_image_bytes(images[-1][0], output_path, open_viewer=args.open_output)
    cost = build_cost_summary(
        output_sizes=[args.size],
        input_image_count=input_img_count,
        prompt_chars=len(final_prompt),
        interactions=[interaction],
    )
    emit_result(
        {
            "command": "replace",
            "interaction_id": _get_field(interaction, "id"),
            "edit_strategy": strategy,
            "selection": sel_info,
            "output": saved,
        },
        cost,
        debug=args.debug,
    )
    return 0


def cmd_segment(args: argparse.Namespace) -> int:
    image_path = Path(args.image)
    base_img = load_exif_corrected_image(image_path)
    warn_transparent_prompt(args.prompt)

    sel_info: dict[str, Any] | None = None
    marked_img: Image.Image | None = None
    center_output = bool(args.center)

    output_path = (
        Path(args.output)
        if args.output
        else default_dated_output_path(command="segment", input_image=image_path, mime_type="image/png")
    )

    if args.interactive:
        marked_out = Path(args.marked_output) if args.marked_output else output_path.with_name(f"{output_path.stem}_marked.png")
        sel_info = run_interactive_selector(
            image_path=image_path,
            mode="redbox",
            output_path=marked_out,
            prompt=args.prompt,
            open_browser=not args.no_browser,
            timeout=args.selector_timeout,
            center_default=center_output,
        )
        marked_img = validate_mask_dimensions(base_img, Path(sel_info["selection_file"]))
        if sel_info.get("global_prompt"):
            args.prompt = sel_info["global_prompt"]
        center_output = bool(sel_info.get("center", center_output))
    elif args.marked:
        marked_path = Path(args.marked)
        marked_img = validate_mask_dimensions(base_img, marked_path)
        sel_info = {
            "mode": "redbox",
            "base_image": str(image_path.resolve()),
            "base_size": [base_img.width, base_img.height],
            "selection_file": str(marked_path.resolve()),
            "selection_size": [marked_img.width, marked_img.height],
            "exact_1to1_match": True,
            "center": center_output,
        }

    # Strictly transparent PNG for object segmentation
    response_format = validate_response_format(
        size=args.size,
        mime_type="image/png",
        transparent=True,
    )
    thinking_level = args.thinking if args.thinking is not None else ("high" if marked_img is not None else "medium")
    generation_config = {"thinking_level": thinking_level}

    composition_clause = (
        "Center the isolated object on the canvas with even transparent margins and preserve all fine details."
        if center_output
        else "Keep the object at its original canvas position, scale, lighting, and edge detail."
    )

    if marked_img is not None:
        effective_prompt = (
            "Use Image 2's red box solely as a visual pointer to locate the target object, "
            "and extract that exact object cleanly from Image 1 (the clean original image). "
            "Do NOT include any red box pixels, outlines, or annotations from Image 2. "
            f"{composition_clause} "
            f"Target object: {args.prompt}"
        )
        input_parts = [
            make_image_part(base_img),
            make_image_part(marked_img),
            {"type": "text", "text": effective_prompt},
        ]
    else:
        effective_prompt = f"Extract and isolate only the target object cleanly. {composition_clause} Target object: {args.prompt}"
        input_parts = [
            make_image_part(base_img),
            {"type": "text", "text": effective_prompt},
        ]

    if args.dry_run:
        cost = build_cost_summary(
            output_sizes=[args.size],
            input_image_count=2 if marked_img is not None else 1,
            prompt_chars=len(effective_prompt),
            dry_run=True,
        )
        emit_result(
            {
                "dry_run": True,
                "command": "segment",
                "model": MODEL_NAME,
                "planned_output": str(output_path.resolve()),
                "dual_image_redbox": marked_img is not None,
                "center_output": center_output,
                "effective_prompt": effective_prompt,
                "selection": sel_info,
                "generation_config": generation_config,
                "response_format": response_format,
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    interaction = call_interaction_with_retry(
        client,
        input_payload=input_parts,
        generation_config=generation_config,
        response_format=response_format,
    )
    images = extract_images_from_interaction(interaction)
    saved = save_image_bytes(images[-1][0], output_path, open_viewer=args.open_output)
    cost = build_cost_summary(
        output_sizes=[args.size],
        input_image_count=2 if marked_img is not None else 1,
        prompt_chars=len(effective_prompt),
        interactions=[interaction],
    )
    emit_result(
        {
            "command": "segment",
            "interaction_id": _get_field(interaction, "id"),
            "dual_image_redbox": marked_img is not None,
            "selection": sel_info,
            "output": saved,
        },
        cost,
        debug=args.debug,
    )
    return 0


def cmd_decompose(args: argparse.Namespace) -> int:
    image_path = Path(args.image)
    base_img = load_exif_corrected_image(image_path)

    # Hard rule: background MUST be "auto" (or omitted) — NEVER "transparent"
    response_format = validate_response_format(
        size=args.size,
        mime_type="image/png",
        background="auto",
    )
    generation_config = {"thinking_level": "high"}
    input_parts = [
        make_image_part(base_img),
        {"type": "text", "text": args.prompt},
    ]

    out_dir = (
        Path(args.output_dir)
        if args.output_dir
        else default_dated_output_path(command="decompose", input_image=image_path, is_dir=True)
    )

    if args.dry_run:
        cost = build_cost_summary(
            output_sizes=[args.size],
            input_image_count=1,
            prompt_chars=len(args.prompt),
            dry_run=True,
        )
        emit_result(
            {
                "dry_run": True,
                "command": "decompose",
                "model": MODEL_NAME,
                "output_dir": str(out_dir.resolve()),
                "generation_config": generation_config,
                "response_format": response_format,
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    interaction = call_interaction_with_retry(
        client,
        input_payload=input_parts,
        generation_config=generation_config,
        response_format=response_format,
    )
    images = extract_images_from_interaction(interaction, multi_step=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    layers: list[dict[str, Any]] = []
    for idx, (raw_bytes, _mime) in enumerate(images):
        layer_path = out_dir / f"layer_{idx}.png"
        info = save_image_bytes(raw_bytes, layer_path, open_viewer=False)
        info["layer_index"] = idx
        layers.append(info)
    if args.open_output:
        open_in_default_viewer(out_dir)

    cost = build_cost_summary(
        output_sizes=[args.size] * len(layers),
        input_image_count=1,
        prompt_chars=len(args.prompt),
        interactions=[interaction],
    )
    emit_result(
        {
            "command": "decompose",
            "interaction_id": _get_field(interaction, "id"),
            "layer_count": len(layers),
            "layers": layers,
        },
        cost,
        debug=args.debug,
    )
    return 0


def cmd_upscale(args: argparse.Namespace) -> int:
    image_path = Path(args.image)
    base_img = load_exif_corrected_image(image_path)
    max_dim = max(base_img.width, base_img.height)

    # Hard rule: 1K -> 8K must be split into 2 steps (1K -> 2K -> 8K)
    # Hard rule: NEVER pass text prompt, NEVER pass aspect_ratio
    needs_two_step = args.size == "8K" and max_dim <= 1536
    plan = ["2K", "8K"] if needs_two_step else [args.size]
    generation_config = {"image_config": {"task": "upscale"}}

    output_path = (
        Path(args.output)
        if args.output
        else default_dated_output_path(
            command="upscale",
            input_image=image_path,
            suffix_tag=args.size.lower(),
            mime_type=args.mime_type,
        )
    )

    if args.dry_run:
        cost = build_cost_summary(
            output_sizes=plan,
            input_image_count=len(plan),
            prompt_chars=0,
            dry_run=True,
        )
        emit_result(
            {
                "dry_run": True,
                "command": "upscale",
                "model": MODEL_NAME,
                "planned_output": str(output_path.resolve()),
                "input_size": [base_img.width, base_img.height],
                "two_step_1k_to_8k": needs_two_step,
                "steps": [
                    {
                        "target_size": target,
                        "generation_config": generation_config,
                        "response_format": validate_response_format(size=target, mime_type=args.mime_type),
                    }
                    for target in plan
                ],
            },
            cost,
            debug=args.debug,
        )
        return 0

    client = create_client()
    current_img = base_img
    step_records: list[dict[str, Any]] = []
    interactions_list: list[Any] = []
    last_bytes: bytes | None = None

    for idx, target in enumerate(plan, start=1):
        print(
            f"[upscale] Step {idx}/{len(plan)}: {current_img.width}x{current_img.height} -> {target}",
            file=sys.stderr,
            flush=True,
        )
        response_format = validate_response_format(size=target, mime_type=args.mime_type)
        # Strictly image-only input (no text prompt) and no aspect_ratio
        interaction = call_interaction_with_retry(
            client,
            input_payload=[make_image_part(current_img)],
            generation_config=generation_config,
            response_format=response_format,
        )
        interactions_list.append(interaction)
        images = extract_images_from_interaction(interaction)
        last_bytes = images[-1][0]
        with Image.open(io.BytesIO(last_bytes)) as next_img:
            current_img = next_img.copy()
        step_records.append(
            {
                "step": idx,
                "target_size": target,
                "interaction_id": _get_field(interaction, "id"),
                "result_size": [current_img.width, current_img.height],
            }
        )

    assert last_bytes is not None
    saved = save_image_bytes(last_bytes, output_path, open_viewer=args.open_output)
    cost = build_cost_summary(
        output_sizes=plan,
        input_image_count=len(plan),
        prompt_chars=0,
        interactions=interactions_list,
    )
    emit_result(
        {
            "command": "upscale",
            "two_step_1k_to_8k": needs_two_step,
            "steps": step_records,
            "output": saved,
        },
        cost,
        debug=args.debug,
    )
    return 0


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nb_cli.py",
        description="Nano Banana Studio CLI — Gemini Nano Banana 3 (Interactions API v1beta)",
    )
    # Global flags (debug cost + auto-open output in default viewer enabled by default)
    parser.add_argument(
        "--no-debug",
        dest="debug",
        action="store_false",
        default=True,
        help="Disable debug cost summary output",
    )
    parser.add_argument(
        "--no-open",
        dest="open_output",
        action="store_false",
        default=True,
        help="Do not auto-open generated image in OS default viewer",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. generate
    p_gen = sub.add_parser("generate", help="Text-to-image generation")
    p_gen.add_argument("--prompt", "-p", required=True, help="Generation prompt")
    p_gen.add_argument("--output", "-o", default=None, help="Output path (default: ./out/YYYY-MM-DD/gen_*.png)")
    p_gen.add_argument("--aspect-ratio", default=None, help="Aspect ratio, e.g. 1:1, 16:9, 9:16")
    p_gen.add_argument("--size", default="2K", choices=VALID_SIZES, help="Output size (uppercase K)")
    p_gen.add_argument("--thinking", default="medium", choices=["minimal", "medium", "high"], help="Thinking level")
    p_gen.add_argument("--transparent", action="store_true", help="Request transparent PNG background")
    p_gen.add_argument("--mime-type", default="image/png", choices=["image/png", "image/jpeg", "image/webp"])
    p_gen.add_argument("--dry-run", action="store_true")
    p_gen.set_defaults(func=cmd_generate)

    # 2. edit
    p_edit = sub.add_parser("edit", help="Image editing & multi-turn chained iteration")
    p_edit.add_argument("--prompt", "-p", required=True, help="Edit instruction")
    p_edit.add_argument("--output", "-o", default=None, help="Output path (default: <img_dir>/out/YYYY-MM-DD/)")
    p_edit.add_argument("--image", "-i", action="append", default=[], help="Input image path (repeatable)")
    p_edit.add_argument("--prev-id", default=None, help="previous_interaction_id for multi-turn editing")
    p_edit.add_argument("--aspect-ratio", default=None)
    p_edit.add_argument("--size", default="2K", choices=VALID_SIZES)
    p_edit.add_argument("--thinking", default="medium", choices=["minimal", "medium", "high"])
    p_edit.add_argument("--transparent", action="store_true")
    p_edit.add_argument("--mime-type", default="image/png", choices=["image/png", "image/jpeg", "image/webp"])
    p_edit.add_argument("--dry-run", action="store_true")
    p_edit.set_defaults(func=cmd_edit)

    # 3. replace (Hard Mask & Multi-Region Annotation)
    p_rep = sub.add_parser("replace", help="Hard Mask / multi-region annotated local element replacement")
    p_rep.add_argument("--image", "-i", required=True, help="Base image path")
    p_rep.add_argument("--prompt", "-p", default="", help="Replacement / global instruction (pre-filled into interactive UI)")
    p_rep.add_argument("--output", "-o", default=None, help="Output path (default: <img_dir>/out/YYYY-MM-DD/)")
    p_rep.add_argument("--mask", default=None, help="Existing lossless binary mask PNG path")
    p_rep.add_argument("--interactive", action="store_true", help="Open local HTML5 Canvas multi-region annotation UI")
    p_rep.add_argument("--mask-output", default=None, help="Where to save interactive mask.png")
    p_rep.add_argument("--annotated-output", default=None, help="Where to save numbered guide annotated.png")
    p_rep.add_argument("--no-browser", action="store_true", help="Do not auto-open browser (print URL only)")
    p_rep.add_argument("--selector-timeout", type=int, default=600, help="Interactive selector timeout in seconds")
    p_rep.add_argument("--size", default="2K", choices=VALID_SIZES)
    p_rep.add_argument("--thinking", default=None, choices=["minimal", "medium", "high"], help="Auto: medium (simple) / high (multi-region)")
    p_rep.add_argument("--mime-type", default="image/png", choices=["image/png", "image/jpeg", "image/webp"])
    p_rep.add_argument("--dry-run", action="store_true", help="Run selection/validation only without calling API")
    p_rep.set_defaults(func=cmd_replace)

    # 4. segment (Object Segmentation)
    p_seg = sub.add_parser("segment", help="Object cutout with transparent PNG (supports dual-image redbox)")
    p_seg.add_argument("--image", "-i", required=True, help="Clean base image path")
    p_seg.add_argument("--prompt", "-p", required=True, help="Target object description")
    p_seg.add_argument("--output", "-o", default=None, help="Output path (default: <img_dir>/out/YYYY-MM-DD/)")
    p_seg.add_argument("--marked", default=None, help="Existing red-box annotated image path")
    p_seg.add_argument("--interactive", action="store_true", help="Open local HTML5 Canvas selector to draw red box")
    p_seg.add_argument("--marked-output", default=None, help="Where to save interactive marked.png")
    p_seg.add_argument("--center", action="store_true", help="Center isolated object on canvas (default: keep original position)")
    p_seg.add_argument("--no-browser", action="store_true", help="Do not auto-open browser (print URL only)")
    p_seg.add_argument("--selector-timeout", type=int, default=600, help="Interactive selector timeout in seconds")
    p_seg.add_argument("--size", default="2K", choices=VALID_SIZES)
    p_seg.add_argument("--thinking", default=None, choices=["minimal", "medium", "high"], help="Auto: high (dual redbox) / medium (single)")
    p_seg.add_argument("--dry-run", action="store_true", help="Run selection/validation only without calling API")
    p_seg.set_defaults(func=cmd_segment)

    # 5. decompose (Layer Decomposition)
    p_dec = sub.add_parser("decompose", help="Decompose image into multiple PNG layers")
    p_dec.add_argument("--image", "-i", required=True, help="Input image path")
    p_dec.add_argument("--output-dir", "-o", default=None, help="Output dir (default: <img_dir>/out/YYYY-MM-DD/<stem>_decompose_*)")
    p_dec.add_argument(
        "--prompt",
        "-p",
        default="Decompose this image into separate clean visual layers (background, mid-ground, foreground objects, and text if any).",
        help="Layer decomposition instruction",
    )
    p_dec.add_argument("--size", default="2K", choices=VALID_SIZES)
    p_dec.add_argument("--dry-run", action="store_true")
    p_dec.set_defaults(func=cmd_decompose)

    # 6. upscale (Direct Upscale)
    p_up = sub.add_parser("upscale", help="Direct image upscaling (2K / 4K / 8K, auto 2-step for 1K->8K)")
    p_up.add_argument("--image", "-i", required=True, help="Input image path")
    p_up.add_argument("--output", "-o", default=None, help="Output path (default: <img_dir>/out/YYYY-MM-DD/)")
    p_up.add_argument("--size", required=True, choices=["2K", "4K", "8K"], help="Target resolution")
    p_up.add_argument("--mime-type", default="image/png", choices=["image/png", "image/jpeg", "image/webp"])
    p_up.add_argument("--dry-run", action="store_true")
    p_up.set_defaults(func=cmd_upscale)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
