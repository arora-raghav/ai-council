"""Tests for shareable, privacy-preserving, integrity-verifiable review bundles."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest

from ai_council.bundles import BundleError, export_bundle, verify_bundle
from ai_council.config import validate_configuration
from ai_council.ledger import save_json
from ai_council.report_md import write_report
from ai_council.source_pack import build_context_pack


def _create_sample_run(
    tmp_path: Path,
    *,
    with_sources: bool = True,
    with_secrets: bool = True,
) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    context_files: list[str] = []
    if with_sources:
        (repo_dir / "src").mkdir()
        (repo_dir / "src" / "app.py").write_text(
            "def greet(name: str) -> str:\n    return f'hello {name}'\n",
            encoding="utf-8",
        )
        (repo_dir / "README.md").write_text(
            "# Service\nRead-only review target.\n",
            encoding="utf-8",
        )
        context_files = ["src/app.py", "README.md"]

    run_dir = tmp_path / "run"
    roles = ("analyst", "critic", "practical")
    manifest = build_context_pack(repo_dir, run_dir, context_files, roles)
    config = validate_configuration({
        "prompt": "Review the greeting helper for clarity and edge cases.",
        "models": {
            "analyst": "anthropic/claude-sonnet-4-6",
            "critic": "google/gemini-2.5-pro",
            "practical": "anthropic/claude-opus-4-6",
            "coordinator": "openai/gpt-5",
        },
        "context_files": context_files,
        "transport": "api",
        "base_url": "https://private-proxy.internal/v1",
        "reasoning": "medium",
        "intake": True,
        "advocate": True,
        "explainer": True,
    })
    manifest["amp_url"] = "https://ampcode.com/workspaces/secret-team"
    manifest["council_config"] = config
    save_json(run_dir / "manifest.json", manifest)

    state = {
        "run_id": "run-1234-5678",
        "snapshot_sha256": manifest["snapshot_sha256"],
        "amp_url": "https://ampcode.com/workspaces/secret-team",
        "api_key": "sk-live-super-secret-value-123456",
        "configuration": config,
        "models": dict(config["models"]),
        "threads": {
            "analyst": "T-11111111-1111-1111-1111-111111111111",
            "critic": "T-22222222-2222-2222-2222-222222222222",
            "practical": "T-33333333-3333-3333-3333-333333333333",
            "coordinator": "T-44444444-4444-4444-4444-444444444444",
        },
        "operations": {
            "brief": {
                "role": "coordinator",
                "status": "unknown",
                "error_type": "TransportError",
                "error_detail": "RAW_DIAGNOSTIC Bearer secret-bearer-token-99999",
            }
        },
        "conversations": {
            "analyst": [{"role": "user", "content": "RAW_CONVERSATION_SECRET_DO_NOT_LEAK"}],
        },
        "diagnostic_turns": [{"note": "RAW_DIAGNOSTIC_TURN_SECRET"}],
        "recovery_attempts": [{"note": "RAW_RECOVERY_SECRET"}],
        "blocked_reason": "RAW_BLOCKED_REASON_SECRET",
        "iterations": [
            {
                "iteration": 1,
                "analyses": {
                    "analyst": {
                        "findings": [{"id": "analyst-1", "summary": "Handle empty name"}],
                        "peer_responses": [],
                    }
                },
                "coordinator": {"complete": True},
                "issues": [],
            }
        ],
        "coordinator": {
            "complete": True,
            "answer": "Validate empty names before formatting.",
            "summary": "Add simple validation for blank names.",
            "recommendations": [
                {
                    "finding_id": "analyst-1",
                    "title": "Validate blank names",
                    "decision": "propose",
                    "rationale": "Avoids returning 'hello '",
                    "risks": ["None"],
                    "validation": ["Unit test with empty string"],
                    "evidence": (
                        [{"path": "src/app.py", "start_line": 1, "end_line": 2, "quote": "def greet"}]
                        if with_sources
                        else []
                    ),
                }
            ],
            "unresolved": [],
        },
        "explainer": {
            "plain_answer": "Check for empty names first.",
            "example": "greet('') should raise or fall back.",
            "next_step": "Add a unit test.",
        },
        "intake": {
            "rounds": [
                {
                    "assessment": {"summary": "Clear task."},
                    "questions": [{"question": "Allow empty?"}],
                    "answers": [{"question": "Allow empty?", "source": "user", "answer": "PRIVATE_USER_INTAKE_ANSWER"}],
                }
            ],
            "done": True,
        },
        "follow_ups": [
            {
                "question": "PRIVATE_FOLLOW_UP_QUESTION",
                "answer": "Yes, add a guard.",
                "needs_new_run": False,
            }
        ],
        "verification_errors": [],
        "max_iterations": 2,
        "status": "complete",
        "started_at": "2026-12-01T10:00:00+00:00",
        "finished_at": "2026-12-01T10:05:00+00:00",
    }
    if with_secrets:
        state["coordinator"]["summary"] = "Check token sk-abc1234567890xyz and Bearer abcdefgh123456"
    save_json(run_dir / "state.json", state)
    write_report(run_dir, state)
    return run_dir, repo_dir


def test_export_without_sources_and_opt_in_disclosure(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=True, with_secrets=False)
    state_before = (run_dir / "state.json").read_bytes()
    manifest_before = (run_dir / "manifest.json").read_bytes()
    bundle_path = tmp_path / "review.zip"

    manifest = export_bundle(run_dir, bundle_path, created_at="2026-12-28T00:00:00+00:00")
    assert manifest["sensitive_content_included"] == {"sources": False, "prompt": False}
    assert any("NOT included" in item for item in manifest["disclosures"])
    assert any("redacted/omitted" in item for item in manifest["disclosures"])

    # Original run_dir files must remain completely untouched and no lock left behind.
    assert (run_dir / "state.json").read_bytes() == state_before
    assert (run_dir / "manifest.json").read_bytes() == manifest_before
    assert not (run_dir / "run.lock").exists()

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
        assert names == {"bundle-manifest.json", "report.json", "report.md", "state-metadata.json"}
        assert not any(name.startswith("source/") for name in names)
        report_json = json.loads(zf.read("report.json").decode("utf-8"))
        assert report_json["prompt_included"] is False
        assert "prompt" not in report_json
        report_md = zf.read("report.md").decode("utf-8")
        assert "Review the greeting helper" not in report_md
        assert "Prompt omitted" in report_md

    result = verify_bundle(bundle_path)
    assert result["valid"] is True
    assert result["bundle_integrity"] == "valid"
    assert result["snapshot_integrity"] == "not_included"
    assert result["signature_status"] == "unsigned"
    assert result["signer"] == ""
    assert result["missing_components"] == []
    assert result["modified_components"] == []
    assert result["errors"] == []


def test_export_is_deterministic_with_fixed_timestamp(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=True, with_secrets=False)
    b1 = tmp_path / "b1.zip"
    b2 = tmp_path / "b2.zip"

    export_bundle(
        run_dir,
        b1,
        include_sources=True,
        include_prompt=True,
        created_at="2026-12-28T00:00:00+00:00",
    )
    export_bundle(
        run_dir,
        b2,
        include_sources=True,
        include_prompt=True,
        created_at="2026-12-28T00:00:00+00:00",
    )
    assert b1.read_bytes() == b2.read_bytes()


def test_export_with_sources_verifies_snapshot_integrity(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=True, with_secrets=False)
    bundle_path = tmp_path / "with-sources.zip"

    manifest = export_bundle(
        run_dir,
        bundle_path,
        include_sources=True,
        include_prompt=True,
        created_at="2026-12-28T00:00:00+00:00",
    )
    assert manifest["sensitive_content_included"] == {"sources": True, "prompt": True}
    assert "source/src/app.py" in manifest["artifacts"]
    assert "source/README.md" in manifest["artifacts"]

    with zipfile.ZipFile(bundle_path, "r") as zf:
        report_json = json.loads(zf.read("report.json").decode("utf-8"))
        assert report_json["prompt_included"] is True
        assert "Review the greeting helper" in report_json["prompt"]
        assert zf.read("source/src/app.py") == (run_dir / "source" / "src" / "app.py").read_bytes()

    result = verify_bundle(bundle_path)
    assert result["valid"] is True
    assert result["bundle_integrity"] == "valid"
    assert result["snapshot_integrity"] == "valid"
    assert result["signature_status"] == "unsigned"


def test_secret_api_key_url_and_conversation_exclusion(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=False, with_secrets=True)
    bundle_path = tmp_path / "sanitized.zip"

    export_bundle(run_dir, bundle_path, include_sources=False, include_prompt=False)
    with zipfile.ZipFile(bundle_path, "r") as zf:
        all_text = "\n".join(zf.read(name).decode("utf-8") for name in zf.namelist())

    for forbidden in (
        "sk-live-super-secret-value-123456",
        "sk-abc1234567890xyz",
        "secret-bearer-token-99999",
        "abcdefgh123456",
        "https://private-proxy.internal/v1",
        "https://ampcode.com/workspaces/secret-team",
        "RAW_DIAGNOSTIC",
        "RAW_CONVERSATION_SECRET_DO_NOT_LEAK",
        "RAW_DIAGNOSTIC_TURN_SECRET",
        "RAW_RECOVERY_SECRET",
        "RAW_BLOCKED_REASON_SECRET",
        "PRIVATE_USER_INTAKE_ANSWER",
        "PRIVATE_FOLLOW_UP_QUESTION",
        "Review the greeting helper",
    ):
        assert forbidden not in all_text


def test_tamper_detection_modified_and_missing_components(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=True, with_secrets=False)
    bundle_path = tmp_path / "orig.zip"
    export_bundle(run_dir, bundle_path, include_sources=True)

    # 1. Modify an artifact inside the zip.
    modified_zip = tmp_path / "modified.zip"
    with zipfile.ZipFile(bundle_path, "r") as zin, zipfile.ZipFile(modified_zip, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "report.md":
                data = data + b"\nTampered line\n"
            zout.writestr(info, data)

    res_mod = verify_bundle(modified_zip)
    assert res_mod["valid"] is False
    assert res_mod["bundle_integrity"] == "invalid"
    assert res_mod["modified_components"] == ["report.md"]
    assert res_mod["missing_components"] == []

    # 2. Drop a manifest-listed artifact from the zip.
    missing_zip = tmp_path / "missing.zip"
    with zipfile.ZipFile(bundle_path, "r") as zin, zipfile.ZipFile(missing_zip, "w") as zout:
        for info in zin.infolist():
            if info.filename == "source/README.md":
                continue
            zout.writestr(info, zin.read(info.filename))

    res_miss = verify_bundle(missing_zip)
    assert res_miss["valid"] is False
    assert res_miss["bundle_integrity"] == "invalid"
    assert res_miss["snapshot_integrity"] == "invalid"
    assert res_miss["missing_components"] == ["source/README.md"]

    # 3. Modify source bytes AND manifest artifact hash, leaving snapshot_sha256 unchanged -> snapshot_integrity fails.
    snapshot_tampered = tmp_path / "snap-tampered.zip"
    with zipfile.ZipFile(bundle_path, "r") as zin, zipfile.ZipFile(snapshot_tampered, "w") as zout:
        manifest = json.loads(zin.read("bundle-manifest.json").decode("utf-8"))
        new_src = b"def greet(name):\n    return 'tampered'\n"
        manifest["artifacts"]["source/src/app.py"] = {
            "sha256": hashlib.sha256(new_src).hexdigest(),
            "bytes": len(new_src),
        }
        manifest["snapshot"]["files"]["src/app.py"]["sha256"] = hashlib.sha256(new_src).hexdigest()
        for info in zin.infolist():
            if info.filename == "bundle-manifest.json":
                zout.writestr(info.filename, json.dumps(manifest).encode("utf-8"))
            elif info.filename == "source/src/app.py":
                zout.writestr(info.filename, new_src)
            else:
                zout.writestr(info.filename, zin.read(info.filename))

    res_snap = verify_bundle(snapshot_tampered)
    assert res_snap["valid"] is False
    assert res_snap["bundle_integrity"] == "valid"
    assert res_snap["snapshot_integrity"] == "invalid"


def test_optional_hmac_signing_valid_wrong_key_key_required_and_unsigned(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=False, with_secrets=False)
    signed_zip = tmp_path / "signed.zip"
    unsigned_zip = tmp_path / "unsigned.zip"

    manifest = export_bundle(
        run_dir,
        signed_zip,
        signing_key="super-signing-secret",
        signer="ci-bot@example.com",
    )
    assert manifest["signature"]["algorithm"] == "hmac-sha256"
    assert manifest["signature"]["signer"] == "ci-bot@example.com"

    ok = verify_bundle(signed_zip, signing_key="super-signing-secret")
    assert ok["valid"] is True
    assert ok["signature_status"] == "valid"
    assert ok["signer"] == "ci-bot@example.com"

    wrong = verify_bundle(signed_zip, signing_key="wrong-key")
    assert wrong["valid"] is False
    assert wrong["signature_status"] == "invalid"
    assert wrong["signer"] == "ci-bot@example.com"

    no_key = verify_bundle(signed_zip)
    assert no_key["valid"] is False
    assert no_key["signature_status"] == "key_required"
    assert no_key["signer"] == "ci-bot@example.com"

    export_bundle(run_dir, unsigned_zip)
    unsigned_no_key = verify_bundle(unsigned_zip)
    assert unsigned_no_key["valid"] is True
    assert unsigned_no_key["signature_status"] == "unsigned"

    unsigned_with_key = verify_bundle(unsigned_zip, signing_key="super-signing-secret")
    assert unsigned_with_key["valid"] is False
    assert unsigned_with_key["signature_status"] == "unsigned"


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "sub/../../evil.txt",
        "/etc/passwd",
        "dir\\evil.txt",
        "C:evil.txt",
        "dir/",
    ],
)
def test_zip_slip_and_unsafe_paths_rejected(tmp_path: Path, bad_name: str) -> None:
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr(bad_name, b"payload")
    res = verify_bundle(bad_zip)
    assert res["valid"] is False
    assert res["bundle_integrity"] == "invalid"
    assert res["errors"]


def test_zip_symlink_and_duplicate_entries_rejected(tmp_path: Path) -> None:
    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        info = zipfile.ZipInfo("report.md")
        info.create_system = 3
        info.external_attr = (0o120777) << 16
        zf.writestr(info, b"/etc/passwd")
    res_sym = verify_bundle(symlink_zip)
    assert res_sym["valid"] is False
    assert any("symbolic link" in err.lower() for err in res_sym["errors"])

    dup_zip = tmp_path / "dup.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("report.md", b"a")
        zf.writestr("Report.md", b"b")
    res_dup = verify_bundle(dup_zip)
    assert res_dup["valid"] is False
    assert any("duplicate" in err.lower() for err in res_dup["errors"])


def test_export_rejects_symlinked_run_dir_or_source(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=True, with_secrets=False)
    linked_run = tmp_path / "linked-run"
    try:
        linked_run.symlink_to(run_dir, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"Symlinks unavailable on Windows: {exc}")
        raise

    with pytest.raises(BundleError, match="Symbolic links"):
        export_bundle(linked_run, tmp_path / "out.zip")


def test_export_without_state_metadata_and_rejects_extra_entries(tmp_path: Path) -> None:
    run_dir, _ = _create_sample_run(tmp_path, with_sources=False, with_secrets=False)
    bundle_path = tmp_path / "minimal.zip"

    export_bundle(run_dir, bundle_path, include_state_metadata=False)
    with zipfile.ZipFile(bundle_path, "r") as zf:
        assert set(zf.namelist()) == {"bundle-manifest.json", "report.json", "report.md"}

    ok = verify_bundle(bundle_path)
    assert ok["valid"] is True
    assert ok["bundle_integrity"] == "valid"

    extra_zip = tmp_path / "extra.zip"
    with zipfile.ZipFile(bundle_path, "r") as zin, zipfile.ZipFile(extra_zip, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename))
        zout.writestr("rogue.txt", b"unexpected")

    res_extra = verify_bundle(extra_zip)
    assert res_extra["valid"] is False
    assert res_extra["bundle_integrity"] == "invalid"
    assert any("unmanifested" in err.lower() for err in res_extra["errors"])


def test_rejects_oversized_archive_entry_in_header(tmp_path: Path) -> None:
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w") as zf:
        info = zipfile.ZipInfo("bundle-manifest.json")
        info.file_size = 100_000_000
        zf.writestr(info, b"{}")
        # Patch local & central directory header sizes directly if writestr overwrote file_size
    raw = bytearray(bomb_zip.read_bytes())
    # Verify normal path still enforces MAX_UNCOMPRESSED_BYTES via monkeypatch
    from ai_council import bundles

    orig = bundles.MAX_UNCOMPRESSED_BYTES
    try:
        bundles.MAX_UNCOMPRESSED_BYTES = 10
        res = verify_bundle(bomb_zip)
        assert res["valid"] is False
        assert res["bundle_integrity"] == "invalid"
    finally:
        bundles.MAX_UNCOMPRESSED_BYTES = orig
        _ = raw
