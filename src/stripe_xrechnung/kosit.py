"""Runs the official KoSIT validator (Java) on XRechnung files.

The validator is not bundled. ``scripts/fetch_validator.sh`` downloads it into ``.validator/``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from lxml import etree

_REPORT_NS = {"rep": "http://www.xoev.de/de/validator/varl/1", "svrl": "http://purl.oclc.org/dsdl/svrl"}


@dataclass(frozen=True)
class ValidationResult:
    name: str
    acceptable: bool
    errors: list[str]
    warnings: list[str]


def find_java() -> str:
    candidates = [os.environ.get("KOSIT_JAVA"), shutil.which("java")]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise FileNotFoundError("java not found; set KOSIT_JAVA")


def validate(documents: dict[str, bytes], validator_dir: str | Path, *, java: str | None = None
             ) -> dict[str, ValidationResult]:
    """Validates several documents in one Java run. ``documents`` maps a file name (``*.xml``) to its content."""
    validator_dir = Path(validator_dir)
    jar = validator_dir / "validator.jar"
    config = validator_dir / "config"
    if not jar.exists() or not (config / "scenarios.xml").exists():
        raise FileNotFoundError(f"KoSIT validator not found in {validator_dir}; run scripts/fetch_validator.sh")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        in_dir = tmp_path / "in"
        out_dir = tmp_path / "out"
        in_dir.mkdir()
        out_dir.mkdir()
        files = []
        for name, content in documents.items():
            path = in_dir / name
            path.write_bytes(content)
            files.append(str(path))
        command = [java or find_java(), "-jar", str(jar), "-s", str(config / "scenarios.xml"), "-r", str(config),
                   "-o", str(out_dir), *files]
        run = subprocess.run(command, capture_output=True, text=True)
        results = {}
        for name in documents:
            report = out_dir / (Path(name).stem + "-report.xml")
            if not report.exists():
                raise RuntimeError(f"KoSIT wrote no report for {name}:\n{run.stdout}\n{run.stderr}")
            results[name] = _parse_report(name, report.read_bytes())
        return results


def _parse_report(name: str, report: bytes) -> ValidationResult:
    root = etree.fromstring(report)
    acceptable = bool(root.xpath("//rep:assessment/rep:accept", namespaces=_REPORT_NS))
    errors: list[str] = []
    warnings: list[str] = []
    for message in root.xpath("//rep:message", namespaces=_REPORT_NS):
        text = f"[{message.get('code')}] {(message.text or '').strip()}"
        (errors if message.get("level") == "error" else warnings).append(text)
    for failed in root.xpath("//svrl:failed-assert", namespaces=_REPORT_NS):
        flag = failed.get("flag") or "error"
        text = f"[{failed.get('id')}] {''.join(failed.xpath('svrl:text//text()', namespaces=_REPORT_NS)).strip()}"
        if text not in errors and text not in warnings:
            (errors if flag in ("fatal", "error") else warnings).append(text)
    return ValidationResult(name=name, acceptable=acceptable, errors=errors, warnings=warnings)
