"""Pure-text orchestrated test discovery for Playwright, Appium, and Katalon Studio."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set, Tuple

from baton_orch.core.schemas import AdapterManifest, SupportedFramework

SKIP_DIRS: Set[str] = {
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".features-gen",
    "dist",
    "build",
    "reports",
    "playwright-report",
    "test-results",
    "allure-results",
    "Libs",
    "bin",
}

DEFAULT_SCAN_DIRS: Dict[SupportedFramework, List[str]] = {
    "playwright": ["features", "flows", "tests", "e2e", "specs"],
    "appium": ["features", "flows", "tests", "specs"],
    "katalon": ["Test Suites", "Test Cases"],
    "custom": [],
}

_TAG_RE = re.compile(r"@orch-[A-Za-z0-9_:-]+")
_GREP_RE = re.compile(r"@orch-[A-Za-z0-9_-]+")
_SCENARIO_RE = re.compile(r"^(Skenario|Skenario konsep|Scenario|Scenario Outline)\s*:", re.IGNORECASE)
_FEATURE_RE = re.compile(r"^(Fitur|Feature)\s*:", re.IGNORECASE)
_SPEC_RE = re.compile(r"\.(spec|test)\.(ts|js|mjs|mts)$")
_APPIUM_SPEC_RE = re.compile(r"\.(spec|test)\.(ts|js)$")


@dataclass
class DiscoveredTestCase:
    adapter: str
    framework: SupportedFramework
    kind: Literal["tag", "suite"]
    ref: str
    file_path: str
    title: Optional[str] = None
    produces: List[str] = field(default_factory=list)
    consumes: List[str] = field(default_factory=list)


@dataclass
class StepTargetRef:
    kind: Literal["tag", "suite"]
    ref: str


def discover_adapter_test_cases(adapter: AdapterManifest) -> List[DiscoveredTestCase]:
    framework: SupportedFramework = adapter.framework or "custom"
    custom_dirs = adapter.discovery.scan_dirs if adapter.discovery else None
    if framework == "custom" and not custom_dirs:
        return []

    scan_dirs = custom_dirs or DEFAULT_SCAN_DIRS[framework]
    results: List[DiscoveredTestCase] = []
    cwd_path = Path(adapter.cwd).resolve()

    for rel_dir in scan_dirs:
        abs_dir = (cwd_path / rel_dir).resolve()
        if not abs_dir.exists():
            continue
        for file_path in _walk_files(abs_dir):
            name = file_path.name
            if framework == "playwright":
                if name.endswith(".feature"):
                    results.extend(_scan_feature_file(adapter.name, framework, file_path))
                elif _SPEC_RE.search(name):
                    results.extend(_scan_generic_tagged_file(adapter.name, framework, file_path))
            elif framework == "appium":
                if name.endswith(".feature"):
                    results.extend(_scan_feature_file(adapter.name, framework, file_path))
                elif (name.startswith("test_") and name.endswith(".py")) or _APPIUM_SPEC_RE.search(name):
                    results.extend(_scan_generic_tagged_file(adapter.name, framework, file_path))
            elif framework == "katalon":
                if name.endswith(".ts") and f"{os.sep}Test Suites{os.sep}" in str(file_path):
                    suite_item = _scan_katalon_suite_file(adapter.name, cwd_path, file_path)
                    if suite_item is not None:
                        results.append(suite_item)
                elif name.endswith(".groovy") or name.endswith(".tc"):
                    results.extend(_scan_generic_tagged_file(adapter.name, framework, file_path))
            else:
                results.extend(_scan_generic_tagged_file(adapter.name, framework, file_path))

    return _deduplicate(results)


def extract_step_target_ref(
    framework: SupportedFramework,
    args: List[str],
    *,
    target_tag: Optional[str] = None,
    target_suite: Optional[str] = None,
) -> Optional[StepTargetRef]:
    if target_tag:
        return StepTargetRef(kind="tag", ref=target_tag)
    if target_suite:
        return StepTargetRef(kind="suite", ref=_normalize_suite_ref(target_suite))

    for i, arg in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else None
        if arg == "--grep" and nxt:
            m = _GREP_RE.search(nxt)
            if m:
                return StepTargetRef(kind="tag", ref=m.group(0))
        if arg.startswith("--grep="):
            m = _GREP_RE.search(arg[7:])
            if m:
                return StepTargetRef(kind="tag", ref=m.group(0))
        if arg.startswith("--tags="):
            m = _GREP_RE.search(arg[7:])
            if m:
                return StepTargetRef(kind="tag", ref=m.group(0))
        if arg == "--tags" and nxt:
            m = _GREP_RE.search(nxt)
            if m:
                return StepTargetRef(kind="tag", ref=m.group(0))
        if arg.startswith("-testSuitePath="):
            return StepTargetRef(kind="suite", ref=_normalize_suite_ref(arg[len("-testSuitePath=") :]))
        if arg == "-testSuitePath" and nxt:
            return StepTargetRef(kind="suite", ref=_normalize_suite_ref(nxt))
        if framework == "katalon" and arg.startswith("Test Suites/"):
            return StepTargetRef(kind="suite", ref=_normalize_suite_ref(arg))
    return None


def _scan_feature_file(
    adapter_name: str, framework: SupportedFramework, file_path: Path
) -> List[DiscoveredTestCase]:
    lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    found: List[DiscoveredTestCase] = []
    pending_tags: List[str] = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            pending_tags.extend(_TAG_RE.findall(line))
            continue
        if _SCENARIO_RE.match(line) and pending_tags:
            title = re.sub(r"^[^:]+:\s*", "", line).strip()
            primary, produces, consumes = _split_contract_tags(pending_tags)
            for tag in primary:
                found.append(
                    DiscoveredTestCase(
                        adapter=adapter_name,
                        framework=framework,
                        kind="tag",
                        ref=tag,
                        file_path=str(file_path),
                        title=title,
                        produces=list(produces),
                        consumes=list(consumes),
                    )
                )
            pending_tags = []
            continue
        if _FEATURE_RE.match(line):
            continue
        pending_tags = []
    return found


def _scan_katalon_suite_file(
    adapter_name: str, adapter_cwd: Path, file_path: Path
) -> Optional[DiscoveredTestCase]:
    content = file_path.read_text(encoding="utf-8", errors="replace")
    if "<TestSuiteEntity" not in content and "<testCaseLink" not in content:
        return None
    rel = os.path.relpath(file_path, adapter_cwd).replace("\\", "/")
    rel_no_ext = re.sub(r"\.ts$", "", rel, flags=re.IGNORECASE)
    desc_m = re.search(r"<description>([\s\S]*?)</description>", content, re.IGNORECASE)
    name_m = re.search(r"<name>([\s\S]*?)</name>", content, re.IGNORECASE)
    _, produces, consumes = _split_contract_tags(_TAG_RE.findall(content))
    title = (name_m.group(1).strip() if name_m else "") or (desc_m.group(1).strip() if desc_m else "") or None
    return DiscoveredTestCase(
        adapter=adapter_name,
        framework="katalon",
        kind="suite",
        ref=_normalize_suite_ref(rel_no_ext),
        file_path=str(file_path),
        title=title,
        produces=produces,
        consumes=consumes,
    )


def _scan_generic_tagged_file(
    adapter_name: str, framework: SupportedFramework, file_path: Path
) -> List[DiscoveredTestCase]:
    content = file_path.read_text(encoding="utf-8", errors="replace")
    tags = _TAG_RE.findall(content)
    if not tags:
        return []
    primary, produces, consumes = _split_contract_tags(tags)
    return [
        DiscoveredTestCase(
            adapter=adapter_name,
            framework=framework,
            kind="tag",
            ref=tag,
            file_path=str(file_path),
            produces=list(produces),
            consumes=list(consumes),
        )
        for tag in primary
    ]


def _split_contract_tags(tags: List[str]) -> Tuple[List[str], List[str], List[str]]:
    primary: Dict[str, None] = {}
    produces: Dict[str, None] = {}
    consumes: Dict[str, None] = {}
    for raw in tags:
        if raw.startswith("@orch-produces:"):
            produces[raw[len("@orch-produces:") :]] = None
        elif raw.startswith("@orch-consumes:"):
            consumes[raw[len("@orch-consumes:") :]] = None
        else:
            primary[raw] = None
    return list(primary.keys()), list(produces.keys()), list(consumes.keys())


def _normalize_suite_ref(raw: str) -> str:
    cleaned = raw.strip().strip("'").strip('"').replace("\\", "/")
    return re.sub(r"\.ts$", "", cleaned, flags=re.IGNORECASE)


def _walk_files(root: Path) -> List[Path]:
    out: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            out.append(Path(dirpath) / fname)
    return out


def _deduplicate(items: List[DiscoveredTestCase]) -> List[DiscoveredTestCase]:
    seen: Dict[str, DiscoveredTestCase] = {}
    for item in items:
        key = f"{item.adapter}:{item.kind}:{item.ref}:{item.file_path}"
        existing = seen.get(key)
        if existing is None:
            seen[key] = item
        else:
            existing.produces = list(dict.fromkeys([*existing.produces, *item.produces]))
            existing.consumes = list(dict.fromkeys([*existing.consumes, *item.consumes]))
    return sorted(seen.values(), key=lambda x: x.ref)
