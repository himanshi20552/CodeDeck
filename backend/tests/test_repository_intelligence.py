import json

import httpx

from app.services.repository_intelligence import (
    analyze_impact, architecture_map, check_vulnerabilities, discover_dependencies, static_quality,
)


def test_dependency_inventory_and_osv_findings_are_evidence_based(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"dependencies":{"express":"4.18.2"}}', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": "sample"}, "node_modules/express": {"version": "4.18.2"}
    }}), encoding="utf-8")
    dependencies, unsupported = discover_dependencies(tmp_path)
    assert not unsupported
    assert dependencies == [{"name": "express", "version": "4.18.2", "ecosystem": "npm", "manifest": "package-lock.json",
                             "declared": "4.18.2", "declared_manifest": "package.json"}]

    class Response:
        def raise_for_status(self): pass
        def json(self):
            return {"results": [{"vulns": [{"id": "GHSA-test", "summary": "Example advisory", "database_specific": {"severity": "HIGH"},
                "affected": [{"package": {"name": "express", "ecosystem": "npm"}, "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "4.19.0"}]}]}],
                "references": [{"url": "https://example.test/advisory"}]}]}]}
    monkeypatch.setattr("app.services.repository_intelligence.httpx.post", lambda *args, **kwargs: Response())
    result = check_vulnerabilities(dependencies)
    assert result["status"] == "available"
    assert result["findings"][0]["severity"] == "HIGH"
    assert result["findings"][0]["fixed_version"] == "4.19.0"
    assert "fixed 4.19.0" in result["findings"][0]["vulnerable_range"]


def test_vulnerability_source_unavailable_never_claims_clean(tmp_path, monkeypatch):
    dependencies = [{"name": "requests", "version": "2.0.0", "ecosystem": "PyPI"}]
    monkeypatch.setattr("app.services.repository_intelligence.httpx.post", lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    result = check_vulnerabilities(dependencies)
    assert result["status"] == "unavailable"
    assert result["findings"] == []
    assert "no vulnerability conclusion" in result["message"]


def test_architecture_and_impact_use_static_import_and_git_evidence(tmp_path):
    (tmp_path / "api").mkdir(); (tmp_path / "services").mkdir()
    (tmp_path / "api" / "routes.py").write_text("from services import users\n", encoding="utf-8")
    (tmp_path / "services" / "users.py").write_text("def get_user():\n    return None\n", encoding="utf-8")
    graph = architecture_map(tmp_path, [{"name": "fastapi", "version": "0.1", "ecosystem": "PyPI"}])
    assert any(edge["source"] == "module:api" and edge["target"] == "module:services" for edge in graph["edges"])
    impact = analyze_impact({"comparison_available": True, "modified": ["services/users.py"], "added": [], "deleted": []}, graph)
    assert impact["status"] == "available"
    assert "api" in impact["affected_modules"]
    assert impact["direct_relationships"]


def test_static_quality_findings_include_source_lines(tmp_path):
    path = tmp_path / "large.py"
    path.write_text("def dense():\n" + "    if True:\n        pass\n" * 110, encoding="utf-8")
    findings = static_quality(tmp_path)
    assert findings
    assert all(item["kind"] == "verified_static" and item["path"] == "large.py" and item["line"] >= 1 for item in findings)
