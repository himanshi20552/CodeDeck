"""Evidence-backed dependency, architecture, quality and change-impact analysis."""
from __future__ import annotations

import ast
import json
import logging
import re
import posixpath
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import httpx

logger = logging.getLogger("deploymind")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build", "target", ".next", "vendor"}
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go"}


def _read(path: Path, limit: int = 500_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[:limit]
    except OSError:
        return ""


def _version_tuple(version: str) -> tuple[int, ...] | None:
    parts = re.match(r"^v?(\d+(?:\.\d+){0,5})", version)
    return tuple(int(part) for part in parts.group(1).split(".")) if parts else None


def _parse_requirements(path: Path) -> list[dict]:
    output = []
    for line in _read(path).splitlines():
        line = line.split("#", 1)[0].strip()
        match = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?\s*==\s*([A-Za-z0-9_.+!-]+)", line)
        if match:
            output.append({"name": match.group(1), "version": match.group(2), "ecosystem": "PyPI", "manifest": path.name, "declared": match.group(2)})
    return output


def discover_dependencies(root: Path) -> tuple[list[dict], list[str]]:
    dependencies: dict[tuple[str, str, str], dict] = {}
    declared_versions: dict[tuple[str, str], tuple[str, str]] = {}
    unsupported: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file() or any(part.lower() in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix()
        if path.name == "package-lock.json":
            try:
                lock = json.loads(_read(path))
                package_manifest = path.parent / "package.json"
                try:
                    declared_manifest = json.loads(_read(package_manifest))
                    for section in ("dependencies", "devDependencies", "optionalDependencies"):
                        for name, value in (declared_manifest.get(section) or {}).items():
                            if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?", value):
                                declared_versions[("npm", name)] = (value, package_manifest.relative_to(root).as_posix())
                except (json.JSONDecodeError, OSError):
                    pass
                packages = lock.get("packages")
                if isinstance(packages, dict):
                    for location, item in packages.items():
                        if not location or not location.startswith("node_modules/") or not isinstance(item, dict) or not item.get("version"):
                            continue
                        name = item.get("name") or location.split("node_modules/")[-1]
                        dependencies[("npm", name, item["version"])] = {"name": name, "version": item["version"], "ecosystem": "npm", "manifest": relative}
                else:
                    def visit(items):
                        for name, item in (items or {}).items():
                            if isinstance(item, dict):
                                if item.get("version"):
                                    dependencies[("npm", name, item["version"])] = {"name": name, "version": item["version"], "ecosystem": "npm", "manifest": relative}
                                visit(item.get("dependencies"))
                    visit(lock.get("dependencies"))
            except (json.JSONDecodeError, OSError):
                unsupported.append(relative)
        elif path.name == "requirements.txt":
            for item in _parse_requirements(path):
                declared_versions[(item["ecosystem"], item["name"])] = (item["version"], relative)
        elif path.name == "poetry.lock":
            try:
                parsed = tomllib.loads(_read(path))
                for item in parsed.get("package", []):
                    if item.get("name") and item.get("version"):
                        dependencies[("PyPI", item["name"], item["version"])] = {"name": item["name"], "version": item["version"], "ecosystem": "PyPI", "manifest": relative}
            except (tomllib.TOMLDecodeError, OSError):
                unsupported.append(relative)
        elif path.name == "pyproject.toml":
            try:
                parsed = tomllib.loads(_read(path))
                declared = list(parsed.get("project", {}).get("dependencies", []))
                poetry_declared = parsed.get("tool", {}).get("poetry", {}).get("dependencies", {})
                if isinstance(poetry_declared, dict):
                    declared.extend(f"{name} {version}" for name, version in poetry_declared.items())
                for spec in declared:
                    if not isinstance(spec, str):
                        continue
                    match = re.match(r"^([A-Za-z0-9_.-]+)\s*==\s*([A-Za-z0-9_.+!-]+)", spec)
                    if match:
                        declared_versions[("PyPI", match.group(1))] = (match.group(2), relative)
            except (tomllib.TOMLDecodeError, OSError):
                unsupported.append(relative)
        elif path.name == "pom.xml":
            try:
                tree = ET.fromstring(_read(path))
                for item in tree.findall(".//{*}dependencies/{*}dependency"):
                    group, name, version = (item.findtext(f"{{*}}{key}") for key in ("groupId", "artifactId", "version"))
                    if group and name and version and "$" not in version:
                        package = f"{group}:{name}"
                        dependencies[("Maven", package, version)] = {"name": package, "version": version, "ecosystem": "Maven", "manifest": relative}
            except ET.ParseError:
                unsupported.append(relative)
    for identity, (version, manifest) in declared_versions.items():
        matching = [item for item in dependencies.values() if (item["ecosystem"], item["name"]) == identity]
        if matching:
            for item in matching:
                item["declared"] = version
                item["declared_manifest"] = manifest
        else:
            dependencies[(identity[0], identity[1], version)] = {"name": identity[1], "version": version,
                                                                  "ecosystem": identity[0], "manifest": manifest,
                                                                  "declared": version, "declared_manifest": manifest}
    return sorted(dependencies.values(), key=lambda item: (item["ecosystem"], item["name"].lower(), item["version"])), sorted(set(unsupported))


def check_vulnerabilities(dependencies: list[dict], unsupported_manifests: list[str] | None = None) -> dict:
    checked_at = datetime.now(timezone.utc).isoformat()
    queries = [{"package": {"name": item["name"], "ecosystem": item["ecosystem"]}, "version": item["version"]} for item in dependencies[:500]]
    vulnerabilities = []
    status = "available"
    message = "Checked pinned versions against OSV.dev vulnerability records."
    if not queries:
        status, message = "no_supported_lockfile", "No pinned dependencies from a supported lockfile or exact manifest were found."
    else:
        try:
            response = httpx.post("https://api.osv.dev/v1/querybatch", json={"queries": queries}, timeout=18.0)
            response.raise_for_status()
            results = response.json().get("results", [])
            for dependency, result in zip(dependencies[:500], results):
                for vuln in result.get("vulns", []) if isinstance(result, dict) else []:
                    affected = next((item for item in vuln.get("affected", []) if item.get("package", {}).get("ecosystem") == dependency["ecosystem"] and item.get("package", {}).get("name") == dependency["name"]), {})
                    ranges = affected.get("ranges", [])
                    fixed = next((event.get("fixed") for item in ranges for event in item.get("events", []) if event.get("fixed")), None)
                    range_summary = "; ".join(
                        f"{item.get('type', 'range')}: " + ", ".join(
                            f"{key} {event[key]}" for event in item.get("events", []) for key in ("introduced", "fixed", "last_affected") if key in event
                        ) for item in ranges
                    )
                    severity = (vuln.get("database_specific") or {}).get("severity")
                    # OSV severity entries are often CVSS vectors, not severity
                    # labels. Do not present a vector string as a severity.
                    if not isinstance(severity, str) or severity.upper() not in {"CRITICAL", "HIGH", "MODERATE", "MEDIUM", "LOW"}:
                        severity = "UNKNOWN"
                    vulnerabilities.append({"package": dependency["name"], "installed_version": dependency["version"],
                                            "ecosystem": dependency["ecosystem"], "vulnerable_range": range_summary or "OSV advisory match",
                                            "severity": str(severity).upper(),
                                            "id": vuln.get("id"), "aliases": vuln.get("aliases", []),
                                            "description": (vuln.get("summary") or vuln.get("details") or "OSV advisory; see reference.")[:1200],
                                            "fixed_version": fixed,
                                            "references": [ref.get("url") for ref in vuln.get("references", []) if ref.get("url")][:8],
                                            "evidence": "OSV.dev advisory matched the locked package name, ecosystem, and version."})
            if len(dependencies) > 500:
                message = "Checked the first 500 pinned dependencies against OSV.dev; remaining packages were not queried."
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            status, message = "unavailable", f"OSV.dev could not be reached ({type(exc).__name__}); no vulnerability conclusion is available."
            vulnerabilities = []
    grouped = Counter(str(item.get("severity", "UNKNOWN")).upper() for item in vulnerabilities)
    return {"source": "OSV.dev", "status": status, "checked_at": checked_at, "message": message,
            "vulnerability_count": len(vulnerabilities), "severity_counts": dict(grouped),
            "findings": vulnerabilities, "unsupported_manifests": unsupported_manifests or []}


def _module_for(relative: str) -> str:
    parts = PurePosixPath(relative).parts
    return parts[0] if len(parts) > 1 else PurePosixPath(relative).stem


def architecture_map(root: Path, dependencies: list[dict]) -> dict:
    files = []
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in SOURCE_SUFFIXES and not any(part.lower() in SKIP_DIRS for part in path.relative_to(root).parts):
            files.append(path)
            if len(files) >= 4000:
                break
    modules: dict[str, list[str]] = defaultdict(list)
    edges: Counter = Counter()
    roots = {_module_for(path.relative_to(root).as_posix()) for path in files}
    dependency_names = {item["name"] for item in dependencies}
    for path in files:
        relative = path.relative_to(root).as_posix()
        source_module = _module_for(relative)
        modules[source_module].append(relative)
        text = _read(path)
        imports: list[str] = []
        if path.suffix == ".py":
            try:
                parsed = ast.parse(text)
                for node in ast.walk(parsed):
                    if isinstance(node, ast.Import):
                        imports.extend(alias.name.split(".", 1)[0] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imports.append(node.module.split(".", 1)[0])
            except SyntaxError:
                continue
        else:
            imports.extend(re.findall(r"(?:from|require\s*\()\s*['\"]([^'\"]+)['\"]", text))
        for target in imports:
            if target.startswith("."):
                resolved = posixpath.normpath(PurePosixPath(relative).parent.joinpath(target).as_posix())
                target_module = resolved.split("/", 1)[0]
            else:
                target_module = target.split(".", 1)[0].split("/", 1)[0]
            if target_module in roots and target_module != source_module:
                edges[(source_module, target_module)] += 1
            elif not target.startswith("."):
                external_name = next((name for name in dependency_names if target == name or target.startswith(name + "/") or target.split(".", 1)[0] == name), None)
                if external_name:
                    edges[(source_module, f"package:{external_name}")] += 1
    nodes = [{"id": f"module:{name}", "label": name, "kind": "internal_module", "file_count": len(paths), "file_path": paths[0], "source_paths": paths[:8]}
             for name, paths in sorted(modules.items())[:80]]
    for name in sorted(dependency_names)[:20]:
        nodes.append({"id": f"package:{name}", "label": name, "kind": "external_dependency", "file_count": 0, "file_path": None, "source_paths": []})
    links = [{"source": f"module:{source}", "target": target if target.startswith("package:") else f"module:{target}",
              "kind": "imports", "evidence_count": count}
             for (source, target), count in edges.most_common(200)]
    return {"status": "available" if files else "empty", "source": "source imports and discovered dependency manifests",
            "file_count": len(files), "truncated": len(files) >= 4000, "nodes": nodes, "edges": links}


def static_quality(root: Path) -> list[dict]:
    findings = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in SOURCE_SUFFIXES or any(part.lower() in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix()
        text = _read(path)
        lines = text.splitlines()
        if len(lines) > 800:
            findings.append({"kind": "verified_static", "priority": "medium", "path": relative, "line": 1,
                             "title": "Large source file", "evidence": f"The file contains {len(lines)} lines.",
                             "suggestion": "Consider splitting cohesive responsibilities into smaller modules."})
        if path.suffix == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = getattr(node, "end_lineno", node.lineno) - node.lineno + 1
                    branches = sum(isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Match, ast.ExceptHandler)) for child in ast.walk(node))
                    if length > 100:
                        findings.append({"kind": "verified_static", "priority": "medium", "path": relative, "line": node.lineno,
                                         "title": "Long function", "evidence": f"{node.name} spans {length} source lines.",
                                         "suggestion": "Split the function around clear operations and keep shared state explicit."})
                    if branches > 14:
                        findings.append({"kind": "verified_static", "priority": "high", "path": relative, "line": node.lineno,
                                         "title": "High branch complexity", "evidence": f"{node.name} contains {branches} branch or exception blocks.",
                                         "suggestion": "Extract decision rules into named helpers and add focused tests for each branch."})
    return findings[:500]


def analyze_impact(snapshot: dict, architecture: dict) -> dict:
    changed = sorted(set((snapshot.get("added") or []) + (snapshot.get("modified") or []) + (snapshot.get("deleted") or [])))
    if not snapshot.get("comparison_available"):
        return {"status": "unavailable", "evidence": "No previous Git revision was available for comparison.", "changed_files": [], "affected_modules": [], "related_tests": [], "risks": [], "recommended_tests": []}
    modules = {_module_for(path) for path in changed}
    affected = set(modules)
    relationships = []
    for edge in architecture.get("edges", []):
        source = edge.get("source", "").removeprefix("module:")
        target = edge.get("target", "").removeprefix("module:")
        if target in modules and source not in modules:
            affected.add(source)
            relationships.append({"module": source, "depends_on": target, "relationship": "static import edge"})
    tests = [path for node in architecture.get("nodes", []) for path in node.get("source_paths", []) if path.startswith(("tests/", "test/"))]
    related_tests = [path for path in tests if any(Path(changed_path).stem.lower() in path.lower() for changed_path in changed if Path(changed_path).stem)]
    risks = []
    if any(re.search(r"(^|/)(package(-lock)?\.json|requirements[^/]*\.txt|poetry\.lock|pyproject\.toml|pom\.xml|build\.gradle)$", path, re.I) for path in changed):
        risks.append({"category": "dependencies", "confidence": "direct", "message": "A supported dependency manifest or lockfile changed."})
    if any(re.search(r"(^|/)(k8s|kubernetes|deploy|manifests)/|Dockerfile|\.ya?ml$", path, re.I) for path in changed):
        risks.append({"category": "deployment_configuration", "confidence": "direct", "message": "Container or deployment configuration changed."})
    if any(re.search(r"database|migration|schema|model", path, re.I) for path in changed):
        risks.append({"category": "data_layer", "confidence": "inferred", "message": "Changed path names indicate possible data-layer impact; inspect actual imports and migrations."})
    return {"status": "available", "evidence": "File changes are from the Git diff of the captured commit and its first parent; import relationships are static source evidence.",
            "changed_files": changed, "affected_modules": sorted(affected), "direct_relationships": relationships,
            "related_tests": related_tests, "risks": risks, "recommended_tests": related_tests or ["No related tests could be identified from repository filenames; run the project’s documented test command."]}


def build_repository_intelligence(root: str | Path) -> dict:
    repository = Path(root)
    dependencies, unsupported = discover_dependencies(repository)
    exact_outdated = [{"package": item["name"], "installed_version": item["version"], "declared_version": item["declared"], "manifest": item["manifest"]}
                      for item in dependencies if item.get("declared") and item["declared"] != item["version"]]
    vulnerabilities = check_vulnerabilities(dependencies, unsupported)
    architecture = architecture_map(repository, dependencies)
    return {"dependencies": dependencies, "outdated_dependencies": exact_outdated,
            "vulnerability_analysis": vulnerabilities, "architecture": architecture,
            "quality_findings": static_quality(repository)}
