"""Credentials for the local Whisper listener only, including delivery reports."""

from pathlib import Path
import re
import urllib.request
from urllib.parse import urlsplit


KEY_PATH = Path.home() / ".config/transcription-server/whisper.key"
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_whisper(request: urllib.request.Request, *, timeout: int):
    url = urlsplit(request.full_url)
    if url.scheme != "http" or url.netloc not in {
        "127.0.0.1:5001", "[::1]:5001", "localhost:5001",
    }:
        # Custom servers must never receive the desktop credential.
        return urllib.request.urlopen(request, timeout=timeout)
    token = KEY_PATH.read_bytes().removesuffix(b"\n")
    if not re.fullmatch(rb"[0-9a-f]{64}", token):
        raise ValueError("Invalid local Whisper key")
    request.add_unredirected_header("Authorization", "Bearer " + token.decode("ascii"))
    return _direct.open(request, timeout=timeout)
