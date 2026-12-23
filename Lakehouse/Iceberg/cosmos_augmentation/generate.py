"""
Cosmos API client and variation generator.

Supports two backends:
  - NIM: Self-hosted container at a configurable endpoint (POST /v1/infer).
  - API Catalog: NVIDIA build.nvidia.com hosted API with nvapi- key auth.

Both backends use the same /v1/infer request format and return base64 MP4.
No special SDK required — just HTTP + base64.
"""

import base64
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import BASE_DRIVING_PROMPT, VARIATION_PROMPTS, CosmosConfig
from .extract import ClipRecord


class CosmosResponseError(RuntimeError):
    """The backend answered, but not with a video."""


@dataclass
class GeneratedVideo:
    """Result of a single Cosmos generation call."""

    clip_id: str
    variation: str
    prompt: str
    model: str
    seed: Optional[int]
    video_bytes: bytes
    generation_time_s: float
    source_split: str = ""
    source_table: str = ""           # where the source clip was selected from (lineage)


class CosmosClient:
    """Unified client for Cosmos NIM and API Catalog backends."""

    def __init__(self, config: CosmosConfig):
        self.config = config
        self.session = self._build_session(config.max_retries)

    @staticmethod
    def _build_session(max_retries: int, backoff_factor: float = 2) -> requests.Session:
        session = requests.Session()
        retries = Retry(
            total=max_retries,
            # A request is sent again only if it cannot have started a generation: the
            # connection was never made, or the server answered 503 and turned it away.
            # After a timeout or a broken connection (read, other), and after a 502 or 504
            # from a gateway that had passed the request on, the generation may still be
            # running, and a second one costs as much.
            read=0,
            other=0,
            backoff_factor=backoff_factor,
            status_forcelist=[503],
            # urllib3 retries a status only for idempotent methods unless told otherwise,
            # and every inference call is a POST: without this, max_retries did nothing.
            allowed_methods=frozenset({"GET", "POST"}),
        )
        adapter = HTTPAdapter(max_retries=retries)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _headers(self) -> dict:
        """Build request headers based on backend."""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.backend == "api-catalog" and self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def health_check(self) -> bool:
        """Return True if the backend is reachable.

        For NIM, calls GET /v1/health/ready.
        For API Catalog, does a lightweight OPTIONS/GET probe.
        """
        if self.config.backend == "api-catalog":
            # API Catalog has no health endpoint; verify the key is set
            if not self.config.api_key:
                print("  [WARN] COSMOS_API_KEY not set — cannot use api-catalog backend")
                return False
            return True
        try:
            resp = self.session.get(self.config.health_url, timeout=10)
            return resp.status_code == 200
        except requests.RequestException as exc:
            # nobody there, no answer in time, or still 503 after the repeats: not ready
            print(f"  [WARN] health check failed: {exc}")
            return False

    # ── generation endpoints ─────────────────────────────────────────────

    def _infer(self, payload: dict) -> bytes:
        """POST to the infer URL and return decoded MP4 bytes."""
        resp = self.session.post(
            self.config.infer_url,
            json=payload,
            headers=self._headers(),
            timeout=self.config.timeout_seconds,
        )
        resp.raise_for_status()
        try:
            video = base64.b64decode(resp.json()["b64_video"])
        except (KeyError, TypeError, ValueError) as exc:
            # a 200 without a video in it (an error object, a queue receipt, HTML ...)
            raise CosmosResponseError(
                f"no video in the response ({type(exc).__name__}: {exc}); "
                f"it starts: {resp.text[:200]!r}") from exc
        if not video:
            raise CosmosResponseError("the response holds an empty video")
        return video

    def transfer(
        self,
        input_video_b64: str,
        prompt: str,
        controls: Optional[Dict] = None,
        seed: Optional[int] = None,
    ) -> bytes:
        """Video-to-video transfer with optional control signals."""
        payload: dict = {
            "prompt": prompt,
            "video": input_video_b64,
            "resolution": self.config.resolution,
            "guidance_scale": self.config.guidance_scale,
        }
        if seed is not None:
            payload["seed"] = seed
        if controls:
            payload.update(controls)
        return self._infer(payload)

    def text2world(self, prompt: str, seed: Optional[int] = None) -> bytes:
        """Generate a video from a text prompt only."""
        payload: dict = {
            "prompt": prompt,
            "guidance_scale": self.config.guidance_scale,
        }
        if seed is not None:
            payload["seed"] = seed
        return self._infer(payload)

    def video2world(
        self,
        input_video_b64: str,
        prompt: str,
        seed: Optional[int] = None,
    ) -> bytes:
        """Predict future frames from an input video + prompt."""
        payload: dict = {
            "prompt": prompt,
            "video": input_video_b64,
            "guidance_scale": self.config.guidance_scale,
        }
        if seed is not None:
            payload["seed"] = seed
        return self._infer(payload)


def needs_input_video(model: str) -> bool:
    """True for the transfer and video2world models, which change or continue a given video.
    COSMOS_MODEL accepts their full catalog names too, hence the search inside the name."""
    return "transfer" in model or "video2world" in model


def generate_variations(
    client: CosmosClient,
    clip: ClipRecord,
    input_video_b64: Optional[str],
    variations: List[str],
    seed: Optional[int] = None,
) -> List[GeneratedVideo]:
    """Generate visual variations for a single clip.

    For each variation name (e.g. "foggy"), looks up the prompt template
    in VARIATION_PROMPTS, calls the appropriate Cosmos model, and returns
    a list of GeneratedVideo results. A variation whose request fails, or whose
    response holds no video, is reported and left out; the others still run.

    Raises ValueError if the model works on an input video and none is given.
    """
    results: List[GeneratedVideo] = []
    model_name = client.config.model
    if needs_input_video(model_name) and not input_video_b64:
        # A request with the prompt alone returns some video, which would then be stored as
        # this model's version of the clip although it never saw the clip.
        raise ValueError(
            f"model '{model_name}' works on an input video, and none was given for clip "
            f"{clip.clip_id}. Use 'text2world' to generate from the prompt alone.")

    for variation in variations:
        suffix = VARIATION_PROMPTS.get(variation, variation)
        prompt = f"{BASE_DRIVING_PROMPT}, {suffix}"

        print(f"    Generating '{variation}' for clip {clip.clip_id[:12]}... ", end="", flush=True)
        t0 = time.perf_counter()

        try:
            if "transfer" in model_name:
                video_bytes = client.transfer(input_video_b64, prompt, seed=seed)
            elif "video2world" in model_name:
                video_bytes = client.video2world(input_video_b64, prompt, seed=seed)
            else:
                video_bytes = client.text2world(prompt, seed=seed)
        except (requests.RequestException, CosmosResponseError) as exc:
            elapsed = time.perf_counter() - t0
            print(f"FAILED ({elapsed:.1f}s) — {exc}")
            continue

        elapsed = time.perf_counter() - t0
        print(f"OK ({elapsed:.1f}s, {len(video_bytes) / 1024 / 1024:.1f} MB)")

        results.append(
            GeneratedVideo(
                clip_id=clip.clip_id,
                variation=variation,
                prompt=prompt,
                model=model_name,
                seed=seed,
                video_bytes=video_bytes,
                generation_time_s=elapsed,
                source_split=clip.split,
                source_table=clip.source_table,
            )
        )

    return results
