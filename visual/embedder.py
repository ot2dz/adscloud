# -*- coding: utf-8 -*-
"""Image embedding backends (Task 4).

Supports:
- FakeEmbedder (VISUAL_EMBEDDER=fake) for fast deterministic tests.
- Real open-source local CPU models (DINOv2, SigLIP, OpenCLIP, ONNX) selected via VISUAL_MODEL.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import Sequence

import numpy as np
from PIL import Image

DEFAULT_MODEL = "google/siglip-base-patch16-224"


def _l2_normalize(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[None, :]
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return (arr / norms).astype(np.float32, copy=False)


class Embedder(ABC):
    """Interface for image embedding models."""

    model_version: str
    dim: int

    @abstractmethod
    def embed(self, images: Sequence[Image.Image]) -> np.ndarray:
        """Return float32 L2-normalized embeddings of shape (len(images), dim)."""


class FakeEmbedder(Embedder):
    """Deterministic downscaled-pixel embedder for unit/integration tests."""

    def __init__(self, dim: int = 384, model_version: str = "fake@v1:rgb16x8") -> None:
        self.dim = int(dim)
        self.model_version = model_version

    def embed(self, images: Sequence[Image.Image]) -> np.ndarray:
        if not images:
            return np.zeros((0, self.dim), dtype=np.float32)
        rows = []
        for im in images:
            converted = im.convert("RGB")
            resized = converted.resize((16, 8), Image.Resampling.BILINEAR)
            try:
                vec = np.asarray(resized, dtype=np.float32).reshape(-1) / 255.0  # 384 floats
            finally:
                resized.close()
                converted.close()
            if vec.size < self.dim:
                vec = np.pad(vec, (0, self.dim - vec.size))
            elif vec.size > self.dim:
                vec = vec[: self.dim]
            # Center slightly so solid images remain distinct rather than all-positive
            vec = vec - 0.5
            if float(np.linalg.norm(vec)) < 1e-6:
                vec = vec + 1e-3
            rows.append(vec)
        return _l2_normalize(np.stack(rows, axis=0))


class TransformersVisionEmbedder(Embedder):
    """Local CPU embedder for HuggingFace vision models (DINOv2, SigLIP)."""

    def __init__(
        self,
        model_id: str,
        model_version: str | None = None,
        *,
        local_files_only: bool = False,
    ) -> None:
        import torch
        from transformers import AutoImageProcessor, AutoModel, SiglipVisionModel

        self._torch = torch
        self.model_id = model_id
        self._is_siglip = "siglip" in model_id.lower()
        self.processor = AutoImageProcessor.from_pretrained(
            model_id, local_files_only=local_files_only
        )
        if self._is_siglip:
            # Vision tower ONLY (~86M params): drops unused text encoder to save ~435 MB RAM
            self.model = SiglipVisionModel.from_pretrained(
                model_id, local_files_only=local_files_only
            )
            self.dim = int(getattr(self.model.config, "hidden_size", 768))
        else:
            self.model = AutoModel.from_pretrained(
                model_id, local_files_only=local_files_only
            )
            self.dim = int(getattr(self.model.config, "hidden_size", 384))
        self.model.eval()
        cfg = self.model.config
        rev = getattr(cfg, "_commit_hash", None) or "main"
        short_rev = str(rev)[:8]
        self.model_version = model_version or f"{model_id}@{short_rev}:rgb224"

    def embed(self, images: Sequence[Image.Image]) -> np.ndarray:
        if not images:
            return np.zeros((0, self.dim), dtype=np.float32)
        rgb_images: list[Image.Image] = []
        created: list[Image.Image] = []
        for im in images:
            if im.mode == "RGB":
                rgb_images.append(im)
            else:
                conv = im.convert("RGB")
                rgb_images.append(conv)
                created.append(conv)
        inputs = out = feats = None
        try:
            inputs = self.processor(images=rgb_images, return_tensors="pt")
            with self._torch.inference_mode():
                out = self.model(**inputs)
                if self._is_siglip:
                    feats = out.pooler_output
                else:
                    # DINOv2 CLS token
                    feats = out.last_hidden_state[:, 0, :]
                arr = feats.detach().cpu().numpy().copy()
            return _l2_normalize(arr)
        finally:
            del out, feats, inputs, rgb_images
            for conv in created:
                try:
                    conv.close()
                except Exception:
                    pass


class OpenClipEmbedder(Embedder):
    """Local CPU embedder using open_clip (e.g., ViT-B-32 / laion2b_s34b_b79k)."""

    def __init__(
        self,
        arch: str = "ViT-B-32",
        pretrained: str = "laion2b_s34b_b79k",
        model_version: str | None = None,
    ) -> None:
        import open_clip
        import torch

        self._torch = torch
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            arch, pretrained=pretrained
        )
        self.model.eval()
        self.dim = int(getattr(self.model.visual, "output_dim", 512))
        self.model_version = model_version or f"open_clip/{arch}@{pretrained}:rgb"

    def embed(self, images: Sequence[Image.Image]) -> np.ndarray:
        if not images:
            return np.zeros((0, self.dim), dtype=np.float32)
        tensors = []
        batch = feats = None
        try:
            for im in images:
                conv = im.convert("RGB") if im.mode != "RGB" else None
                try:
                    tensors.append(self.preprocess(conv or im))
                finally:
                    if conv is not None:
                        conv.close()
            batch = self._torch.stack(tensors)
            with self._torch.inference_mode():
                feats = self.model.encode_image(batch)
                arr = feats.detach().cpu().numpy().copy()
            return _l2_normalize(arr)
        finally:
            del batch, feats, tensors


def get_embedder(model_spec: str | None = None) -> Embedder:
    """Create an Embedder according to VISUAL_EMBEDDER and VISUAL_MODEL env vars."""
    mode = (os.environ.get("VISUAL_EMBEDDER") or "model").strip().lower()
    if mode == "fake":
        return FakeEmbedder()

    spec = (model_spec or os.environ.get("VISUAL_MODEL") or DEFAULT_MODEL).strip()
    mv_override = (os.environ.get("VISUAL_MODEL_VERSION") or "").strip() or None
    local_only = (os.environ.get("VISUAL_LOCAL_FILES_ONLY") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    if spec.startswith("open_clip:"):
        rest = spec.split(":", 1)[1]
        arch, _, pretrained = rest.partition("@")
        return OpenClipEmbedder(
            arch=arch or "ViT-B-32",
            pretrained=pretrained or "laion2b_s34b_b79k",
            model_version=mv_override,
        )

    return TransformersVisionEmbedder(
        model_id=spec,
        model_version=mv_override,
        local_files_only=local_only,
    )
