"""Transport compression for text responses via Flask-Compress."""
from __future__ import annotations

from flask import Flask
from flask_compress import Compress


def register_compression(app: Flask) -> None:
    """Enable negotiated gzip/brotli/zstd for compressible response bodies."""
    Compress(app)