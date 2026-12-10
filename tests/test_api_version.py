# tests/test_api_version.py
import re
from pathlib import Path
from megent.control.client_api import API_VERSION

def test_api_version_matches_swift_client():
    swift = (Path(__file__).resolve().parents[1] / "client/Sources/MEgentCore/APIVersion.swift").read_text()
    assert int(re.search(r"clientAPIVersion\s*=\s*(\d+)", swift).group(1)) == API_VERSION
