"""Validate the exact public release payload before archiving or publication."""
from __future__ import annotations

import argparse
import ast
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit

DENIED_PARTS = {".git", ".env", ".claude", ".runtime", "work", "output", "site", "data", "logs", "secrets", "credentials"}
DENIED_MODULES = {"codex_cli.py", "cookie_refresh.py", "openai_responses_free.py", "chzzk_browser_login.py", "daemon.py",
                  "dashboard.py", "dayline_origin_cold.py", "linux_owner.py"}
REJECTED_UI = {"skills/loki/runtime/ui/" + name for name in ("index.html", "review.js", "review.css")}
SECRET = re.compile(r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9]{24,}|-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----)")
VERSION_POLICY_ASSET = "vendor/chat-analyze-engine/config/loki_versions.json"

PREVIOUS_REBUILD = {
    "version": "3.0.9.6",
    "tag": "v3.0.9.6-r2",
    "previous_sha256": "064b44301710e70f4281879855f2b8d6f3b2c5befc054da5dc19519a4b24e386",
}
APPROVED_REBUILD = {
    "version": "3.0.9.6",
    "tag": "v3.0.9.6-r3",
    "previous_sha256": "1d6da9f6eac97f3a70d22eb33ab609ac611c273a149db73314b4438830423448",
}


class _LocalAssetReferences(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in {"src", "href"} and value:
                url = urlsplit(value)
                if not url.scheme and not url.netloc and url.path.startswith("/static/"):
                    self.paths.add(url.path)


def _version_contract(root, manifest, plugin):
    runtime = root / "skills/loki/runtime"
    policy = json.loads((runtime / VERSION_POLICY_ASSET).read_text(encoding="utf-8"))
    try:
        selected = policy["current_pipeline"]
        version = policy["pipelines"][selected]["version"]
    except (KeyError, TypeError) as error:
        raise ValueError("release_version_policy_contract") from error
    if (policy.get("schema_version") != "loki.version-policy.v1"
            or not isinstance(version, str) or not version):
        raise ValueError("release_version_policy_contract")
    source = json.loads((runtime / "source-manifest.json").read_text(encoding="utf-8"))
    if any(value != version for value in (manifest.get("version"), plugin.get("version"), source.get("version"))):
        raise ValueError("release_version_contract_changed")
    for manifest_name in (".claude-plugin/plugin.json", "gemini-extension.json", "plugin.json"):
        manifest_path = root / manifest_name
        if manifest_path.is_file():
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            if payload.get("version") != version:
                raise ValueError("release_version_contract_changed")
    claude_marketplace = root / ".claude-plugin/marketplace.json"
    if claude_marketplace.is_file():
        marketplace = json.loads(claude_marketplace.read_text(encoding="utf-8"))
        meta_version = (marketplace.get("metadata") or {}).get("version")
        if meta_version is not None and meta_version != version:
            raise ValueError("release_version_contract_changed")
        for entry in marketplace.get("plugins", ()):
            if isinstance(entry, dict) and entry.get("version") != version:
                raise ValueError("release_version_contract_changed")
    tag = f"v{version}"
    if manifest.get("rebuild") is not None:
        if manifest["rebuild"] not in (PREVIOUS_REBUILD, APPROVED_REBUILD) or manifest["rebuild"]["version"] != version:
            raise ValueError("release_rebuild_identity_mismatch")
        tag = manifest["rebuild"]["tag"]
    declarations = {
        "README.md": [f'alt="CVA-Loki {version}', f'alt="버전 {version}"', f'<h1 align="center">CVA-Loki {version}</h1>',
            f"{tag}/CVA-Loki-{version}.zip", f"{tag}/SHA256SUMS.txt",
            f"정식 요약 메커니즘 Loki {version}", f"| 기능 | 요약 메커니즘 {version} 동작 |",
            f"| 배포 버전 | `{version}` |",
            f"| 요약 메커니즘 | `{version}` · `latest`는 `{selected}` 선택 |"],
        "skills/loki/SKILL.md": [f"배포·플러그인·스킬·요약 메커니즘은 {version}이며 `latest`도 Loki {version}이다."],
        "docs/assets/readme-hero.svg": [f'<title id="title">CVA-Loki {version}'],
    }
    for name, expected in declarations.items():
        text = (root / name).read_text(encoding="utf-8")
        if any(value not in text for value in expected):
            raise ValueError("release_version_documentation_mismatch: " + name)


def _template_contract(runtime, ui, canonical_paths):
    assignment = next((node for node in ui.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "TEMPLATE_ASSETS"
                               for target in node.targets)), None)
    names = ast.literal_eval(assignment.value) if assignment else ()
    provenance_path = "vendor/loki-page-template/provenance.json"
    if not isinstance(names, tuple) or not names or provenance_path not in names:
        raise ValueError("release_template_runtime_incomplete")
    if any(not isinstance(name, str) or name not in canonical_paths for name in names):
        raise ValueError("release_template_runtime_incomplete")
    provenance = json.loads((runtime / provenance_path).read_text(encoding="utf-8"))
    selected = {"index.html", *(name for name in provenance["files"] if name.startswith("shared/loki/v1/"))}
    expected = {provenance_path, *("vendor/loki-page-template/v1/" + name for name in selected)}
    present = {name for name in canonical_paths if name.startswith("vendor/loki-page-template/")}
    if (set(names) != expected or len(names) != len(expected) or present != expected
            or not re.fullmatch(r"[a-f0-9]{16}", provenance.get("runtime_version", ""))):
        raise ValueError("release_template_runtime_closure_changed")
    for name in selected:
        raw = (runtime / "vendor/loki-page-template/v1" / name).read_bytes()
        identity = provenance["files"][name]
        if hashlib.sha256(raw).hexdigest() != identity["sha256"] or len(raw) != identity["bytes"]:
            raise ValueError("release_template_source_changed: " + name)


def validate(root):
    root = Path(root).resolve(strict=True)
    manifest = json.loads((root / "release-manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != "loki.release.v1":
        raise ValueError("release_manifest_schema")
    expected = {"release-manifest.json"}
    for row in manifest["files"]:
        name = row["path"]
        parts = PurePosixPath(name).parts
        if (not parts or PurePosixPath(name).is_absolute() or Path(name).is_absolute() or ":" in name or ".." in parts or "\\" in name
                or any(p.lower() in DENIED_PARTS or p.lower().startswith(".env") for p in parts)
                or parts[-1] in DENIED_MODULES or name in REJECTED_UI or name in expected):
            raise ValueError("release_payload_path_forbidden: " + name)
        target = root / name
        if not target.resolve().is_relative_to(root):
            raise ValueError("release_payload_outside_root: " + name)
        current = root
        for part in parts:
            current /= part
            if current.is_symlink() or (current.exists() and getattr(current.stat(), "st_file_attributes", 0) & 0x400):
                raise ValueError("release_payload_link: " + name)
        raw = target.read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"] or len(raw) != row["bytes"]:
            raise ValueError("release_payload_changed: " + name)
        if SECRET.search(raw.decode("utf-8", errors="ignore")):
            raise ValueError("release_secret_pattern: " + name)
        if name.endswith(".py"):
            compile(raw.decode("utf-8-sig"), name, "exec")
        expected.add(name)
    directories = {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents
                   if parent != PurePosixPath(".")}
    actual = set()
    pending = [root]
    while pending:
        directory = pending.pop()
        for child in directory.iterdir():
            name = child.relative_to(root).as_posix()
            if child.is_symlink() or getattr(child.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError("release_payload_link: " + name)
            if directory == root and child.name == ".git" and (child.is_dir() or child.is_file()):
                continue
            if child.is_dir():
                if name not in directories:
                    raise ValueError("release_unmanifested_payload: " + name)
                pending.append(child)
            elif child.is_file():
                actual.add(name)
            else:
                raise ValueError("release_unmanifested_payload: " + name)
    if expected != actual:
        raise ValueError("release_unmanifested_payload: " + ",".join(sorted(expected ^ actual)))
    plugin = json.loads((root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    if plugin["name"] != "loki" or plugin["skills"].rstrip("/") != "./skills":
        raise ValueError("release_plugin_contract")
    skill = root / "skills/loki"
    for name, label in (("LICENSE", "license"), ("CONTRIBUTING.md", "contribution")):
        if not (root / name).is_file() or not (skill / name).is_file():
            raise ValueError("release_policy_incomplete: " + name)
        if (root / name).read_bytes() != (skill / name).read_bytes():
            raise ValueError("release_skill_" + label + "_mismatch")
    for required in ("install.py", "verify_release.py"):
        if not (root / required).is_file():
            raise ValueError("release_installer_incomplete: " + required)
    for required in ("SKILL.md", "runtime/first_run.py", "runtime/writer_host.py", "runtime/Invoke-Loki.ps1", "runtime/loki.py", "runtime/source-manifest.json", "runtime/install.py", "runtime/branding.html",
                     "runtime/selftest.py", "runtime/requirements.txt", "runtime/local_tools.py", "runtime/node_runtime.py",
                     "runtime/device_setup.py", "runtime/multimodal_setup.py", "runtime/multimodal_worker.py",
                     "runtime/media_selftest.py", "runtime/review.py", "runtime/review_store.py",
                     "runtime/public_ui.py", "runtime/report_ui.py", "runtime/speech_setup.py", "runtime/transcribe_source.py", "runtime/source_acquire.py",
                     "runtime/exporters.py", "runtime/local_llm_author.py", "runtime/short_video_check.py",
                     "runtime/publish/builder/loki_template.py", "runtime/publish/builder/loki_runtime.py",
                     "runtime/publish/builder/report_sanitizers.py",
                     "runtime/scripts/admin/static/report_workspace_state.js", "runtime/scripts/admin/static/report_workspace_history.js",
                     "runtime/requirements-multimodal.txt", "runtime/requirements-speech.txt", "runtime/requirements-source.txt", "LICENSE"):
        if not (skill / required).is_file():
            raise ValueError("release_standalone_skill_incomplete: " + required)
    ui = ast.parse((skill / "runtime/public_ui.py").read_text(encoding="utf-8"))
    assignment = next((node for node in ui.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "UI_ASSETS" for target in node.targets)), None)
    names = ast.literal_eval(assignment.value) if assignment else ()
    canonical_paths = {name.removeprefix("skills/loki/runtime/") for name in expected
                       if name.startswith("skills/loki/runtime/")}
    pages = {"scripts/admin/templates/" + page + ".html" for page in ("home", "report_workspace", "report")}
    if (not isinstance(names, tuple) or not names
            or any(not isinstance(name, str) or name not in canonical_paths for name in names)
            or len(set(names)) != len(names) or not pages.issubset(names)):
        raise ValueError("release_canonical_ui_incomplete")
    routes = {"/static/admin/" + name.removeprefix("scripts/admin/static/"): name
              for name in names if name.startswith("scripts/admin/static/")}
    routes.update({"/static/shared-viewer/viewer.css": "pipeline/summary/viewer.css",
                   "/static/shared-viewer/viewer.js": "pipeline/summary/viewer.js"})
    for name in names:
        if name.endswith(".html"):
            references = _LocalAssetReferences()
            references.feed((skill / "runtime" / name).read_text(encoding="utf-8-sig"))
            for path in sorted(references.paths):
                if routes.get(path) not in names:
                    raise ValueError("release_canonical_ui_asset_missing: " + path)
    _template_contract(skill / "runtime", ui, canonical_paths)
    _version_contract(root, manifest, plugin)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    args = parser.parse_args()
    manifest = validate(args.path)
    print(json.dumps({"status": "PASS", "files": len(manifest["files"]), "version": manifest["version"]}))
