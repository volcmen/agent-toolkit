from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "obsidian_memory.py"
SPEC = importlib.util.spec_from_file_location("obsidian_memory", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def qmd_status_output(collections: list[str], files: int = 12, updated: str = "2h ago") -> str:
    lines = ["QMD Status", "", "Documents", f"  Total:    {files * len(collections)} files indexed", "", "Collections"]
    for name in collections:
        lines += [
            f"  {name} (qmd://{name}/)",
            "    Pattern:  **/*.md",
            f"    Files:    {files} (updated {updated})",
            "    Contexts: 1",
        ]
    return "\n".join(lines) + "\n"


BASE = time.time() + 100_000.0


class ObsidianMemoryTests(unittest.TestCase):
    def make_vault(self, root: Path) -> Path:
        vault = root / "vault"
        (vault / "wiki").mkdir(parents=True)
        (vault / "projects" / "alpha" / "tasks").mkdir(parents=True)
        (vault / "daily").mkdir()
        (vault / "inbox").mkdir()
        (vault / ".obsidian").mkdir()
        (vault / "wiki" / "hot.md").write_text("Recent fact\n" * 1000, encoding="utf-8")
        (vault / "wiki" / "tasks.md").write_text(
            "- [ ] Global task\n- [x] Closed task\n", encoding="utf-8"
        )
        (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
            "- [ ] Project task\n", encoding="utf-8"
        )
        return vault

    def write_config(self, root: Path, vault: Path, **overrides: object) -> Path:
        path = root / "config.json"
        payload = {
            "vault": str(vault),
            "max_context_chars": 3000,
            "max_hot_chars": 1800,
            "auto_commit": False,
            "stop_wait_seconds": 20,
            **overrides,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def write_global_record(
        self,
        vault: Path,
        relative: str = "wiki/global/records/project-registry/agent-toolkit.md",
        **overrides: str,
    ) -> Path:
        values = {
            "id": "global.project_registry.agent_toolkit",
            "memory_class": "fact",
            "scope": "global",
            "owner": "david",
            "category": "project_registry",
            "statement": "Agent Toolkit is David's cross-agent plugin workspace.",
            "status": "verified",
            "evidence_type": "environment_verified",
            "confidence": "high",
            "stability": "review_periodically",
            "sensitivity": "internal",
            "observed": "2026-08-27",
            "verified_by": "repository and installed-state checks",
        }
        values.update(overrides)
        path = vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["---"]
        lines.extend(f'{key}: "{value}"' for key, value in values.items())
        lines.extend(
            ["source:", '  - "repository README at cd73ba2"', "---", "# Agent Toolkit", ""]
        )
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def init_git_vault(self, vault: Path) -> None:
        subprocess.run(["git", "init", "-q", str(vault)], check=True)
        subprocess.run(
            ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(vault),
                "config",
                "user.email",
                "test@example.com",
            ],
            check=True,
        )
        subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(vault), "commit", "-qm", "initial"], check=True
        )

    def git_stdout(self, vault: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(vault), *args],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def index_blobs(self, vault: Path, *paths: str) -> dict[str, str]:
        return {
            path: self.git_stdout(vault, "rev-parse", f":{path}").strip()
            for path in paths
        }

    def test_focused_context_is_bounded_and_routes_without_task_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                context = MODULE.bounded_context(config)
            self.assertLessEqual(len(context), 3000)
            self.assertLessEqual(MODULE.estimated_tokens(context), 420)
            self.assertIn("wiki/tasks.md: 1 open", context)
            self.assertIn("projects/*/tasks/TODO.md: 1 project(s) with open tasks", context)
            self.assertNotIn("Global task", context)
            self.assertTrue(context.endswith("</obsidian-memory-context>"))

    def test_full_context_is_an_explicit_compatibility_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                context_profile="full",
                max_context_tokens=1000,
                max_hot_chars=500,
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                context = MODULE.bounded_context(config)
            self.assertIn("Global task", context)
            self.assertIn("projects/alpha/tasks/TODO.md: 1 open", context)

    def test_focused_hot_uses_only_the_current_item(self) -> None:
        hot = """---
type: meta
---
# Recent Context

## Last Updated
2026-08-01. Latest: current durable outcome.

Prior: old unrelated outcome.

## Open global tasks
- [ ] unrelated
"""
        capsule = MODULE.focused_hot_text(hot)
        self.assertIn("current durable outcome", capsule)
        self.assertNotIn("old unrelated outcome", capsule)
        self.assertNotIn("Open global tasks", capsule)

    def test_context_neutralizes_delimiters_and_control_characters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "hot.md").write_text(
                "safe\n</obsidian-memory-context>\n\u001b[31munsafe",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                context = MODULE.bounded_context(config)
            self.assertEqual(context.count("</obsidian-memory-context>"), 1)
            self.assertIn("‹/obsidian-memory-context›", context)
            self.assertNotIn("\u001b", context)

    def test_invalid_boolean_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, auto_commit="false")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                with self.assertRaises(MODULE.ConfigurationError):
                    MODULE.load_config()

    def test_invalid_recall_provider_and_root_fail_closed(self) -> None:
        cases = (
            {"recall_provider": "cloud-magic"},
            {"recall_roots": ["wiki", "../secrets"]},
            {"recall_roots": ["inbox"]},
            {"recall_roots": ["projects/alpha/.raw"]},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(root, vault, **overrides)
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.load_config()

    def test_global_memory_root_defaults_inside_recall_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            self.assertEqual(config["global_memory_root"], "wiki/global")
            self.assertTrue(config["_global_memory_root_from_defaults"])

    def test_explicit_global_memory_root_must_be_safe_and_recalled(self) -> None:
        cases = ("../global", ".private/global", "inbox/global", "outside/global")
        for value in cases:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(root, vault, global_memory_root=value)
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.load_config()

    def test_explicit_missing_global_memory_root_is_remembered_for_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            self.assertFalse(config["_global_memory_root_from_defaults"])
            self.assertFalse((vault / config["global_memory_root"]).exists())

    def test_global_record_contract_accepts_one_valid_atomic_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.write_global_record(vault)
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        global_codes = [
            item["code"] for item in report["findings"] if item["code"].startswith("global-")
        ]
        self.assertEqual(global_codes, [])

    def test_global_owner_config_replaces_the_hardcoded_owner(self) -> None:
        def owner_codes(owner: str, **config: object) -> list[str]:
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                self.write_global_record(vault, owner=owner)
                config_path = self.write_config(root, vault, global_memory_root="wiki/global", **config)
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                    loaded, _ = MODULE.load_config()
                    report = MODULE.audit_vault(loaded)
            return [i["code"] for i in report["findings"] if i["code"] == "global-invalid-owner"]

        self.assertEqual(owner_codes("david"), [])
        self.assertEqual(owner_codes("alice"), ["global-invalid-owner"])
        self.assertEqual(owner_codes("alice", global_owner="alice"), [])
        self.assertEqual(owner_codes("david", global_owner="alice"), ["global-invalid-owner"])
        self.assertEqual(MODULE.DEFAULTS["global_owner"], "david")

    def test_global_owner_config_must_be_a_trimmed_non_empty_string(self) -> None:
        for bad in ("", "  ", " alice", 7, ["alice"], "x" * 121):
            with self.subTest(owner=bad), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                config_path = self.write_config(root, self.make_vault(root), global_owner=bad)
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.load_config()

    def test_global_record_contract_reports_each_invalid_field_without_values(self) -> None:
        cases = {
            "id": ("not-global", "global-invalid-id"),
            "scope": ("project", "global-invalid-scope"),
            "owner": ("someone", "global-invalid-owner"),
            "category": ("project_state", "global-invalid-category"),
            "statement": ("", "global-missing-statement"),
            "evidence_type": ("model_summary", "global-invalid-evidence-type"),
            "stability": ("forever", "global-invalid-stability"),
            "sensitivity": ("secretish", "global-invalid-sensitivity"),
        }
        for field, (value, expected_code) in cases.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                self.write_global_record(vault, **{field: value})
                config_path = self.write_config(
                    root, vault, global_memory_root="wiki/global"
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)
                matches = [
                    item for item in report["findings"] if item["code"] == expected_code
                ]
                self.assertEqual(len(matches), 1)
                if value:
                    self.assertNotIn(
                        value, "\n".join(item["detail"] for item in matches)
                    )

    def test_global_record_contract_rejects_whitespace_padded_controlled_values(self) -> None:
        cases = {
            "id": (" global.project_registry.agent_toolkit ", "global-invalid-id"),
            "scope": (" global ", "global-invalid-scope"),
            "evidence_type": (" inferred ", "global-invalid-evidence-type"),
        }
        for field, (value, expected_code) in cases.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                overrides = {field: value}
                if field == "evidence_type":
                    overrides["status"] = "candidate"
                self.write_global_record(vault, **overrides)
                config_path = self.write_config(
                    root, vault, global_memory_root="wiki/global"
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)
                matches = [
                    item for item in report["findings"] if item["code"] == expected_code
                ]
                self.assertEqual(len(matches), 1)
                self.assertNotIn(value, "\n".join(item["detail"] for item in matches))

    def test_global_record_contract_counts_raw_statement_characters_at_the_boundary(self) -> None:
        cases = {
            "at-boundary": ("x" * 598 + "  ", []),
            "over-boundary": ("x" * 599 + "  ", ["global-statement-too-long"]),
        }
        for label, (statement, expected_codes) in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                self.write_global_record(vault, statement=statement)
                config_path = self.write_config(
                    root, vault, global_memory_root="wiki/global"
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)
                self.assertEqual(
                    [
                        item["code"]
                        for item in report["findings"]
                        if item["code"] == "global-statement-too-long"
                    ],
                    expected_codes,
                )

    def test_global_record_contract_reports_duplicate_ids_on_each_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            first = self.write_global_record(vault)
            second = self.write_global_record(
                vault, "wiki/global/records/project-registry/second-toolkit.md"
            )
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        duplicate_paths = {
            item["path"]
            for item in report["findings"]
            if item["code"] == "global-duplicate-id"
        }
        self.assertEqual(
            duplicate_paths,
            {
                first.relative_to(vault).as_posix(),
                second.relative_to(vault).as_posix(),
            },
        )

    def test_global_record_contract_does_not_normalize_padded_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            padded_id = " global.project_registry.agent_toolkit "
            first = self.write_global_record(vault, id=padded_id)
            second = self.write_global_record(
                vault,
                "wiki/global/records/project-registry/second-toolkit.md",
                id=padded_id,
            )
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        invalid_paths = {
            item["path"]
            for item in report["findings"]
            if item["code"] == "global-invalid-id"
        }
        self.assertEqual(
            invalid_paths,
            {
                first.relative_to(vault).as_posix(),
                second.relative_to(vault).as_posix(),
            },
        )
        self.assertNotIn(
            "global-duplicate-id", [item["code"] for item in report["findings"]]
        )

    def test_global_record_contract_rejects_misplaced_global_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            misplaced = self.write_global_record(vault, "wiki/misplaced.md")
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertIn(
            (misplaced.relative_to(vault).as_posix(), "global-misplaced-record"),
            {(item["path"], item["code"]) for item in report["findings"]},
        )

    def test_global_record_contract_exempts_the_routing_readme(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.write_global_record(vault, "wiki/global/README.md")
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(
            [item["code"] for item in report["findings"] if item["code"].startswith("global-")],
            [],
        )

    def test_global_namespace_audit_rejects_every_non_record_markdown_sibling(
        self,
    ) -> None:
        """Catches body-only biography or project state evading global audit."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            siblings = {
                "wiki/global/biography.md": "GLOBAL-BIOGRAPHY-SENTINEL",
                "wiki/global/profile.md": "GLOBAL-PROFILE-SENTINEL",
                "wiki/global/project-state/alpha.md": "GLOBAL-PROJECT-SENTINEL",
            }
            for relative, body in siblings.items():
                path = vault / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            readme = vault / "wiki" / "global" / "README.md"
            readme.write_text("GLOBAL-ROUTER-SENTINEL\n", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        global_locations = [
            (item["path"], item["code"], item.get("field"), item["detail"])
            for item in report["findings"]
            if item["code"] == "global-invalid-location"
        ]
        self.assertEqual(
            global_locations,
            [
                (
                    relative,
                    "global-invalid-location",
                    None,
                    "global Markdown must be the routing README or a governed record",
                )
                for relative in sorted(siblings)
            ],
        )
        encoded = json.dumps(report)
        for secret in (*siblings.values(), "GLOBAL-ROUTER-SENTINEL"):
            self.assertNotIn(secret, encoded)

    def test_global_record_contract_rejects_missing_or_invalid_record_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            record = self.write_global_record(vault, id="project.registry.agent_toolkit")
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertIn(
            (record.relative_to(vault).as_posix(), "global-invalid-id"),
            {(item["path"], item["code"]) for item in report["findings"]},
        )

    def test_global_record_contract_requires_category_to_match_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.write_global_record(
                vault,
                id="global.preference.agent_toolkit",
                category="project_registry",
            )
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(
            [
                item["code"]
                for item in report["findings"]
                if item["code"] == "global-invalid-category"
            ],
            ["global-invalid-category"],
        )

    def test_global_record_contract_rejects_unconfirmed_current_evidence(self) -> None:
        for evidence_type in ("assistant_recommended", "inferred"):
            for status in ("verified", "accepted", "active"):
                with self.subTest(evidence_type=evidence_type, status=status), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    vault = self.make_vault(root)
                    self.write_global_record(
                        vault, evidence_type=evidence_type, status=status
                    )
                    config_path = self.write_config(
                        root, vault, global_memory_root="wiki/global"
                    )
                    with mock.patch.dict(
                        os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                    ):
                        config, _ = MODULE.load_config()
                        report = MODULE.audit_vault(config)
                    matches = [
                        item
                        for item in report["findings"]
                        if item["code"] == "global-unconfirmed-current"
                    ]
                    self.assertEqual(len(matches), 1)
                    self.assertNotIn(evidence_type, json.dumps(matches))
                    self.assertNotIn(status, json.dumps(matches))

    def test_global_record_contract_requires_valid_until_for_time_sensitive_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.write_global_record(vault, stability="time_sensitive")
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(
            [item["code"] for item in report["findings"] if item["code"] == "global-missing-valid-until"],
            ["global-missing-valid-until"],
        )

    def test_global_schema_independently_enforces_every_controlled_field_shape(
        self,
    ) -> None:
        """Catches ignored generic classes bypassing exact global vocabularies."""
        base: dict[str, object] = {
            "id": "global.project_registry.agent_toolkit",
            "memory_class": "fact",
            "scope": "global",
            "owner": "david",
            "category": "project_registry",
            "statement": "Agent Toolkit is the cross-agent workspace.",
            "status": "verified",
            "evidence_type": "environment_verified",
            "source": ["repository"],
            "verified_by": "repository checks",
            "confidence": "high",
            "stability": "review_periodically",
            "sensitivity": "internal",
            "observed": "2026-08-27",
        }
        fields = (
            ("id", "global.project_registry.agent_toolkit", "LEAKME-ID", "global-invalid-id", "global-invalid-id"),
            ("memory_class", "fact", "LEAKME-CLASS", "global-invalid-memory-class", "global-missing-memory-class"),
            ("scope", "global", "LEAKME-SCOPE", "global-invalid-scope", "global-invalid-scope"),
            ("owner", "david", "LEAKME-OWNER", "global-invalid-owner", "global-invalid-owner"),
            ("category", "project_registry", "LEAKME-CATEGORY", "global-invalid-category", "global-invalid-category"),
            ("status", "verified", "LEAKME-STATUS", "global-invalid-status", "global-missing-status"),
            ("evidence_type", "environment_verified", "LEAKME-EVIDENCE", "global-invalid-evidence-type", "global-invalid-evidence-type"),
            ("confidence", "high", "LEAKME-CONFIDENCE", "global-invalid-confidence", "global-missing-confidence"),
            ("stability", "review_periodically", "LEAKME-STABILITY", "global-invalid-stability", "global-invalid-stability"),
            ("sensitivity", "internal", "LEAKME-SENSITIVITY", "global-invalid-sensitivity", "global-invalid-sensitivity"),
            ("observed", "2026-08-27", "LEAKME-OBSERVED", "global-invalid-observed", "global-missing-observed"),
        )
        for field, valid, invalid, invalid_code, missing_code in fields:
            variants = (
                ("invalid", invalid, invalid_code),
                ("padded", f"{valid} ", invalid_code),
                ("list", [valid], invalid_code),
                ("missing", None, missing_code),
            )
            for shape, value, expected_code in variants:
                with self.subTest(field=field, shape=shape):
                    metadata = dict(base)
                    if value is None:
                        metadata.pop(field)
                    else:
                        metadata[field] = value
                    findings = MODULE.global_record_findings(
                        "wiki/global/records/project-registry/test.md", metadata
                    )
                    self.assertIn(expected_code, [item.code for item in findings])
                    self.assertNotIn(
                        "LEAKME-",
                        json.dumps([item.as_dict() for item in findings]),
                    )

    def test_global_schema_rejects_ignored_classes_and_invalid_generic_fields(
        self,
    ) -> None:
        """Catches task/episode early returns suppressing specialized findings."""
        for memory_class in ("task", "episode"):
            with self.subTest(memory_class=memory_class):
                findings = MODULE.global_record_findings(
                    "wiki/global/records/project-registry/ignored.md",
                    {
                        "id": "global.project_registry.ignored",
                        "memory_class": memory_class,
                        "scope": "global",
                        "owner": "david",
                        "category": "project_registry",
                        "statement": "Ignored class must not bypass the schema.",
                        "status": "LEAKME-STATUS",
                        "evidence_type": "environment_verified",
                        "source": ["repository"],
                        "confidence": "LEAKME-CONFIDENCE",
                        "stability": "durable",
                        "sensitivity": "internal",
                        "observed": "LEAKME-DATE",
                    },
                )
                self.assertTrue(
                    {
                        "global-invalid-memory-class",
                        "global-invalid-status",
                        "global-invalid-confidence",
                        "global-invalid-observed",
                    }.issubset({item.code for item in findings})
                )
                self.assertNotIn(
                    "LEAKME-",
                    json.dumps([item.as_dict() for item in findings]),
                )

    def test_global_schema_enforces_dates_order_and_evidence_status_matrix(self) -> None:
        """Catches invalid validity windows and unconfirmed current evidence."""
        base: dict[str, object] = {
            "id": "global.project_registry.matrix",
            "memory_class": "decision",
            "scope": "global",
            "owner": "david",
            "category": "project_registry",
            "statement": "Matrix case.",
            "status": "active",
            "evidence_type": "user_confirmed",
            "source": ["user"],
            "confidence": "medium",
            "stability": "durable",
            "sensitivity": "public",
            "observed": "2026-08-27",
            "valid_from": "2026-08-27",
            "valid_until": "2026-09-01",
        }
        date_cases = (
            ("valid_from", "LEAKME-FROM", "global-invalid-valid-from"),
            ("valid_from", "2026-08-27 ", "global-invalid-valid-from"),
            ("valid_from", ["2026-08-27"], "global-invalid-valid-from"),
            ("valid_until", "LEAKME-UNTIL", "global-invalid-valid-until"),
            ("valid_until", "2026-09-01 ", "global-invalid-valid-until"),
            ("valid_until", ["2026-09-01"], "global-invalid-valid-until"),
        )
        for field, value, expected in date_cases:
            with self.subTest(field=field, value=value):
                metadata = dict(base)
                metadata[field] = value
                findings = MODULE.global_record_findings(
                    "wiki/global/records/project-registry/matrix.md", metadata
                )
                self.assertIn(expected, [item.code for item in findings])
        reversed_dates = dict(base, valid_until="2026-08-26")
        self.assertIn(
            "global-invalid-validity-order",
            [
                item.code
                for item in MODULE.global_record_findings(
                    "wiki/global/records/project-registry/matrix.md",
                    reversed_dates,
                )
            ],
        )
        for evidence_type in ("assistant_recommended", "inferred"):
            for status in MODULE.CURRENT_STATUSES:
                with self.subTest(evidence_type=evidence_type, status=status):
                    metadata = dict(base, evidence_type=evidence_type, status=status)
                    self.assertIn(
                        "global-unconfirmed-current",
                        [
                            item.code
                            for item in MODULE.global_record_findings(
                                "wiki/global/records/project-registry/matrix.md",
                                metadata,
                            )
                        ],
                    )

    def test_global_record_contract_bounds_statement_length(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            statement = "x" * 601
            self.write_global_record(vault, statement=statement)
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        matches = [
            item for item in report["findings"] if item["code"] == "global-statement-too-long"
        ]
        self.assertEqual(len(matches), 1)
        self.assertNotIn(statement, json.dumps(matches))

    def test_global_record_contract_reports_only_explicit_missing_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            default_config = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(default_config)}
            ):
                config, _ = MODULE.load_config()
                default_report = MODULE.audit_vault(config)

            explicit_config = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(explicit_config)}
            ):
                config, _ = MODULE.load_config()
                explicit_report = MODULE.audit_vault(config)

        self.assertNotIn(
            "global-missing-root", [item["code"] for item in default_report["findings"]]
        )
        self.assertIn(
            "global-missing-root", [item["code"] for item in explicit_report["findings"]]
        )

    def test_global_record_contract_rejects_and_does_not_traverse_symlinked_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            outside = root / "private-global"
            outside.mkdir()
            (outside / "PRIVATE.md").write_text("PRIVATE BODY", encoding="utf-8")
            (vault / "wiki" / "global").symlink_to(outside, target_is_directory=True)
            config_path = self.write_config(root, vault, global_memory_root="wiki/global")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertIn(
            "global-symlink-root", [item["code"] for item in report["findings"]]
        )
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_invalid_qmd_scope_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                qmd_enabled=True,
                qmd_collections=["obsidian-wiki", "../secrets"],
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                with self.assertRaises(MODULE.ConfigurationError):
                    MODULE.load_config()

    def test_invalid_qmd_collection_root_fails_closed(self) -> None:
        for invalid_root in ("../outside", "."):
            with self.subTest(root=invalid_root), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(
                    root,
                    vault,
                    qmd_collection_roots={"obsidian-wiki": invalid_root},
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.load_config()

    def test_audit_projected_configuration_fields_are_bounded(self) -> None:
        """Catches configuration that can make audit roots or providers unbounded."""
        collection_names = [f"collection-{index}" for index in range(65)]
        collection_roots = {
            name: f"wiki/root-{index}"
            for index, name in enumerate(collection_names)
        }
        cases = (
            (
                {"recall_roots": [f"wiki/root-{index}" for index in range(65)]},
                "recall_roots",
            ),
            ({"recall_roots": ["wiki/" + "r" * 1000]}, "recall_roots"),
            (
                {
                    "qmd_collections": collection_names,
                    "qmd_collection_roots": collection_roots,
                },
                "qmd_collections",
            ),
            (
                {
                    "qmd_collections": ["c" * 121],
                    "qmd_collection_roots": {"c" * 121: "wiki"},
                },
                "qmd_collections",
            ),
            (
                {
                    "qmd_collections": ["collection-0"],
                    "qmd_collection_roots": collection_roots,
                },
                "qmd_collection_roots",
            ),
            (
                {
                    "qmd_collections": ["collection-0"],
                    "qmd_collection_roots": {
                        "collection-0": "wiki/" + "r" * 1000
                    },
                },
                "qmd_collection_roots",
            ),
        )
        for overrides, field in cases:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(root, vault, **overrides)
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    with self.assertRaises(MODULE.ConfigurationError) as raised:
                        MODULE.load_config()
                self.assertIn(field, str(raised.exception))

    def test_recall_payload_is_the_cli_contract_without_printing(self) -> None:
        """Catches any drift between the reusable payload and complete CLI JSON."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            note = vault / "projects" / "alpha" / "decision.md"
            note.write_text(
                "---\nstatus: accepted\nmemory_class: decision\n---\n"
                "# Canonical provider\nMarkdown remains canonical.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    payload = MODULE.recall_payload(
                        config,
                        "Markdown remains canonical",
                        "fast",
                        3,
                        provider="native",
                        scope="projects/alpha",
                    )
                with contextlib.redirect_stdout(io.StringIO()) as cli_stdout:
                    exit_status = MODULE.recall(
                        "Markdown remains canonical",
                        "fast",
                        3,
                        provider="native",
                        scope="projects/alpha",
                    )
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(exit_status, 0)
            self.assertEqual(json.loads(cli_stdout.getvalue()), payload)

    def test_compaction_excludes_sensitive_results_for_every_provider(self) -> None:
        """Catches native/QMD drift at the final shared recall boundary."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            public = self.write_global_record(
                vault,
                "wiki/global/records/project-registry/public.md",
                id="global.project_registry.public",
                sensitivity="public",
            )
            internal = self.write_global_record(
                vault,
                "wiki/global/records/project-registry/internal.md",
                id="global.project_registry.internal",
                sensitivity="internal",
            )
            private = self.write_global_record(
                vault,
                "wiki/global/records/privacy/private.md",
                id="global.privacy.private",
                category="privacy",
                sensitivity="private",
            )
            restricted = self.write_global_record(
                vault,
                "wiki/global/records/privacy/restricted.md",
                id="global.privacy.restricted",
                category="privacy",
                sensitivity="restricted",
            )
            config_path = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            rows = [
                {"path": str(path.relative_to(vault)), "snippet": path.stem}
                for path in (public, internal, private, restricted)
            ]
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            for provider in ("native", "qmd"):
                with self.subTest(provider=provider):
                    counts: dict[str, int] = {}
                    compact, _ = MODULE.compact_recall_results(
                        config,
                        rows,
                        limit=5,
                        max_tokens=900,
                        include_stale=False,
                        provider=provider,
                        filter_counts=counts,
                    )
                    self.assertEqual(
                        [item["path"] for item in compact],
                        [
                            str(public.relative_to(vault)),
                            str(internal.relative_to(vault)),
                        ],
                    )
                    self.assertEqual(counts, {"sensitive": 2})

    def test_global_recall_fails_closed_on_malformed_frontmatter_for_every_provider(
        self,
    ) -> None:
        """Catches malformed governed metadata entering ordinary or explicit L1."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            cases = {
                "quoted-padding": lambda text: text.replace(
                    'sensitivity: "internal"', 'sensitivity: "private "'
                ),
                "list": lambda text: text.replace(
                    'sensitivity: "internal"', 'sensitivity:\n  - "private"'
                ),
                "duplicate": lambda text: text.replace(
                    'sensitivity: "internal"',
                    'sensitivity: "internal"\nsensitivity: "public"',
                ),
                "missing": lambda text: text.replace('sensitivity: "internal"\n', ""),
                "incomplete": lambda text: text.replace("\n---\n# Agent Toolkit", "\n# Agent Toolkit"),
                "oversized": lambda text: text.replace(
                    'verified_by: "repository and installed-state checks"',
                    f'verified_by: "{"x" * 12_100}"',
                ),
            }
            paths: dict[str, Path] = {}
            for name, mutate in cases.items():
                path = self.write_global_record(
                    vault,
                    f"wiki/global/records/privacy/{name}.md",
                    id=f"global.privacy.{name}",
                    category="privacy",
                    statement=f"MALFORMED-SENTINEL-{name}",
                )
                path.write_text(mutate(path.read_text(encoding="utf-8")), encoding="utf-8")
                paths[name] = path

            config_path = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            for name, path in paths.items():
                relative = path.relative_to(vault).as_posix()
                provider_rows = {
                    "native": [{"path": relative, "snippet": f"MALFORMED-SENTINEL-{name}"}],
                    "qmd": [
                        {
                            "file": f"qmd://obsidian-wiki/{relative.removeprefix('wiki/')}",
                            "snippet": f"MALFORMED-SENTINEL-{name}",
                        }
                    ],
                }
                for provider, rows in provider_rows.items():
                    for include_sensitive in (False, True):
                        with self.subTest(
                            shape=name,
                            provider=provider,
                            include_sensitive=include_sensitive,
                        ):
                            compact, _ = MODULE.compact_recall_results(
                                config,
                                rows,
                                limit=5,
                                max_tokens=900,
                                include_stale=False,
                                include_sensitive=include_sensitive,
                                scope=(
                                    "wiki/global/records/privacy"
                                    if include_sensitive
                                    else None
                                ),
                                provider=provider,
                            )
                            serialized = json.dumps(compact)
                            self.assertEqual(compact, [])
                            self.assertNotIn(relative, serialized)
                            self.assertNotIn("MALFORMED-SENTINEL", serialized)

    def test_global_recall_fails_closed_when_frontmatter_cannot_be_read(self) -> None:
        """Catches a metadata read error being treated as public metadata."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            path = self.write_global_record(
                vault,
                "wiki/global/records/privacy/unreadable.md",
                id="global.privacy.unreadable",
                category="privacy",
                statement="UNREADABLE-SENTINEL",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            with mock.patch.object(Path, "open", side_effect=OSError("denied")):
                compact, _ = MODULE.compact_recall_results(
                    config,
                    [
                        {
                            "path": path.relative_to(vault).as_posix(),
                            "snippet": "UNREADABLE-SENTINEL",
                        }
                    ],
                    limit=5,
                    max_tokens=900,
                    include_stale=False,
                )
            serialized = json.dumps(compact)
            self.assertEqual(compact, [])
            self.assertNotIn("unreadable.md", serialized)
            self.assertNotIn("UNREADABLE-SENTINEL", serialized)

    def test_auto_fallback_rechecks_malformed_global_results(self) -> None:
        """Catches provider fallback bypassing the final global-record classifier."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            malformed = self.write_global_record(
                vault,
                "wiki/global/records/privacy/malformed-auto.md",
                id="global.privacy.malformed_auto",
                category="privacy",
                sensitivity="private ",
                statement="AUTO-MALFORMED-SENTINEL",
            )
            safe = vault / "wiki" / "safe-auto.md"
            safe.write_text("# Safe\nAUTO-MALFORMED-SENTINEL safe route\n", encoding="utf-8")
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            malformed_relative = malformed.relative_to(vault).as_posix()
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": "qmd://obsidian-wiki/global/records/privacy/malformed-auto.md",
                            "snippet": "AUTO-MALFORMED-SENTINEL",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "AUTO-MALFORMED-SENTINEL",
                    "semantic",
                    5,
                )
            serialized = json.dumps(payload["results"])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(
                [item["path"] for item in payload["results"]], ["wiki/safe-auto.md"]
            )
            self.assertNotIn(malformed_relative, serialized)

    def test_supersession_checks_every_global_record_hop_before_redirecting(self) -> None:
        """Catches malformed terminal and intermediate successors leaking through L1."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            old = self.write_global_record(
                vault,
                "wiki/global/records/privacy/old.md",
                id="global.privacy.old",
                category="privacy",
                status="superseded",
                superseded_by="wiki/global/records/privacy/malformed-middle.md",
            )
            middle = self.write_global_record(
                vault,
                "wiki/global/records/privacy/malformed-middle.md",
                id="global.privacy.malformed_middle",
                category="privacy",
                status="superseded",
                superseded_by="wiki/global/records/privacy/final.md",
                sensitivity="private ",
                statement="MALFORMED-MIDDLE-SENTINEL",
            )
            final = self.write_global_record(
                vault,
                "wiki/global/records/privacy/final.md",
                id="global.privacy.final",
                category="privacy",
                statement="FINAL-SUCCESSOR-SENTINEL",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            native_row = {"path": old.relative_to(vault).as_posix(), "snippet": "old"}
            qmd_row = {
                "file": "qmd://obsidian-wiki/global/records/privacy/old.md",
                "snippet": "old",
            }
            for provider, row in (("native", native_row), ("qmd", qmd_row)):
                with self.subTest(provider=provider):
                    compact, filtered = MODULE.compact_recall_results(
                        config,
                        [row],
                        limit=5,
                        max_tokens=900,
                        include_stale=False,
                        provider=provider,
                    )
                    serialized = json.dumps(compact)
                    self.assertEqual(compact, [])
                    self.assertEqual(filtered, 1)
                    for forbidden in (
                        middle.relative_to(vault).as_posix(),
                        final.relative_to(vault).as_posix(),
                        "MALFORMED-MIDDLE-SENTINEL",
                        "FINAL-SUCCESSOR-SENTINEL",
                    ):
                        self.assertNotIn(forbidden, serialized)

    def test_global_supersession_rejects_cross_namespace_for_every_metadata_shape(
        self,
    ) -> None:
        """Catches native/QMD redirects leaving governed records under any metadata."""
        shapes = {
            "valid-public": 'sensitivity: "public"',
            "padded": 'sensitivity: "private "',
            "list": 'sensitivity:\n  - "private"',
            "duplicate": 'sensitivity: "private"\nsensitivity: "public"',
            "incomplete": 'sensitivity: "private"',
            "oversized": 'sensitivity: "private"\npadding: "' + ("x" * 12_100) + '"',
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            sources: list[Path] = []
            successors: list[Path] = []
            sentinels: list[str] = []
            for index, (shape, sensitivity) in enumerate(shapes.items()):
                successor_relative = f"wiki/private-zone/target-{index}.md"
                source = self.write_global_record(
                    vault,
                    f"wiki/global/records/privacy/source-{index}.md",
                    id=f"global.privacy.source_{index}",
                    category="privacy",
                    status="superseded",
                    superseded_by=successor_relative,
                )
                successor = vault / successor_relative
                successor.parent.mkdir(parents=True, exist_ok=True)
                sentinel = f"CROSS-NAMESPACE-SECRET-{shape}"
                closing = "" if shape == "incomplete" else "---\n"
                successor.write_text(
                    "---\n"
                    "memory_class: fact\n"
                    "status: accepted\n"
                    "source: user-confirmed fixture\n"
                    "verified_by: test evidence\n"
                    f"{sensitivity}\n"
                    f"{closing}# Hidden\n{sentinel}\n",
                    encoding="utf-8",
                )
                sources.append(source)
                successors.append(successor)
                sentinels.append(sentinel)

            config_path = self.write_config(
                root,
                vault,
                global_memory_root="wiki/global",
                qmd_enabled=True,
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            for source, successor, sentinel in zip(sources, successors, sentinels):
                source_relative = source.relative_to(vault).as_posix()
                rows = {
                    "native": {"path": source_relative, "snippet": "old"},
                    "qmd": {
                        "file": "qmd://obsidian-wiki/"
                        + source_relative.removeprefix("wiki/"),
                        "snippet": "old",
                    },
                }
                for provider, row in rows.items():
                    with self.subTest(source=source.name, provider=provider):
                        compact, filtered = MODULE.compact_recall_results(
                            config,
                            [row],
                            limit=5,
                            max_tokens=900,
                            include_stale=False,
                            provider=provider,
                        )
                        encoded = json.dumps(compact)
                        self.assertEqual(compact, [])
                        self.assertEqual(filtered, 1)
                        self.assertNotIn(
                            successor.relative_to(vault).as_posix(), encoded
                        )
                        self.assertNotIn(sentinel, encoded)

            report = MODULE.audit_vault(config)
            cross_namespace = [
                finding
                for finding in report["findings"]
                if finding["code"] == "supersession-cross-namespace"
            ]
            self.assertEqual(len(cross_namespace), len(shapes))
            encoded_findings = json.dumps(cross_namespace)
            for successor, sentinel in zip(successors, sentinels):
                self.assertNotIn(successor.relative_to(vault).as_posix(), encoded_findings)
                self.assertNotIn(sentinel, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)

    def test_global_supersession_rechecks_cross_namespace_during_auto_fallback(
        self,
    ) -> None:
        """Catches QMD rejection followed by a leaking native redirect."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            successor = vault / "wiki" / "private-zone" / "target.md"
            successor.parent.mkdir(parents=True)
            successor.write_text(
                "---\nstatus: accepted\nsensitivity: \"private \"\n---\n"
                "AUTO-CROSS-NAMESPACE-SECRET\n",
                encoding="utf-8",
            )
            source = self.write_global_record(
                vault,
                "wiki/global/records/privacy/auto-source.md",
                id="global.privacy.auto_source",
                category="privacy",
                status="superseded",
                superseded_by="wiki/private-zone/target.md",
            )
            safe = self.write_global_record(
                vault,
                "wiki/global/records/privacy/auto-safe.md",
                id="global.privacy.auto_safe",
                category="privacy",
            )
            malformed_qmd = self.write_global_record(
                vault,
                "wiki/global/records/privacy/auto-qmd-malformed.md",
                id="global.privacy.auto_qmd_malformed",
                category="privacy",
                sensitivity="private ",
            )
            source_relative = source.relative_to(vault).as_posix()
            config_path = self.write_config(
                root,
                vault,
                global_memory_root="wiki/global",
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": "qmd://obsidian-wiki/global/records/privacy/auto-qmd-malformed.md",
                            "snippet": "Agent Toolkit",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "Agent Toolkit",
                    "semantic",
                    5,
                )

            encoded = json.dumps(payload["results"])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(
                [item["path"] for item in payload["results"]],
                [safe.relative_to(vault).as_posix()],
            )
            self.assertNotIn(source_relative, encoded)
            self.assertNotIn(malformed_qmd.relative_to(vault).as_posix(), encoded)
            self.assertNotIn("wiki/private-zone/target.md", encoded)
            self.assertNotIn("AUTO-CROSS-NAMESPACE-SECRET", encoded)

    def test_global_supersession_rejects_non_global_intermediate_hop(self) -> None:
        """Catches a valid governed intermediate record redirecting outside records."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            old = self.write_global_record(
                vault,
                "wiki/global/records/privacy/old-cross-hop.md",
                id="global.privacy.old_cross_hop",
                category="privacy",
                status="superseded",
                superseded_by="wiki/global/records/privacy/middle-cross-hop.md",
            )
            self.write_global_record(
                vault,
                "wiki/global/records/privacy/middle-cross-hop.md",
                id="global.privacy.middle_cross_hop",
                category="privacy",
                status="superseded",
                superseded_by="wiki/private-zone/final.md",
            )
            final = vault / "wiki" / "private-zone" / "final.md"
            final.parent.mkdir(parents=True)
            final.write_text(
                "---\nstatus: accepted\nsensitivity:\n  - private\n---\n"
                "INTERMEDIATE-CROSS-NAMESPACE-SECRET\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, qmd_enabled=True)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            source_relative = old.relative_to(vault).as_posix()
            for provider, row in (
                ("native", {"path": source_relative, "snippet": "old"}),
                (
                    "qmd",
                    {
                        "file": "qmd://obsidian-wiki/"
                        + source_relative.removeprefix("wiki/"),
                        "snippet": "old",
                    },
                ),
            ):
                with self.subTest(provider=provider):
                    compact, filtered = MODULE.compact_recall_results(
                        config,
                        [row],
                        limit=5,
                        max_tokens=900,
                        include_stale=False,
                        provider=provider,
                    )
                    encoded = json.dumps(compact)
                    self.assertEqual(compact, [])
                    self.assertEqual(filtered, 1)
                    self.assertNotIn("wiki/private-zone/final.md", encoded)
                    self.assertNotIn("INTERMEDIATE-CROSS-NAMESPACE-SECRET", encoded)

    def test_non_global_successor_sensitivity_is_bounded_exact_and_gated(self) -> None:
        """Catches the permissive generic successor parser dropping unsafe shapes."""
        malformed = {
            "padded": 'sensitivity: "private "',
            "list": "sensitivity:\n  - private",
            "inline-list": "sensitivity: [private]",
            "duplicate": "sensitivity: private\nsensitivity: public",
            "incomplete": "sensitivity: private",
            "oversized": "sensitivity: private\npadding: " + ("x" * 12_100),
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            route = vault / "wiki" / "private-zone"
            route.mkdir()
            for index, (shape, sensitivity) in enumerate(malformed.items()):
                source = route / f"old-{index}.md"
                target = route / f"target-{index}.md"
                source.write_text(
                    "---\nstatus: superseded\n"
                    f"superseded_by: wiki/private-zone/{target.name}\n---\n",
                    encoding="utf-8",
                )
                closing = "" if shape == "incomplete" else "---\n"
                sentinel = f"GENERIC-PRIVATE-SECRET-{shape}"
                target.write_text(
                    "---\nstatus: accepted\n"
                    f"{sensitivity}\n{closing}{sentinel}\n",
                    encoding="utf-8",
                )
                compact, filtered = MODULE.compact_recall_results(
                    config,
                    [{"path": source.relative_to(vault).as_posix(), "snippet": "old"}],
                    limit=5,
                    max_tokens=900,
                    include_stale=False,
                    provider="native",
                )
                with self.subTest(shape=shape):
                    encoded = json.dumps(compact)
                    self.assertEqual(compact, [])
                    self.assertEqual(filtered, 1)
                    self.assertNotIn(target.relative_to(vault).as_posix(), encoded)
                    self.assertNotIn(sentinel, encoded)

            source = route / "exact-old.md"
            target = route / "exact-private.md"
            source.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: wiki/private-zone/exact-private.md\n---\n",
                encoding="utf-8",
            )
            target.write_text(
                "---\nstatus: accepted\nsensitivity: private\n---\n"
                "EXACT-PRIVATE-SENTINEL\n",
                encoding="utf-8",
            )
            row = {"path": source.relative_to(vault).as_posix(), "snippet": "old"}
            counts: dict[str, int] = {}
            hidden, _ = MODULE.compact_recall_results(
                config,
                [row],
                limit=5,
                max_tokens=900,
                include_stale=False,
                scope="wiki/private-zone",
                filter_counts=counts,
            )
            visible, _ = MODULE.compact_recall_results(
                config,
                [row],
                limit=5,
                max_tokens=900,
                include_stale=False,
                include_sensitive=True,
                scope="wiki/private-zone",
            )
            self.assertEqual(hidden, [])
            self.assertEqual(counts, {"sensitive": 1})
            self.assertEqual(
                [item["path"] for item in visible],
                [target.relative_to(vault).as_posix()],
            )
            self.assertIn("EXACT-PRIVATE-SENTINEL", visible[0]["snippet"])

    def test_qmd_global_alias_is_rejected_with_native_parity_and_safe_audit(
        self,
    ) -> None:
        """Catches QMD canonicalization erasing a global-looking alias origin."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            routes = vault / "wiki" / "routes"
            routes.mkdir()
            aliases = vault / "wiki" / "global" / "records" / "privacy"
            aliases.mkdir(parents=True)
            cases = {
                "public": "sensitivity: public",
                "inline-private": "sensitivity: [private]",
            }
            qmd_rows: list[dict[str, str]] = []
            native_rows: list[dict[str, str]] = []
            forbidden: list[str] = []
            for index, (shape, sensitivity) in enumerate(cases.items()):
                source = routes / f"source-{index}.md"
                middle = routes / f"middle-{index}.md"
                target = routes / f"target-{index}.md"
                alias = aliases / f"alias-{index}.md"
                source.write_text(
                    "---\nstatus: superseded\n"
                    f"superseded_by: wiki/routes/{middle.name}\n---\n"
                    f"ALIAS-ORIGIN-{shape}\n",
                    encoding="utf-8",
                )
                middle.write_text(
                    "---\nstatus: superseded\n"
                    f"superseded_by: wiki/routes/{target.name}\n---\n",
                    encoding="utf-8",
                )
                sentinel = f"GLOBAL-ALIAS-SECRET-{shape}"
                target.write_text(
                    "---\nstatus: accepted\n"
                    f"{sensitivity}\n---\n{sentinel}\n",
                    encoding="utf-8",
                )
                alias.symlink_to(Path("../../../routes") / source.name)
                alias_relative = alias.relative_to(vault).as_posix()
                qmd_rows.append(
                    {
                        "file": "qmd://obsidian-wiki/"
                        + alias_relative.removeprefix("wiki/"),
                        "snippet": f"ALIAS-ORIGIN-{shape}",
                    }
                )
                native_rows.append(
                    {"path": alias_relative, "snippet": f"ALIAS-ORIGIN-{shape}"}
                )
                forbidden.extend(
                    (
                        source.relative_to(vault).as_posix(),
                        middle.relative_to(vault).as_posix(),
                        target.relative_to(vault).as_posix(),
                        sentinel,
                    )
                )

            config_path = self.write_config(root, vault, qmd_enabled=True)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            for provider, rows in (("qmd", qmd_rows), ("native", native_rows)):
                with self.subTest(provider=provider):
                    compact, filtered = MODULE.compact_recall_results(
                        config,
                        rows,
                        limit=5,
                        max_tokens=900,
                        include_stale=False,
                        provider=provider,
                    )
                    encoded = json.dumps(compact)
                    self.assertEqual(compact, [])
                    self.assertEqual(filtered, 0)
                    for value in forbidden:
                        self.assertNotIn(value, encoded)

            for row in qmd_rows:
                self.assertIsNone(MODULE.resolve_qmd_uri(config, row["file"]))

            report = MODULE.audit_vault(config)
            alias_findings = [
                finding
                for finding in report["findings"]
                if finding["code"] == "global-symlink-alias"
            ]
            self.assertEqual(len(alias_findings), len(cases))
            encoded_findings = json.dumps(alias_findings)
            for value in forbidden:
                self.assertNotIn(value, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)
            self.assertNotIn("[private]", encoded_findings)

    def test_auto_fallback_remembers_a_rejected_global_alias_source(self) -> None:
        """Catches native fallback reopening the canonical source of a QMD alias."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            routes = vault / "wiki" / "routes"
            routes.mkdir()
            source = routes / "auto-source.md"
            target = routes / "auto-target.md"
            safe = vault / "wiki" / "auto-safe.md"
            source.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: wiki/routes/auto-target.md\n---\n"
                "AUTO GLOBAL ALIAS NEEDLE\n",
                encoding="utf-8",
            )
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                "AUTO-GLOBAL-ALIAS-SECRET\n",
                encoding="utf-8",
            )
            safe.write_text(
                "---\nstatus: accepted\n---\n"
                "AUTO GLOBAL ALIAS NEEDLE safe evidence\n",
                encoding="utf-8",
            )
            alias = vault / "wiki" / "global" / "records" / "privacy" / "auto.md"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(Path("../../../routes/auto-source.md"))
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": "qmd://obsidian-wiki/global/records/privacy/auto.md",
                            "snippet": "AUTO GLOBAL ALIAS NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "AUTO GLOBAL ALIAS NEEDLE",
                    "semantic",
                    5,
                )

            encoded = json.dumps(payload["results"])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(
                [item["path"] for item in payload["results"]],
                [safe.relative_to(vault).as_posix()],
            )
            for value in (
                alias.relative_to(vault).as_posix(),
                source.relative_to(vault).as_posix(),
                target.relative_to(vault).as_posix(),
                "AUTO-GLOBAL-ALIAS-SECRET",
            ):
                self.assertNotIn(value, encoded)

    def test_auto_fallback_taints_a_global_alias_target_in_another_collection(
        self,
    ) -> None:
        """Catches collection containment discarding a rejected global origin."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "projects" / "alpha" / "cross-collection.md"
            sentinel = "CROSS-COLLECTION-GLOBAL-ALIAS-SECRET"
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"CROSS COLLECTION GLOBAL ALIAS NEEDLE {sentinel}\n",
                encoding="utf-8",
            )
            alias = (
                vault
                / "wiki"
                / "global"
                / "records"
                / "privacy"
                / "cross-collection.md"
            )
            alias.parent.mkdir(parents=True)
            alias.symlink_to(Path("../../../../projects/alpha/cross-collection.md"))
            uri = "qmd://obsidian-wiki/global/records/privacy/cross-collection.md"
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "snippet": "CROSS COLLECTION GLOBAL ALIAS NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                resolved = MODULE.resolve_qmd_uri_detailed(config, uri)
                payload = MODULE.recall_payload(
                    config,
                    "CROSS COLLECTION GLOBAL ALIAS NEEDLE",
                    "semantic",
                    5,
                )
                report = MODULE.audit_vault(config)

            target_relative = target.relative_to(vault).as_posix()
            encoded_results = json.dumps(payload["results"])
            self.assertEqual(payload["results"], [])
            self.assertNotIn(target_relative, encoded_results)
            self.assertNotIn(sentinel, encoded_results)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(
                resolved.origin_relative,
                alias.relative_to(vault).as_posix(),
            )
            self.assertEqual(resolved.vault_relative, target_relative)
            self.assertTrue(resolved.global_origin)
            self.assertTrue(resolved.unsafe_alias)
            alias_findings = [
                finding
                for finding in report["findings"]
                if finding["code"] == "global-symlink-alias"
            ]
            self.assertEqual(len(alias_findings), 1)
            encoded_findings = json.dumps(alias_findings)
            self.assertNotIn(target_relative, encoded_findings)
            self.assertNotIn(sentinel, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)

    def test_auto_fallback_taints_a_normalized_global_alias_across_collections(
        self,
    ) -> None:
        """Catches normalization recovery discarding a symlink rejection."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "projects" / "alpha" / "normalized-target.md"
            sentinel = "NORMALIZED-CROSS-COLLECTION-ALIAS-SECRET"
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"NORMALIZED GLOBAL ALIAS NEEDLE {sentinel}\n",
                encoding="utf-8",
            )
            alias = (
                vault
                / "wiki"
                / "global"
                / "records"
                / "privacy"
                / "Cross_collection (alias).md"
            )
            alias.parent.mkdir(parents=True)
            alias.symlink_to(Path("../../../../projects/alpha/normalized-target.md"))
            uri = "qmd://obsidian-wiki/global/records/privacy/cross-collection-alias.md"
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "snippet": "NORMALIZED GLOBAL ALIAS NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                resolved = MODULE.resolve_qmd_uri_detailed(config, uri)
                payload = MODULE.recall_payload(
                    config,
                    "NORMALIZED GLOBAL ALIAS NEEDLE",
                    "semantic",
                    5,
                )
                report = MODULE.audit_vault(config)

            target_relative = "projects/alpha/normalized-target.md"
            encoded_results = json.dumps(payload["results"])
            self.assertEqual(payload["results"], [])
            self.assertNotIn(target_relative, encoded_results)
            self.assertNotIn(sentinel, encoded_results)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(
                resolved.origin_relative,
                "wiki/global/records/privacy/cross-collection-alias.md",
            )
            self.assertEqual(resolved.vault_relative, target_relative)
            self.assertTrue(resolved.global_origin)
            self.assertTrue(resolved.unsafe_alias)
            alias_findings = [
                finding
                for finding in report["findings"]
                if finding["code"] == "global-symlink-alias"
            ]
            self.assertEqual(len(alias_findings), 1)
            encoded_findings = json.dumps(alias_findings)
            self.assertNotIn(target_relative, encoded_findings)
            self.assertNotIn(sentinel, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)

    def test_auto_fallback_taints_a_normalized_global_symlink_directory(
        self,
    ) -> None:
        """Catches normalized traversal dropping a symlink-directory taint."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            project = vault / "projects" / "alpha"
            source = project / "directory-source.md"
            terminal = project / "directory-terminal.md"
            alternate = project / "directory-alternate.md"
            sentinel = "NORMALIZED-SYMLINK-DIRECTORY-SECRET"
            source.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: projects/alpha/directory-terminal.md\n---\n"
                "NORMALIZED DIRECTORY ALIAS NEEDLE source\n",
                encoding="utf-8",
            )
            alternate.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: projects/alpha/directory-terminal.md\n---\n"
                "NORMALIZED DIRECTORY ALIAS NEEDLE alternate\n",
                encoding="utf-8",
            )
            terminal.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"NORMALIZED DIRECTORY ALIAS NEEDLE {sentinel}\n",
                encoding="utf-8",
            )
            alias = vault / "wiki" / "global" / "records" / "Project_routes"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(Path("../../../projects/alpha"))
            uri = (
                "qmd://obsidian-wiki/global/records/project-routes/"
                "directory-source.md"
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "snippet": "NORMALIZED DIRECTORY ALIAS NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "NORMALIZED DIRECTORY ALIAS NEEDLE",
                    "semantic",
                    5,
                )
                report = MODULE.audit_vault(config)

            encoded_results = json.dumps(payload["results"])
            encoded_findings = json.dumps(report["findings"])
            self.assertEqual(payload["results"], [])
            self.assertIsNone(MODULE.resolve_qmd_uri(config, uri))
            for value in (
                source.relative_to(vault).as_posix(),
                terminal.relative_to(vault).as_posix(),
                alternate.relative_to(vault).as_posix(),
                sentinel,
            ):
                self.assertNotIn(value, encoded_results)
                self.assertNotIn(value, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)

    def test_auto_fallback_taints_every_ambiguous_normalized_global_alias(
        self,
    ) -> None:
        """Catches ambiguous normalized aliases discarding every target."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            aliases = vault / "wiki" / "global" / "records" / "privacy"
            aliases.mkdir(parents=True)
            targets: list[Path] = []
            sentinels: list[str] = []
            for index, alias_name in enumerate(
                ("Ambiguous_alias.md", "Ambiguous (alias).md")
            ):
                target = vault / "projects" / "alpha" / f"ambiguous-{index}.md"
                sentinel = f"AMBIGUOUS-NORMALIZED-ALIAS-SECRET-{index}"
                target.write_text(
                    "---\nstatus: accepted\nsensitivity: public\n---\n"
                    f"AMBIGUOUS NORMALIZED ALIAS NEEDLE {sentinel}\n",
                    encoding="utf-8",
                )
                alias = aliases / alias_name
                alias.symlink_to(
                    Path("../../../../projects/alpha") / target.name
                )
                targets.append(target)
                sentinels.append(sentinel)

            uri = (
                "qmd://obsidian-wiki/global/records/privacy/"
                "ambiguous-alias.md"
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "snippet": "AMBIGUOUS NORMALIZED ALIAS NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "AMBIGUOUS NORMALIZED ALIAS NEEDLE",
                    "semantic",
                    5,
                )
                report = MODULE.audit_vault(config)

            encoded_results = json.dumps(payload["results"])
            self.assertEqual(payload["results"], [])
            self.assertIsNone(MODULE.resolve_qmd_uri(config, uri))
            alias_findings = [
                finding
                for finding in report["findings"]
                if finding["code"] == "global-symlink-alias"
            ]
            self.assertEqual(len(alias_findings), 2)
            encoded_findings = json.dumps(alias_findings)
            for value in [
                *(target.relative_to(vault).as_posix() for target in targets),
                *sentinels,
            ]:
                self.assertNotIn(value, encoded_results)
                self.assertNotIn(value, encoded_findings)
            self.assertNotIn("sensitivity", encoded_findings)

    def test_exact_global_qmd_uri_rejects_a_normalized_alias_collision(
        self,
    ) -> None:
        """Catches exact-file resolution accepting an alias provider body."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            exact = self.write_global_record(vault)
            target = vault / "projects" / "alpha" / "exact-collision-source.md"
            sentinel = "EXACT-COLLISION-ALIAS-SECRET"
            title_sentinel = "EXACT-COLLISION-ALIAS-TITLE"
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"EXACT COLLISION ALIAS NEEDLE {sentinel}\n",
                encoding="utf-8",
            )
            alias = exact.with_name("Agent_toolkit.md")
            alias.symlink_to(
                Path("../../../../projects/alpha/exact-collision-source.md")
            )
            uri = (
                "qmd://obsidian-wiki/global/records/project-registry/"
                "agent-toolkit.md"
            )
            qmd_row = {
                "file": uri,
                "title": title_sentinel,
                "line": 5,
                "score": 1.0,
                "snippet": f"EXACT COLLISION ALIAS NEEDLE {sentinel}",
            }
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[qmd_row],
                ),
            ):
                config, _ = MODULE.load_config()
                payloads = {
                    provider: MODULE.recall_payload(
                        config,
                        "EXACT COLLISION ALIAS NEEDLE",
                        "semantic",
                        5,
                        provider=provider,
                    )
                    for provider in ("qmd", "auto")
                }

            target_relative = target.relative_to(vault).as_posix()
            exact_relative = exact.relative_to(vault).as_posix()
            for provider, payload in payloads.items():
                with self.subTest(provider=provider):
                    encoded = json.dumps(payload["results"])
                    self.assertEqual(payload["results"], [])
                    for value in (
                        exact_relative,
                        target_relative,
                        sentinel,
                        title_sentinel,
                    ):
                        self.assertNotIn(value, encoded)

    def test_auto_fast_fallback_taints_a_low_coverage_exact_global_collision(
        self,
    ) -> None:
        """Catches fast filtering discarding QMD collision evidence."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            exact = self.write_global_record(vault)
            target = vault / "projects" / "alpha" / "fast-collision-source.md"
            sentinel = "FAST-COLLISION-NATIVE-FALLBACK-SECRET"
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"FAST MODE COLLISION NEEDLE REOPENED {sentinel}\n",
                encoding="utf-8",
            )
            exact.with_name("Agent_toolkit.md").symlink_to(
                Path("../../../../projects/alpha/fast-collision-source.md")
            )
            uri = (
                "qmd://obsidian-wiki/global/records/project-registry/"
                "agent-toolkit.md"
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "title": "FAST",
                            "line": 5,
                            "score": 1.0,
                            "snippet": "FAST",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "FAST MODE COLLISION NEEDLE REOPENED",
                    "fast",
                    5,
                )

            encoded = json.dumps(payload["results"])
            self.assertEqual(payload["diagnostics"]["filtered_low_coverage"], 1)
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(payload["results"], [])
            for value in (
                exact.relative_to(vault).as_posix(),
                target.relative_to(vault).as_posix(),
                sentinel,
            ):
                self.assertNotIn(value, encoded)

    def test_native_supersession_cannot_redirect_through_a_tainted_path(
        self,
    ) -> None:
        """Catches candidate-only blocking that misses successor hops."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            routes = vault / "wiki" / "routes"
            routes.mkdir()
            alternate = routes / "alternate-old.md"
            middle = routes / "alternate-middle.md"
            target = routes / "blocked-terminal.md"
            alternate.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: wiki/routes/alternate-middle.md\n---\n"
                "TAINTED REDIRECT NEEDLE alternate route\n",
                encoding="utf-8",
            )
            middle.write_text(
                "---\nstatus: superseded\n"
                "superseded_by: wiki/routes/blocked-terminal.md\n---\n",
                encoding="utf-8",
            )
            sentinel = "TAINTED-REDIRECT-TERMINAL-SECRET"
            target.write_text(
                "---\nstatus: accepted\nsensitivity: public\n---\n"
                f"TAINTED REDIRECT NEEDLE {sentinel}\n",
                encoding="utf-8",
            )
            alias = vault / "wiki" / "global" / "records" / "privacy" / "blocked.md"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(Path("../../../routes/blocked-terminal.md"))
            uri = "qmd://obsidian-wiki/global/records/privacy/blocked.md"
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": uri,
                            "snippet": "TAINTED REDIRECT NEEDLE",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "TAINTED REDIRECT NEEDLE",
                    "semantic",
                    5,
                )
                direct_results = []
                alternate_row = {
                    "path": alternate.relative_to(vault).as_posix(),
                    "snippet": "TAINTED REDIRECT NEEDLE alternate route",
                }
                for blocked in (middle, target):
                    compact, _filtered = MODULE.compact_recall_results(
                        config,
                        [alternate_row],
                        limit=5,
                        max_tokens=900,
                        include_stale=False,
                        provider="native",
                        blocked_paths={blocked.relative_to(vault).as_posix()},
                    )
                    direct_results.append(compact)

            target_relative = target.relative_to(vault).as_posix()
            encoded_payload = json.dumps(payload["results"])
            self.assertEqual(payload["results"], [])
            self.assertEqual(direct_results, [[], []])
            self.assertNotIn(target_relative, encoded_payload)
            self.assertNotIn(sentinel, encoded_payload)
            self.assertNotIn("sensitivity", encoded_payload)

    def test_load_config_rejects_active_or_explicit_qmd_roots_outside_recall(
        self,
    ) -> None:
        """Catches an audit-invalid QMD mapping becoming live provider authority."""
        cases = (
            {
                "qmd_enabled": True,
                "qmd_collections": ["outside"],
                "qmd_collection_roots": {"outside": "outside"},
            },
            {
                "qmd_enabled": False,
                "qmd_collections": [],
                "qmd_collection_roots": {"outside": "outside"},
            },
        )
        for overrides in cases:
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                (vault / "outside").mkdir()
                config_path = self.write_config(
                    root,
                    vault,
                    recall_roots=["wiki"],
                    **overrides,
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    with self.assertRaisesRegex(
                        MODULE.ConfigurationError,
                        "qmd_collection_roots.*outside configured recall_roots",
                    ):
                        MODULE.load_config()

    def test_qmd_compaction_rejects_resolved_paths_outside_recall_roots(self) -> None:
        """Catches final compaction trusting an inconsistent provider mapping."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            outside = vault / "outside" / "hidden.md"
            outside.parent.mkdir()
            outside.write_text("QMD-OUTSIDE-SENTINEL\n", encoding="utf-8")
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            config["qmd_collections"] = ["outside"]
            config["qmd_collection_roots"] = {"outside": "outside"}
            uri = "qmd://outside/hidden.md"

            self.assertEqual(
                MODULE.resolve_qmd_uri(config, uri),
                (outside.resolve(), "outside/hidden.md"),
            )
            compact, _ = MODULE.compact_recall_results(
                config,
                [{"file": uri, "snippet": "QMD-OUTSIDE-SENTINEL"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
                provider="qmd",
            )
            serialized = json.dumps(compact)
            self.assertEqual(compact, [])
            self.assertNotIn("outside/hidden.md", serialized)
            self.assertNotIn("QMD-OUTSIDE-SENTINEL", serialized)

    def test_global_namespace_recall_returns_only_governed_records(self) -> None:
        """Catches global README, profile, and project-state siblings entering L1."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            valid = self.write_global_record(
                vault,
                "wiki/global/records/privacy/valid.md",
                id="global.privacy.valid",
                category="privacy",
                sensitivity="public",
            )
            siblings = {
                "wiki/global/README.md": "GLOBAL-README-RECALL-SENTINEL",
                "wiki/global/profile.md": "GLOBAL-PROFILE-RECALL-SENTINEL",
                "wiki/global/project-state/alpha.md": "GLOBAL-STATE-RECALL-SENTINEL",
            }
            for relative, body in siblings.items():
                path = vault / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            valid_relative = valid.relative_to(vault).as_posix()
            for provider in ("native", "qmd"):
                rows = []
                for relative, sentinel in (
                    (valid_relative, "valid"),
                    *siblings.items(),
                ):
                    row = {
                        (
                            "path" if provider == "native" else "file"
                        ): (
                            relative
                            if provider == "native"
                            else f"qmd://obsidian-wiki/{relative.removeprefix('wiki/')}"
                        ),
                        "snippet": sentinel,
                    }
                    rows.append(row)
                with self.subTest(provider=provider):
                    compact, _ = MODULE.compact_recall_results(
                        config,
                        rows,
                        limit=10,
                        max_tokens=900,
                        include_stale=False,
                        provider=provider,
                    )
                    serialized = json.dumps(compact)
                    self.assertEqual(
                        [item["path"] for item in compact], [valid_relative]
                    )
                    for relative, sentinel in siblings.items():
                        self.assertNotIn(relative, serialized)
                        self.assertNotIn(sentinel, serialized)

    def test_recall_payload_rejects_mocked_qmd_rows_outside_recall_roots(self) -> None:
        """Catches a provider double bypassing the final configured-root boundary."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            outside = vault / "outside" / "hidden.md"
            outside.parent.mkdir()
            outside.write_text("QMD-PAYLOAD-SENTINEL\n", encoding="utf-8")
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            config["qmd_collections"] = ["outside"]
            config["qmd_collection_roots"] = {"outside": "outside"}
            with (
                mock.patch.object(
                    MODULE, "select_recall_provider", return_value=("qmd", "")
                ),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "file": "qmd://outside/hidden.md",
                            "snippet": "QMD-PAYLOAD-SENTINEL",
                        }
                    ],
                ),
            ):
                payload = MODULE.recall_payload(
                    config,
                    "QMD-PAYLOAD-SENTINEL",
                    "semantic",
                    5,
                    provider="qmd",
                )
            serialized = json.dumps(payload["results"])
            self.assertEqual(payload["results"], [])
            self.assertNotIn("outside/hidden.md", serialized)
            self.assertNotIn("QMD-PAYLOAD-SENTINEL", serialized)

    def test_sensitive_recall_requires_an_explicit_narrow_scope_before_provider(self) -> None:
        """Catches provider execution before sensitive authorization is validated."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            for scope in (
                None,
                "wiki",
                "projects",
                "daily",
                "wiki/global",
                "wiki/global/records",
            ):
                with (
                    self.subTest(scope=scope),
                    mock.patch.object(MODULE, "select_recall_provider") as select,
                    self.assertRaises(ValueError),
                ):
                    MODULE.recall_payload(
                        config,
                        "private rule",
                        "fast",
                        3,
                        provider="native",
                        scope=scope,
                        include_sensitive=True,
                    )
                select.assert_not_called()

            self.assertEqual(
                MODULE.validate_sensitive_scope(
                    config, "wiki/global/records/privacy"
                ),
                "wiki/global/records/privacy",
            )
            self.assertEqual(
                MODULE.validate_sensitive_scope(config, "projects/acme/private"),
                "projects/acme/private",
            )

    def test_sensitive_recall_rejects_an_ancestor_of_custom_roots_before_provider(
        self,
    ) -> None:
        """Catches one ancestor scope widening recall across multiple custom roots."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["projects/acme", "projects/beta"],
                global_memory_root="projects/acme/global",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            with (
                mock.patch.object(MODULE, "select_recall_provider") as select,
                self.assertRaises(ValueError),
            ):
                MODULE.recall_payload(
                    config,
                    "private rule",
                    "fast",
                    3,
                    provider="native",
                    scope="projects",
                    include_sensitive=True,
                )
            select.assert_not_called()
            with self.assertRaises(ValueError):
                MODULE.compact_recall_results(
                    config,
                    [],
                    limit=3,
                    max_tokens=900,
                    include_stale=False,
                    include_sensitive=True,
                    scope="projects",
                )

    def test_sensitive_recall_accepts_one_strict_custom_root_descendant(self) -> None:
        """Catches rejecting a narrow scope owned by exactly one custom root."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["projects/acme", "projects/beta"],
                global_memory_root="projects/acme/global",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            self.assertEqual(
                MODULE.validate_sensitive_scope(config, "projects/acme/private"),
                "projects/acme/private",
            )

    def test_sensitive_recall_rejects_overlapping_root_ambiguity_before_provider(
        self,
    ) -> None:
        """Catches one scope being authorized through two overlapping roots."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["projects", "projects/acme"],
                global_memory_root="projects/acme/global",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            with (
                mock.patch.object(MODULE, "select_recall_provider") as select,
                self.assertRaises(ValueError),
            ):
                MODULE.recall_payload(
                    config,
                    "private rule",
                    "fast",
                    3,
                    provider="native",
                    scope="projects/acme/private",
                    include_sensitive=True,
                )
            select.assert_not_called()
            with self.assertRaises(ValueError):
                MODULE.compact_recall_results(
                    config,
                    [],
                    limit=3,
                    max_tokens=900,
                    include_stale=False,
                    include_sensitive=True,
                    scope="projects/acme/private",
                )

    def test_explicit_sensitive_recall_returns_only_records_within_narrow_scope(
        self,
    ) -> None:
        """Catches a missing opt-in path or an opt-in that escapes its scope."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            private = self.write_global_record(
                vault,
                "wiki/global/records/privacy/private.md",
                id="global.privacy.private",
                category="privacy",
                sensitivity="private",
            )
            restricted = self.write_global_record(
                vault,
                "wiki/global/records/privacy/deeper/restricted.md",
                id="global.privacy.restricted",
                category="privacy",
                sensitivity="restricted",
            )
            outside = self.write_global_record(
                vault,
                "wiki/global/records/project-registry/private.md",
                id="global.project_registry.private",
                sensitivity="private",
            )
            config_path = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            rows = [
                {"path": str(path.relative_to(vault)), "snippet": path.stem}
                for path in (private, restricted, outside)
            ]
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            compact, _ = MODULE.compact_recall_results(
                config,
                rows,
                limit=5,
                max_tokens=900,
                include_stale=False,
                include_sensitive=True,
                scope="wiki/global/records/privacy",
            )
            self.assertEqual(
                [item["path"] for item in compact],
                [str(private.relative_to(vault)), str(restricted.relative_to(vault))],
            )

    def test_supersession_redirect_does_not_leak_a_sensitive_successor(self) -> None:
        """Catches sensitive successor title/body entering a redirected L1 hit."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            old = self.write_global_record(
                vault,
                "wiki/global/records/privacy/old.md",
                id="global.privacy.old",
                category="privacy",
                status="superseded",
                superseded_by="wiki/global/records/privacy/private.md",
            )
            self.write_global_record(
                vault,
                "wiki/global/records/privacy/private.md",
                id="global.privacy.private",
                category="privacy",
                sensitivity="private",
                statement="SENSITIVE SUCCESSOR BODY",
            )
            config_path = self.write_config(
                root, vault, global_memory_root="wiki/global"
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            counts: dict[str, int] = {}
            compact, filtered_stale = MODULE.compact_recall_results(
                config,
                [{"path": str(old.relative_to(vault)), "snippet": "old"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
                scope="wiki/global/records/privacy",
                filter_counts=counts,
            )
            self.assertEqual(compact, [])
            self.assertEqual(filtered_stale, 1)
            self.assertEqual(counts, {"sensitive": 1})

    def test_auto_fallback_reports_only_returned_provider_sensitive_count(self) -> None:
        """Catches summing discarded QMD filters into native fallback metrics."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            public = self.write_global_record(
                vault,
                "wiki/global/records/privacy/public.md",
                id="global.privacy.public",
                category="privacy",
                sensitivity="public",
            )
            private = self.write_global_record(
                vault,
                "wiki/global/records/privacy/private.md",
                id="global.privacy.private",
                category="privacy",
                sensitivity="private",
            )
            config_path = self.write_config(
                root,
                vault,
                global_memory_root="wiki/global",
                recall_provider="auto",
                qmd_enabled=True,
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(
                    MODULE,
                    "qmd_recall_candidates",
                    return_value=[
                        {
                            "path": str(private.relative_to(vault)),
                            "snippet": "Agent Toolkit",
                        }
                    ],
                ),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(
                    config,
                    "Agent Toolkit",
                    "semantic",
                    5,
                    scope="wiki/global/records/privacy",
                )
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(
                [item["path"] for item in payload["results"]],
                [str(public.relative_to(vault))],
            )
            self.assertEqual(payload["filtered_sensitive"], 1)

    def test_qmd_recall_compatibility_defaults_sensitive_access_to_false(self) -> None:
        """Catches legacy QMD entry points silently opting into private recall."""
        with mock.patch.object(MODULE, "recall", return_value=0) as recall:
            self.assertEqual(MODULE.qmd_recall("query", "fast", 3), 0)
        recall.assert_called_once_with(
            "query",
            "fast",
            3,
            None,
            False,
            provider="qmd",
            include_sensitive=False,
        )

    def test_recall_help_exposes_explicit_sensitive_flag(self) -> None:
        """Catches a protected runtime path that operators cannot request."""
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "recall", "--help"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--include-sensitive", result.stdout)

    def test_recall_cli_maps_exception_classes_to_documented_exit_statuses(self) -> None:
        """Catches exception-class exit drift and unintended traceback output."""
        failures = (
            (ValueError("recall query cannot be empty"), 2),
            (MODULE.ConfigurationError("recall configuration is invalid"), 1),
            (MODULE.RecallProviderError("recall provider failed"), 1),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            for failure, expected_status in failures:
                with (
                    self.subTest(failure=type(failure).__name__),
                    mock.patch.dict(
                        os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                    ),
                    mock.patch.object(
                        MODULE, "recall_payload", side_effect=failure
                    ),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    status = MODULE.recall("safe query", "fast", 3)

                self.assertEqual(status, expected_status)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), f"ERROR: {failure}\n")
                self.assertNotIn("Traceback", stderr.getvalue())

    def test_configured_qmd_collection_requires_a_root_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                qmd_collections=["obsidian-wiki", "extra-collection"],
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                with self.assertRaises(MODULE.ConfigurationError):
                    MODULE.load_config()

    def test_native_provider_recalls_without_qmd_and_honors_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "projects" / "alpha" / "decision.md").write_text(
                "---\nstatus: accepted\nmemory_class: decision\n---\n"
                "# Provider boundary\nThe portable provider boundary keeps Markdown canonical.\n",
                encoding="utf-8",
            )
            (vault / "projects" / "beta").mkdir()
            (vault / "projects" / "beta" / "decision.md").write_text(
                "# Provider boundary\nA conflicting portable provider boundary.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, recall_provider="auto")
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.recall(
                    "portable provider boundary",
                    "hybrid",
                    5,
                    scope="projects/alpha",
                )
            self.assertEqual(result, 0)
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(payload["requested_provider"], "auto")
            self.assertEqual(payload["requested_mode"], "hybrid")
            self.assertEqual(payload["mode"], "fast")
            self.assertTrue(payload["degraded"])
            self.assertEqual(payload["scope"], "projects/alpha")
            self.assertEqual(
                [item["path"] for item in payload["results"]],
                ["projects/alpha/decision.md"],
            )
            self.assertEqual(payload["results"][0]["memory"]["state"], "current")
            self.assertGreaterEqual(payload["diagnostics"]["files_scanned"], 1)

    def test_auto_provider_isolates_qmd_failure_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "fallback.md").write_text(
                "# Durable fallback\nNative recall remains available.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            failed = subprocess.CompletedProcess(
                args=[], returncode=7, stdout="", stderr="index unavailable"
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=failed),
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.recall("durable fallback", "fast", 3)
            self.assertEqual(result, 0)
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["provider"], "native")
            self.assertTrue(payload["degraded"])
            self.assertIn("QMD failed", payload["warnings"][0])
            self.assertEqual(payload["results"][0]["path"], "wiki/fallback.md")

    def test_qmd_recall_decode_failure_is_a_fixed_provider_error(self) -> None:
        """Catches malformed QMD text escaping or leaking decoder details."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)
            decode_error = UnicodeDecodeError(
                "utf-8", b"PRIVATE-QMD-OUTPUT\xff", 18, 19, "invalid start byte"
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", side_effect=decode_error),
            ):
                config, _ = MODULE.load_config()
                with self.assertRaises(MODULE.RecallProviderError) as raised:
                    MODULE.qmd_recall_candidates(config, "safe query", "fast", 3)

            self.assertEqual(
                str(raised.exception), "QMD recall failed: invalid text output"
            )
            self.assertNotIn("PRIVATE-QMD-OUTPUT", str(raised.exception))
            self.assertNotIn("UnicodeDecodeError", str(raised.exception))

    def test_auto_provider_falls_back_visibly_on_qmd_decode_failure(self) -> None:
        """Catches malformed QMD text bypassing governed native fallback."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "fallback.md").write_text(
                "# Decode fallback\nNative recall contains decode fallback evidence.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(
                root, vault, recall_provider="auto", qmd_enabled=True
            )
            decode_error = UnicodeDecodeError(
                "utf-8", b"PRIVATE-QMD-OUTPUT\xff", 18, 19, "invalid start byte"
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", side_effect=decode_error),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                status = MODULE.recall("decode fallback evidence", "semantic", 3)

            self.assertEqual(status, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(payload["requested_provider"], "auto")
            self.assertEqual(payload["mode"], "fast")
            self.assertEqual(payload["requested_mode"], "semantic")
            self.assertTrue(payload["degraded"])
            self.assertEqual(
                payload["warnings"],
                [
                    "QMD failed; isolated the accelerator failure and used native "
                    "recall: QMD recall failed: invalid text output"
                ],
            )
            self.assertEqual(payload["results"][0]["path"], "wiki/fallback.md")
            encoded = json.dumps(payload)
            self.assertNotIn("PRIVATE-QMD-OUTPUT", encoded)
            self.assertNotIn("UnicodeDecodeError", encoded)
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_strict_qmd_decode_failure_is_cli_provider_failure(self) -> None:
        """Catches malformed QMD text being classified as invalid user input."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)
            decode_error = UnicodeDecodeError(
                "utf-8", b"PRIVATE-QMD-OUTPUT\xff", 18, 19, "invalid start byte"
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", side_effect=decode_error),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                status = MODULE.recall(
                    "safe query", "fast", 3, provider="qmd"
                )

            self.assertEqual(status, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(
                stderr.getvalue(), "ERROR: QMD recall failed: invalid text output\n"
            )
            self.assertNotIn("PRIVATE-QMD-OUTPUT", stderr.getvalue())
            self.assertNotIn("UnicodeDecodeError", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_auto_fast_provider_falls_back_from_weak_qmd_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "provider.md").write_text(
                "# Memory provider architecture\n"
                "The memory provider architecture keeps Markdown canonical.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="auto",
                qmd_enabled=True,
            )
            qmd_result = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "file": "qmd://obsidian-projects/alpha/tasks/TODO.md",
                            "title": "Architecture cleanup",
                            "snippet": "Unrelated task",
                            "score": 0.9,
                        }
                    ]
                ),
                stderr="",
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=qmd_result),
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.recall("memory provider architecture", "fast", 3)
            self.assertEqual(result, 0)
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(payload["results"][0]["path"], "wiki/provider.md")
            self.assertEqual(payload["diagnostics"]["filtered_low_coverage"], 1)
            self.assertIn("no sufficiently complete", payload["diagnostics"]["fallback"])
            self.assertFalse(payload["degraded"])
            self.assertNotIn("warnings", payload)
            self.assertFalse(payload["abstained"])

    def test_provider_status_keeps_markdown_canonical(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, recall_provider="auto")
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                status = MODULE.recall_provider_status(config)
            self.assertEqual(status["canonical"]["name"], "obsidian-markdown")
            self.assertEqual(status["active"], "native")
            self.assertTrue(status["providers"]["native"]["healthy"])

    def test_qmd_recall_uses_bounded_configured_collections(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                qmd_enabled=True,
                qmd_collections=["obsidian-wiki", "obsidian-projects"],
                qmd_top_k=4,
            )
            (vault / "wiki" / "example.md").write_text(
                "---\nstatus: verified\nconfidence: high\n---\n# Example\n",
                encoding="utf-8",
            )
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "file": "qmd://obsidian-wiki/example.md",
                            "title": "Example",
                            "line": 4,
                            "score": 0.9,
                            "context": "Repeated collection context",
                            "snippet": "@@ -3,2 @@\nUseful compact evidence",
                        }
                    ]
                ),
                stderr="",
            )
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=completed) as run,
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.qmd_recall("  durable   hook path  ", "hybrid", None)
            self.assertEqual(result, 0)
            command = run.call_args.args[0]
            self.assertEqual(command[:2], ["/opt/bin/qmd", "query"])
            # Options first, then the query behind `--`, so a query such as
            # "--max-tokens" cannot be parsed as a QMD option.
            self.assertEqual(command[-2:], ["--", "durable hook path"])
            self.assertIn("--no-rerank", command)
            # The full bounded pool is fetched regardless of --top so that
            # governance filtering cannot starve small requests.
            self.assertEqual(command[command.index("-n") + 1], "60")
            self.assertEqual(command[command.index("-C") + 1], "60")
            self.assertEqual(command.count("-c"), 2)
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["query"], "durable hook path")
            self.assertEqual(payload["results"][0]["path"], "wiki/example.md")
            self.assertEqual(payload["results"][0]["memory"]["state"], "current")
            self.assertNotIn("context", payload["results"][0])

    def test_scoped_qmd_recall_narrows_collection_and_candidate_starvation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "projects" / "alpha" / "decision.md"
            source.write_text(
                "---\nstatus: accepted\n---\n# Provider isolation\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, qmd_enabled=True)
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "file": "qmd://obsidian-projects/alpha/decision.md",
                            "title": "Provider isolation",
                            "snippet": "Optional accelerator failure isolation",
                            "score": 0.91,
                        }
                    ]
                ),
                stderr="",
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=completed) as run,
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.recall(
                    "optional accelerator failure isolation",
                    "semantic",
                    3,
                    provider="qmd",
                    scope="projects/alpha",
                )
            self.assertEqual(result, 0)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-n") + 1], "60")
            self.assertEqual(command.count("-c"), 1)
            self.assertEqual(command[command.index("-c") + 1], "obsidian-projects")
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["results"][0]["path"], "projects/alpha/decision.md")

    def test_auto_semantic_empty_scope_falls_back_to_native_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "projects" / "alpha" / "provider.md"
            source.write_text(
                "# Provider resilience\nOptional accelerator failure isolation is required.\n",
                encoding="utf-8",
            )
            (vault / "projects" / "beta").mkdir()
            (vault / "projects" / "beta" / "other.md").write_text(
                "# Other project\n", encoding="utf-8"
            )
            config_path = self.write_config(
                root, vault, qmd_enabled=True, recall_provider="auto"
            )
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "file": "qmd://obsidian-projects/beta/other.md",
                            "title": "Other project",
                            "snippet": "A global semantic candidate outside scope",
                            "score": 0.9,
                        }
                    ]
                ),
                stderr="",
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=completed),
                mock.patch("builtins.print") as output,
            ):
                result = MODULE.recall(
                    "optional accelerator failure isolation",
                    "semantic",
                    3,
                    scope="projects/alpha",
                )
            self.assertEqual(result, 0)
            payload = json.loads(output.call_args.args[0])
            self.assertEqual(payload["provider"], "native")
            self.assertEqual(payload["requested_mode"], "semantic")
            self.assertEqual(payload["mode"], "fast")
            self.assertEqual(payload["results"][0]["path"], "projects/alpha/provider.md")
            self.assertIn("no governed in-scope", payload["diagnostics"]["fallback"])
            self.assertTrue(payload["degraded"])
            self.assertNotIn("warnings", payload)

    def test_qmd_uri_recovers_one_canonical_filename_normalized_by_qmd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "wiki" / "Memory systems (2026).md"
            source.write_text("---\nstatus: verified\n---\n", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            resolved = MODULE.resolve_qmd_uri(
                config, "qmd://obsidian-wiki/Memory-systems-2026.md"
            )
            self.assertEqual(
                resolved, (source.resolve(), "wiki/Memory systems (2026).md")
            )

    def test_provider_resolution_rejects_nested_private_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            private = vault / "projects" / "alpha" / ".raw"
            private.mkdir()
            (private / "secret.md").write_text("not recallable\n", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            self.assertIsNone(
                MODULE.resolve_qmd_uri(
                    config,
                    "qmd://obsidian-projects/alpha/.raw/secret.md",
                )
            )
            with self.assertRaises(MODULE.ConfigurationError):
                MODULE.normalize_recall_scope("projects/alpha/.raw")

    def test_qmd_recall_filters_stale_results_unless_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/current\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "current.md").write_text(
                "---\nstatus: verified\n---\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, qmd_enabled=True)
            raw = [
                {
                    "file": "qmd://obsidian-wiki/old.md",
                    "score": 1.0,
                    "snippet": "historical current choice",
                },
                {
                    "file": "qmd://obsidian-wiki/current.md",
                    "score": 0.8,
                    "snippet": "historical current choice",
                },
            ]
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(raw), stderr=""
            )
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=completed),
                mock.patch("builtins.print") as output,
            ):
                self.assertEqual(MODULE.qmd_recall("current choice", "fast", 2), 0)
                filtered = json.loads(output.call_args.args[0])
                self.assertEqual(
                    [item["path"] for item in filtered["results"]],
                    ["wiki/current.md"],
                )
                self.assertEqual(
                    MODULE.qmd_recall(
                        "historical choice", "fast", 2, include_stale=True
                    ),
                    0,
                )
                historical = json.loads(output.call_args.args[0])
                self.assertEqual(len(historical["results"]), 2)
                self.assertEqual(
                    historical["results"][0]["memory"]["superseded_by"],
                    "wiki/current",
                )

    def test_recall_hits_carry_type_and_created_only_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            notes = vault / "wiki"
            (notes / "typed.md").write_text(
                "---\ntype: concept\ncreated: 2026-01-02\nstatus: active\n---\nbody\n",
                encoding="utf-8",
            )
            (notes / "dated.md").write_text(
                "---\ndate: 2026-02-03\nstatus: active\n---\nbody\n", encoding="utf-8"
            )
            (notes / "bare.md").write_text("---\nstatus: active\n---\nbody\n", encoding="utf-8")
            (notes / "new.md").write_text(
                "---\ntype: decision\ncreated: 2026-03-04\nstatus: active\n---\nnew\n",
                encoding="utf-8",
            )
            (notes / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/new.md\n---\nold\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            rows = [{"path": f"wiki/{name}.md"} for name in ("typed", "dated", "bare", "old")]
            hits, _ = MODULE.compact_recall_results(
                config, rows, limit=10, max_tokens=900, include_stale=False
            )
            memory = {hit["path"]: hit["memory"] for hit in hits}
            self.assertEqual(memory["wiki/typed.md"]["type"], "concept")
            self.assertEqual(memory["wiki/typed.md"]["created"], "2026-01-02")
            self.assertEqual(memory["wiki/dated.md"]["created"], "2026-02-03")
            self.assertNotIn("type", memory["wiki/dated.md"])
            self.assertNotIn("created", memory["wiki/bare.md"])
            self.assertNotIn("type", memory["wiki/bare.md"])
            self.assertEqual(memory["wiki/new.md"]["type"], "decision")
            self.assertEqual(memory["wiki/new.md"]["created"], "2026-03-04")
            tight, _ = MODULE.compact_recall_results(
                config, rows, limit=10, max_tokens=60, include_stale=False
            )
            self.assertLessEqual(
                MODULE.estimated_tokens(json.dumps(tight, ensure_ascii=False, separators=(",", ":"))),
                60,
            )
            self.assertTrue(all(hit.get("truncated") or "path" in hit for hit in tight))

    def test_fast_provider_filters_weak_partial_matches(self) -> None:
        candidates = [
            {
                "path": "projects/wine/README.md",
                "title": "Anti-hallucination architecture",
                "snippet": "Render facts from a CSV.",
            },
            {
                "path": "wiki/memory.md",
                "title": "Memory provider architecture",
                "snippet": "Provider lifecycle and memory failure isolation.",
            },
        ]
        filtered, removed = MODULE.filter_fast_candidates(
            candidates, "memory provider architecture"
        )
        self.assertEqual([item["path"] for item in filtered], ["wiki/memory.md"])
        self.assertEqual(removed, 1)

    def test_compact_recall_results_obey_the_independent_token_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            raw = [
                {
                    "file": f"qmd://obsidian-wiki/result-{index}.md",
                    "title": f"Result {index}",
                    "score": 1 - index / 100,
                    "snippet": "high-signal detail " * 50,
                }
                for index in range(10)
            ]
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            results, _filtered = MODULE.compact_qmd_results(
                config,
                raw,
                limit=10,
                max_tokens=180,
                include_stale=False,
            )
            encoded = json.dumps(results, ensure_ascii=False, separators=(",", ":"))
            self.assertLessEqual(MODULE.estimated_tokens(encoded), 180)
            self.assertLess(len(results), len(raw))

    def test_vault_reference_resolves_sibling_alias_and_heading(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            decisions = vault / "projects" / "alpha" / "decisions"
            decisions.mkdir()
            source = decisions / "0001-old.md"
            target = decisions / "0002-current.md"
            source.write_text("---\nstatus: superseded\n---\n", encoding="utf-8")
            target.write_text("---\nstatus: accepted\n---\n", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "[[0002-current#Decision|current choice]]",
                source_path=source,
                allowed_roots=["projects"],
            )
            self.assertEqual(result.path, target.resolve())
            self.assertEqual(
                result.vault_relative,
                "projects/alpha/decisions/0002-current.md",
            )
            self.assertIsNone(result.issue)

    def test_vault_reference_rejects_ambiguous_bare_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "projects" / "alpha" / "old.md"
            source.write_text("old", encoding="utf-8")
            for project in ("beta", "gamma"):
                directory = vault / "projects" / project
                directory.mkdir()
                (directory / "current.md").write_text("current", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "[[current]]",
                source_path=source,
                allowed_roots=["projects"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "ambiguous")

    def test_vault_reference_never_guesses_a_numeric_filename_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            decisions = vault / "projects" / "alpha" / "decisions"
            decisions.mkdir()
            source = decisions / "0017-old.md"
            source.write_text("old", encoding="utf-8")
            (decisions / "0018-decision.md").write_text(
                "current", encoding="utf-8"
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            result = MODULE.resolve_vault_reference_detailed(
                config,
                "[[0018]]",
                source_path=source,
                allowed_roots=["projects"],
            )

            self.assertIsNone(result.path)
            self.assertIsNone(result.vault_relative)
            self.assertEqual(result.issue, "missing")

    def test_missing_explicit_root_path_never_falls_back_by_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "projects" / "alpha" / "old.md"
            source.write_text("old", encoding="utf-8")
            (vault / "wiki" / "current.md").write_text("current", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "projects/missing/current",
                source_path=source,
                allowed_roots=["wiki", "projects"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "missing")

    def test_vault_reference_detailed_reports_unsafe_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                ".git/config",
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "unsafe")

    def test_vault_reference_detailed_reports_out_of_root_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "projects" / "alpha" / "current.md"
            target.write_text("current", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "projects/alpha/current",
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "out-of-root")

    def test_vault_reference_detailed_reports_non_markdown_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "notes.txt").write_text("plain", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "wiki/notes.txt",
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "non-markdown")

    def test_vault_reference_reports_excluded_configured_root_as_out_of_root(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "wiki" / "old.md"
            target = vault / "projects" / "alpha" / "new.md"
            source.write_text("old", encoding="utf-8")
            target.write_text("new", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "projects/alpha/new",
                source_path=source,
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "out-of-root")

    def test_vault_reference_rejects_safe_root_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "projects" / "alpha" / "new.md"
            target.write_text("new", encoding="utf-8")
            os.symlink(target, vault / "wiki" / "link.md")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "wiki/link",
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "unsafe")

    def test_vault_reference_rejects_allowed_root_symlink_during_fallback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "wiki" / "old.md"
            source.write_text("old", encoding="utf-8")
            target_root = vault / "projects" / "alpha"
            (target_root / "current.md").write_text("current", encoding="utf-8")
            os.symlink(target_root, vault / "alias")
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki", "alias"],
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "current",
                source_path=source,
                allowed_roots=["alias"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "unsafe")

    def test_vault_reference_fails_closed_on_nul_and_resolve_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            nul_result = MODULE.resolve_vault_reference_detailed(
                config,
                "wiki/\0.md",
                allowed_roots=["wiki"],
            )
            self.assertIsNone(nul_result.path)
            self.assertEqual(nul_result.issue, "unsafe")
            with mock.patch.object(MODULE.Path, "resolve", side_effect=RuntimeError("loop")):
                error_result = MODULE.resolve_vault_reference_detailed(
                    config,
                    "wiki/hot",
                    allowed_roots=["wiki"],
                )
            self.assertIsNone(error_result.path)
            self.assertEqual(error_result.issue, "unsafe")

    def test_private_paths_survive_case_and_symlink_variants(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / ".raw").mkdir()
            (vault / ".raw" / "secret.md").write_text("transcript\n", encoding="utf-8")
            os.symlink(vault / ".raw" / "secret.md", vault / "wiki" / "leak.md")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            self.assertFalse(MODULE.safe_recall_parts((".Raw", "secret.md")))
            self.assertFalse(MODULE.safe_recall_parts(("INBOX", "note.md")))
            # A case-insensitive filesystem resolves this to the real .raw file.
            self.assertIsNone(MODULE.resolve_vault_reference(config, ".Raw/secret.md"))
            # A symlink only reveals the private target after resolution.
            self.assertIsNone(MODULE.resolve_vault_reference(config, "wiki/leak.md"))

    def test_recall_never_resolves_repository_or_non_markdown_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / ".git").mkdir()
            (vault / ".git" / "config").write_text(
                "[remote]\n\turl = https://user:TOKEN@example.com/x.git\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "notes.txt").write_text("plain\n", encoding="utf-8")
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: .git/config\n---\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            self.assertIsNone(MODULE.resolve_vault_reference(config, ".git/config"))
            self.assertIsNone(MODULE.resolve_vault_reference(config, "wiki/notes.txt"))
            results, filtered = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/old.md", "snippet": "credentials"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual(results, [])
            self.assertEqual(filtered, 1)

    def test_frontmatter_document_parses_bounded_scalar_and_list_values(self) -> None:
        """Governance metadata accepts only first-block scalar/list values."""
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "note.md"
            note.write_text(
                "---\n"
                "memory_class: fact\n"
                "status: verified\n"
                "source:\n"
                "  - https://example.test/primary\n"
                "  - explicit user confirmation\n"
                "verified_by: deterministic test\n"
                "---\n"
                "BODY MUST NOT ENTER METADATA\n"
                "---\n"
                "status: superseded\n"
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter_document(note)

        self.assertEqual(metadata["memory_class"], "fact")
        self.assertEqual(metadata["status"], "verified")
        self.assertEqual(
            metadata["source"],
            ["https://example.test/primary", "explicit user confirmation"],
        )
        self.assertEqual(metadata["verified_by"], "deterministic test")
        self.assertNotIn("BODY MUST NOT ENTER METADATA", repr(metadata))

    def test_frontmatter_document_removes_only_matching_outer_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "quotes.md"
            note.write_text(
                "---\n"
                "single: 'single value'\n"
                'double: "double value"\n'
                "unmatched: 'keep this double quote\"\n"
                "source:\n"
                "  - 'single source'\n"
                '  - "double source"\n'
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter_document(note)

        self.assertEqual(metadata["single"], "single value")
        self.assertEqual(metadata["double"], "double value")
        self.assertEqual(metadata["unmatched"], "'keep this double quote\"")
        self.assertEqual(metadata["source"], ["single source", "double source"])

    def test_frontmatter_document_preserves_unquoted_url_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "fragments.md"
            note.write_text(
                "---\n"
                "reference: https://example.test/guide#usage\n"
                "source:\n"
                "  - https://example.test/evidence#provenance\n"
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter_document(note)

        self.assertEqual(metadata["reference"], "https://example.test/guide#usage")
        self.assertEqual(
            metadata["source"], ["https://example.test/evidence#provenance"],
        )

    def test_frontmatter_document_accepts_only_one_complete_wikilink_token(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "wikilinks.md"
            valid_link = "[[note#heading|label]]"
            note.write_text(
                "---\n"
                f"superseded_by: {valid_link}\n"
                "source:\n"
                f"  - {valid_link}\n"
                "  - [[first], [second]]\n"
                "  - [[]]\n"
                "  - [[one]][[two]]\n"
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter_document(note)

        self.assertEqual(metadata["superseded_by"], valid_link)
        self.assertEqual(metadata["source"], [valid_link])

    def test_frontmatter_document_ignores_non_scalar_yaml_constructs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "untrusted.md"
            note.write_text(
                "---\n"
                "# An untrusted YAML comment\n"
                "safe: value # ignored inline comment\n"
                "nested:\n"
                "  child: ignored\n"
                "folded: >\n"
                "  this must not be read\n"
                "anchored: &unsafe value\n"
                "tagged: !unsafe value\n"
                "alias: *unsafe\n"
                "mapping: {key: value}\n"
                "sequence: [value]\n"
                "source:\n"
                "  - allowed\n"
                "  - !tagged ignored\n"
                "  - {object: ignored}\n"
                "  - kind: generated\n"
                "  - - nested\n"
                "  - ? explicit\n"
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter_document(note)

        self.assertEqual(metadata, {"safe": "value", "source": ["allowed"]})

    def test_frontmatter_document_requires_a_complete_block_within_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            within_bound = Path(temp) / "within-bound.md"
            frontmatter = "---\nstatus: accepted\n---"
            within_bound.write_text(frontmatter + "\nbody beyond bound\n", encoding="utf-8")
            beyond_bound = Path(temp) / "beyond-bound.md"
            incomplete_prefix = "---\nstatus: accepted\n--"
            beyond_bound.write_text(incomplete_prefix + "-\nbody\n", encoding="utf-8")

            exact_metadata = MODULE.parse_frontmatter_document(
                within_bound, limit=len(frontmatter)
            )
            truncated_metadata = MODULE.parse_frontmatter_document(
                beyond_bound, limit=len(incomplete_prefix)
            )

        self.assertEqual(exact_metadata, {"status": "accepted"})
        self.assertEqual(truncated_metadata, {})

    def test_frontmatter_delimiters_must_be_exact_top_level_lines(self) -> None:
        """Catches an indented YAML separator terminating governed metadata early."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            note = vault / "wiki" / "governed.md"
            frontmatter = (
                "---\n"
                "memory_class: fact\n"
                "  ---\n"
                "status: active\n"
                "source: operator record\n"
                "verified_by: deterministic review\n"
                "confidence: impossible\n"
                "---"
            )
            note.write_text(frontmatter + "\nPRIVATE BODY\n", encoding="utf-8")
            indented_open = vault / "wiki" / "indented-open.md"
            indented_open.write_text(
                "  ---\nstatus: active\n---\n", encoding="utf-8"
            )
            config_path = self.write_config(root, vault, recall_roots=["wiki"])

            metadata = MODULE.parse_frontmatter_document(
                note, limit=len(frontmatter)
            )
            indented_metadata = MODULE.parse_frontmatter_document(indented_open)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(metadata["status"], "active")
        self.assertEqual(metadata["source"], "operator record")
        self.assertEqual(metadata["verified_by"], "deterministic review")
        self.assertEqual(metadata["confidence"], "impossible")
        self.assertEqual(indented_metadata, {})
        self.assertIn(
            ("wiki/governed.md", "invalid-confidence"),
            [(item["path"], item["code"]) for item in report["findings"]],
        )
        self.assertNotIn("PRIVATE BODY", json.dumps(report))

    def test_scalar_frontmatter_wrapper_preserves_recall_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "legacy.md"
            note.write_text(
                "---\n"
                "status: superseded\n"
                "superseded_by: '[[current-decision]]'\n"
                "valid_from: 2026-01-01\n"
                "valid_until: 2026-12-31\n"
                "source:\n"
                "  - https://example.test/primary\n"
                "---\n",
                encoding="utf-8",
            )

            metadata = MODULE.parse_frontmatter(note)

        self.assertEqual(
            metadata,
            {
                "status": "superseded",
                "superseded_by": "[[current-decision]]",
                "valid_from": "2026-01-01",
                "valid_until": "2026-12-31",
            },
        )
        self.assertEqual(MODULE.memory_state(metadata), "stale")
        self.assertEqual(MODULE.validity_warning(metadata), "")

    def test_unquoted_heading_fragment_survives_frontmatter_and_supersession(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "wiki" / "old.md"
            current = vault / "wiki" / "current.md"
            source.write_text(
                "---\nstatus: superseded\nsuperseded_by: [[current#Decision]]\n---\n",
                encoding="utf-8",
            )
            current.write_text("---\nstatus: accepted\n---\n# Decision\n", encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.follow_supersession_chain(
                config,
                source_path=source,
                source_relative="wiki/old.md",
                metadata=MODULE.parse_frontmatter(source),
                allowed_roots=["wiki"],
            )

        self.assertEqual(result.vault_relative, "wiki/current.md")
        self.assertEqual(result.state, "current")
        self.assertIsNone(result.issue)

    def test_supersession_follows_source_relative_chain_to_current_decision(self) -> None:
        """A sibling wikilink chain resolves relative to each predecessor."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            decisions = vault / "projects" / "alpha" / "decisions"
            decisions.mkdir()
            rows = (
                ("0017-old.md", "superseded", "[[0018-middle]]"),
                ("0018-middle.md", "superseded", "[[0019-current]]"),
                ("0019-current.md", "accepted", ""),
            )
            for name, status, successor in rows:
                (decisions / name).write_text(
                    f'---\nstatus: {status}\nsuperseded_by: "{successor}"\n---\n# {name}\n',
                    encoding="utf-8",
                )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            result = MODULE.follow_supersession_chain(
                config,
                source_path=decisions / "0017-old.md",
                source_relative="projects/alpha/decisions/0017-old.md",
                metadata=MODULE.parse_frontmatter(decisions / "0017-old.md"),
                allowed_roots=["projects"],
                scope="projects/alpha",
            )
            self.assertEqual(
                result.vault_relative,
                "projects/alpha/decisions/0019-current.md",
            )
            self.assertEqual(result.state, "current")
            self.assertIsNone(result.issue)

    def test_supersession_chain_skips_successors_that_are_themselves_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "v1.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/v2.md\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "v2.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/v3.md\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "v3.md").write_text(
                "---\nstatus: accepted\n---\n\n# V3\ncurrent decision\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "loop-a.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/loop-b.md\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "loop-b.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/loop-a.md\n---\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            cycle = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "loop-a.md",
                source_relative="wiki/loop-a.md",
                metadata=MODULE.parse_frontmatter(vault / "wiki" / "loop-a.md"),
                allowed_roots=["wiki"],
            )
            self.assertEqual(cycle.issue, "cycle")

            chained, _ = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/v1.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual([hit["path"] for hit in chained], ["wiki/v3.md"])
            self.assertEqual(chained[0]["memory"]["state"], "current")

            looped, _ = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/loop-a.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual(looped, [])

    def write_list_successor_vault(self, root: Path) -> tuple[Path, dict]:
        vault = self.make_vault(root)
        (vault / "wiki" / "old.md").write_text(
            "---\nstatus: superseded\nsuperseded_by:\n"
            '  - "[[wiki/gone]]"\n  - "[[wiki/mid]]"\n  - "[[wiki/cur-b]]"\n---\n',
            encoding="utf-8",
        )
        (vault / "wiki" / "mid.md").write_text(
            "---\nstatus: superseded\nsuperseded_by:\n"
            '  - "[[wiki/cur-a]]"\n---\n',
            encoding="utf-8",
        )
        for name in ("cur-a", "cur-b"):
            (vault / "wiki" / f"{name}.md").write_text(
                f"---\nstatus: accepted\n---\n\n# {name}\ncurrent\n",
                encoding="utf-8",
            )
        config_path = self.write_config(root, vault)
        with mock.patch.dict(
            os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
        ):
            config, _ = MODULE.load_config()
        return vault, config

    def test_list_valued_superseded_by_parses_and_follows_first_current(self) -> None:
        """Catches list successors being dropped or only the first entry tried."""
        with tempfile.TemporaryDirectory() as temp:
            vault, config = self.write_list_successor_vault(Path(temp))
            metadata = MODULE.parse_frontmatter(vault / "wiki" / "old.md")
            self.assertEqual(
                MODULE.supersession_references(metadata),
                ["[[wiki/gone]]", "[[wiki/mid]]", "[[wiki/cur-b]]"],
            )
            result = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "old.md",
                source_relative="wiki/old.md",
                metadata=metadata,
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.issue)
            self.assertEqual(result.vault_relative, "wiki/cur-a.md")

            hits, _ = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/old.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual([hit["path"] for hit in hits], ["wiki/cur-a.md"])

    def test_list_valued_superseded_by_reports_first_failure_when_none_route(
        self,
    ) -> None:
        """Catches a list with no routable successor being treated as routed."""
        with tempfile.TemporaryDirectory() as temp:
            vault, config = self.write_list_successor_vault(Path(temp))
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by:\n"
                '  - "[[wiki/gone]]"\n  - "[[wiki/gone-too]]"\n---\n',
                encoding="utf-8",
            )
            result = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "old.md",
                source_relative="wiki/old.md",
                metadata=MODULE.parse_frontmatter(vault / "wiki" / "old.md"),
                allowed_roots=["wiki"],
            )
            self.assertEqual(result.issue, "missing")

    def test_audit_accepts_list_valued_superseded_by(self) -> None:
        """Catches audit flagging list successors as missing or absent."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config = self.write_list_successor_vault(root)
            (vault / "wiki" / "bad.md").write_text(
                "---\nstatus: superseded\nsuperseded_by:\n"
                '  - "[[wiki/gone]]"\n---\n',
                encoding="utf-8",
            )
            report = MODULE.audit_vault(config)
        codes = {(item["path"], item["code"]) for item in report["findings"]}
        self.assertNotIn(("wiki/old.md", "stale-without-successor"), codes)
        self.assertNotIn(("wiki/old.md", "supersession-missing"), codes)
        self.assertIn(("wiki/bad.md", "supersession-missing"), codes)

    def test_rejected_supersession_paths_cover_every_list_successor(self) -> None:
        """Catches provider-alias taint following only one list successor."""
        with tempfile.TemporaryDirectory() as temp:
            vault, config = self.write_list_successor_vault(Path(temp))
            rejected: set[str] = set()
            MODULE.extend_rejected_supersession_paths(
                config,
                source_path=vault / "wiki" / "old.md",
                source_relative="wiki/old.md",
                allowed_roots=["wiki"],
                rejected_paths=rejected,
            )
        self.assertEqual(
            rejected,
            {"wiki/old.md", "wiki/mid.md", "wiki/cur-a.md", "wiki/cur-b.md"},
        )

    def test_supersession_chain_rejects_future_and_expired_successors(self) -> None:
        successor_metadata = {
            "future": "valid_from: 2999-01-01",
            "expired": "valid_until: 2000-01-01",
        }
        for expected_issue, validity in successor_metadata.items():
            with (
                self.subTest(state=expected_issue),
                tempfile.TemporaryDirectory() as temp,
            ):
                root = Path(temp)
                vault = self.make_vault(root)
                source = vault / "wiki" / "old.md"
                successor = vault / "wiki" / "successor.md"
                current = vault / "wiki" / "current.md"
                source.write_text(
                    "---\nstatus: superseded\nsuperseded_by: wiki/successor.md\n---\n",
                    encoding="utf-8",
                )
                successor.write_text(
                    "---\n"
                    "status: accepted\n"
                    f"{validity}\n"
                    "superseded_by: wiki/current.md\n"
                    "---\n",
                    encoding="utf-8",
                )
                current.write_text(
                    "---\nstatus: accepted\n---\n# Current\n",
                    encoding="utf-8",
                )
                config_path = self.write_config(root, vault)
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()

                result = MODULE.follow_supersession_chain(
                    config,
                    source_path=source,
                    source_relative="wiki/old.md",
                    metadata=MODULE.parse_frontmatter(source),
                    allowed_roots=["wiki"],
                )

                self.assertIsNone(result.path)
                self.assertIsNone(result.vault_relative)
                self.assertEqual(result.state, expected_issue)
                self.assertEqual(result.issue, expected_issue)

    def test_supersession_redirect_stays_within_recall_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: projects/alpha/new.md\n---\n",
                encoding="utf-8",
            )
            (vault / "projects" / "alpha" / "new.md").write_text(
                "---\nstatus: accepted\n---\n\n# New\nprivate decision\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "stale.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: wiki/fresh.md\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "fresh.md").write_text(
                "---\nstatus: accepted\n---\n\n# Fresh\npublic decision\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            out_of_root = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "old.md",
                source_relative="wiki/old.md",
                metadata=MODULE.parse_frontmatter(vault / "wiki" / "old.md"),
                allowed_roots=["wiki"],
            )
            self.assertEqual(out_of_root.issue, "out-of-root")

            escaped, filtered = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/old.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual(escaped, [])
            self.assertEqual(filtered, 1)

            contained, _ = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/stale.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
            )
            self.assertEqual([hit["path"] for hit in contained], ["wiki/fresh.md"])

    def test_vault_reference_recognizes_configured_qmd_roots_outside_allowed_roots(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            source = vault / "wiki" / "old.md"
            target = vault / "projects" / "alpha" / "new.md"
            source.write_text("old", encoding="utf-8")
            target.write_text("new", encoding="utf-8")
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            result = MODULE.resolve_vault_reference_detailed(
                config,
                "projects/alpha/new.md",
                source_path=source,
                allowed_roots=["wiki"],
            )
            self.assertIsNone(result.path)
            self.assertEqual(result.issue, "out-of-root")

    def test_qmd_uri_resolution_survives_normalized_path_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "Team Notes").mkdir()
            (vault / "wiki" / "Team Notes" / "my_file.md").write_text(
                "---\nstatus: accepted\n---\n\n# Note\ndurable fact\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, qmd_enabled=True)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            resolved = MODULE.resolve_qmd_uri(
                config, "qmd://obsidian-wiki/Team-Notes/my-file.md"
            )
            self.assertIsNotNone(resolved)
            _path, vault_relative = resolved
            self.assertEqual(vault_relative, "wiki/Team Notes/my_file.md")

    def test_qmd_supersession_redirect_honors_active_collections_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: projects/alpha/new.md\n---\n",
                encoding="utf-8",
            )
            (vault / "projects" / "alpha" / "new.md").write_text(
                "---\nstatus: accepted\n---\n\n# New\nunqueried decision\n",
                encoding="utf-8",
            )
            config_path = self.write_config(
                root,
                vault,
                qmd_enabled=True,
                qmd_collections=["obsidian-wiki"],
                qmd_collection_roots={
                    "obsidian-wiki": "wiki",
                    "obsidian-projects": "projects",
                },
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            active_roots = MODULE.provider_recall_roots(config, "qmd")
            out_of_root = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "old.md",
                source_relative="wiki/old.md",
                metadata=MODULE.parse_frontmatter(vault / "wiki" / "old.md"),
                allowed_roots=active_roots,
            )
            self.assertEqual(out_of_root.issue, "out-of-root")
            results, filtered = MODULE.compact_recall_results(
                config,
                [{"path": "wiki/old.md", "snippet": "decision"}],
                limit=5,
                max_tokens=900,
                include_stale=False,
                provider="qmd",
            )
            self.assertEqual(results, [])
            self.assertEqual(filtered, 1)

    def test_identifier_matching_survives_unicode_case_folding(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "Straße.md").write_text(
                "---\nstatus: accepted\n---\n\n# Route notes\n"
                "The tram detour is documented here.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            candidates, _diagnostics = MODULE.native_recall_candidates(
                config, "STRASSE", 5, None
            )
            self.assertIn("wiki/Straße.md", [item["path"] for item in candidates])

    def test_filename_only_match_omits_the_synthetic_line_number(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "DDR-0099.md").write_text(
                "---\nstatus: accepted\ntitle: archived\n---\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            candidates, _diagnostics = MODULE.native_recall_candidates(
                config, "DDR-0099", 5, None
            )
            hit = next(
                item for item in candidates if item["path"] == "wiki/DDR-0099.md"
            )
            self.assertNotIn("line", hit)

    def test_native_recall_accepts_exact_path_and_title_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "DDR-0042.md").write_text(
                "---\nstatus: accepted\n---\n\n# Release record\n"
                "The rollout completed without incident.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            candidates, _diagnostics = MODULE.native_recall_candidates(
                config, "DDR-0042", 5, None
            )
            self.assertIn("wiki/DDR-0042.md", [item["path"] for item in candidates])

    def test_small_top_recall_survives_governance_heavy_result_sets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for index in range(3):
                (vault / "wiki" / f"stale-{index}.md").write_text(
                    "---\nstatus: superseded\n---\n\n# Old\n"
                    "release decision release decision release decision\n",
                    encoding="utf-8",
                )
            (vault / "wiki" / "current.md").write_text(
                "---\nstatus: accepted\n---\n\n# Current\n"
                "the release was a considered and recorded decision\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            buffer = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                contextlib.redirect_stdout(buffer),
            ):
                result = MODULE.recall("release decision", "fast", 1)
            self.assertEqual(result, 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(
                [hit["path"] for hit in payload["results"]], ["wiki/current.md"]
            )

    def test_validity_window_hides_future_notes_and_flags_bad_dates(self) -> None:
        self.assertEqual(
            MODULE.memory_state({"status": "accepted", "valid_from": "2999-01-01"}),
            "future",
        )
        self.assertEqual(
            MODULE.memory_state({"status": "accepted", "valid_until": "1999-01-01"}),
            "expired",
        )
        self.assertEqual(MODULE.memory_state({"status": "accepted"}), "current")
        self.assertEqual(
            MODULE.validity_warning({"valid_until": "soon"}),
            "unparsable valid_until",
        )
        self.assertEqual(MODULE.validity_warning({"valid_until": "2026-01-01"}), "")

    def test_read_text_never_loads_more_than_its_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "big.md"
            path.write_text("x" * 50_000, encoding="utf-8")
            with mock.patch.object(
                MODULE.Path, "read_text", side_effect=AssertionError("whole-file read")
            ):
                text = MODULE.read_text(path, 500)
            self.assertLessEqual(len(text), 500)
            self.assertTrue(text.endswith("[…truncated…]"))

    def test_supersession_redirect_respects_the_requested_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "projects" / "beta").mkdir()
            (vault / "projects" / "alpha" / "old.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: projects/beta/new.md\n---\n",
                encoding="utf-8",
            )
            (vault / "projects" / "beta" / "new.md").write_text(
                "---\nstatus: accepted\n---\n\n# New\ndeployment decision\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            rows = [{"path": "projects/alpha/old.md", "snippet": "deployment decision"}]

            out_of_scope = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "projects" / "alpha" / "old.md",
                source_relative="projects/alpha/old.md",
                metadata=MODULE.parse_frontmatter(
                    vault / "projects" / "alpha" / "old.md"
                ),
                allowed_roots=["projects"],
                scope="projects/alpha",
            )
            self.assertEqual(out_of_scope.issue, "out-of-scope")

            scoped, filtered = MODULE.compact_recall_results(
                config,
                rows,
                limit=5,
                max_tokens=900,
                include_stale=False,
                scope="projects/alpha",
            )
            self.assertEqual(scoped, [])
            self.assertEqual(filtered, 1)

            unscoped, _ = MODULE.compact_recall_results(
                config, rows, limit=5, max_tokens=900, include_stale=False
            )
            self.assertEqual([hit["path"] for hit in unscoped], ["projects/beta/new.md"])

    def test_supersession_chain_reports_hop_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for number in range(1, MODULE.MAX_SUPERSESSION_HOPS + 2):
                successor = f"wiki/v{number + 1}.md"
                (vault / "wiki" / f"v{number}.md").write_text(
                    "---\nstatus: superseded\n"
                    f"superseded_by: {successor}\n---\n",
                    encoding="utf-8",
                )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            limited = MODULE.follow_supersession_chain(
                config,
                source_path=vault / "wiki" / "v1.md",
                source_relative="wiki/v1.md",
                metadata=MODULE.parse_frontmatter(vault / "wiki" / "v1.md"),
                allowed_roots=["wiki"],
            )
            self.assertEqual(limited.issue, "hop-limit")

    def test_oversized_first_hit_degrades_instead_of_starving_recall(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "long.md").write_text(
                "---\nstatus: accepted\n---\n\n# Long\n" + "budget " * 100,
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            rows = [
                {
                    "path": "wiki/long.md",
                    "title": "A long title that alone consumes the token budget",
                    "snippet": "budget " * 40,
                }
            ]
            results, _filtered = MODULE.compact_recall_results(
                config, rows, limit=5, max_tokens=64, include_stale=False
            )
            self.assertEqual([hit["path"] for hit in results], ["wiki/long.md"])
            self.assertTrue(results[0]["truncated"])
            self.assertNotIn("snippet", results[0])

    def test_native_recall_line_numbers_survive_non_ascii_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            # casefold() expands "ß" to "ss"; offsets taken from a naively folded
            # copy would drift past several line breaks before the real match.
            filler = "\n".join(["Straße"] * 100)
            note = (
                "---\nstatus: verified\n---\n\n# Straße\n\n"
                f"{filler}\ndeployment rollback decision\n{filler}\n"
            )
            (vault / "wiki" / "strasse.md").write_text(note, encoding="utf-8")
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
            candidates, _diagnostics = MODULE.native_recall_candidates(
                config, "deployment rollback decision", 5, None
            )

            self.assertEqual(MODULE.index_safe_fold("Straße"), "straße")
            hit = next(item for item in candidates if item["path"] == "wiki/strasse.md")
            expected_line = note.splitlines().index("deployment rollback decision") + 1
            self.assertEqual(hit["line"], expected_line)
            self.assertIn("deployment rollback decision", hit["snippet"])

    def test_qmd_refresh_is_explicit_and_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(
                    MODULE.subprocess, "run", return_value=completed
                ) as run,
            ):
                result = MODULE.qmd_refresh(embed=True)
            self.assertEqual(result, 0)
            self.assertEqual(
                [call.args[0] for call in run.call_args_list],
                [["/opt/bin/qmd", "update"], ["/opt/bin/qmd", "embed"]],
            )

    def test_stop_without_config_returns_valid_empty_json(self) -> None:
        missing = Path(tempfile.gettempdir()) / "obsidian-memory-missing-config.json"
        env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(missing)}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "stop"],
            input="{}",
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {})

    def test_auto_commit_excludes_unconfigured_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(["git", "-C", str(vault), "config", "user.name", "Test"], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"], check=True
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            (vault / "wiki" / "hot.md").write_text("Changed memory\n", encoding="utf-8")
            (vault / ".obsidian" / "workspace.json").write_text("changed\n", encoding="utf-8")
            config_path = self.write_config(
                root,
                vault,
                auto_commit=True,
                commit_paths=["wiki", "projects", "daily", "inbox"],
            )
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "stop"],
                input="{}",
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {})
            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertIn("wiki/hot.md", committed)
            self.assertNotIn(".obsidian/workspace.json", committed)
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertIn(".obsidian/", status)

    def test_external_index_lock_is_preserved_and_commit_is_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            lock = vault / ".git" / "index.lock"
            lock.write_bytes(b"owned by another writer")
            before = lock.stat()
            head = self.git_stdout(vault, "rev-parse", "HEAD")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "GIT_LOCK_RETRY_SECONDS", 0.15),
            ):
                config, _ = MODULE.load_config()
                ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertFalse(ok)
            self.assertTrue(detail.startswith("deferred: "), detail)
            self.assertEqual(lock.read_bytes(), b"owned by another writer")
            self.assertEqual(lock.stat().st_ino, before.st_ino)
            self.assertEqual(self.git_stdout(vault, "rev-parse", "HEAD"), head)

    def test_index_lock_contention_retries_until_external_writer_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            lock = vault / ".git" / "index.lock"
            lock.touch()
            release = threading.Timer(0.25, lock.unlink)
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            release.start()
            try:
                ok, detail = MODULE.safe_commit_paths(config, config_path)
            finally:
                release.join()
            self.assertTrue(ok, detail)
            self.assertEqual(self.git_stdout(vault, "show", "HEAD:wiki/hot.md"), "new memory\n")
            self.assertFalse(lock.exists())

    def test_git_status_does_not_refresh_index_or_compete_for_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            vault = self.make_vault(Path(temp))
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").touch()
            index = vault / ".git" / "index"
            before = index.stat().st_mtime_ns
            lock = vault / ".git" / "index.lock"
            lock.write_bytes(b"external writer")
            result = MODULE.run_git(vault, ["status", "--porcelain"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(index.stat().st_mtime_ns, before)
            self.assertEqual(lock.read_bytes(), b"external writer")

    def test_repository_lock_coordinates_different_configs_and_releases_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            other_config_root = root / "other-config"
            other_config_root.mkdir()
            config_path = self.write_config(other_config_root, vault, commit_paths=["wiki"])
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import runpy,sys,time; from pathlib import Path; "
                 "m=runpy.run_path(sys.argv[1]); "
                 "lock=m['memory_commit_lock'](Path(sys.argv[2])); "
                 "lock.__enter__(); print('locked',flush=True); time.sleep(60)",
                 str(SCRIPT), str(vault)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                    config, _ = MODULE.load_config()
                ok, detail = MODULE.safe_commit_paths(config, config_path)
                self.assertFalse(ok)
                self.assertIn("another memory commit", detail)
            finally:
                holder.kill()
                holder.communicate(timeout=5)
            ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertTrue(ok, detail)
            self.assertEqual(self.git_stdout(vault, "show", "HEAD:wiki/hot.md"), "new memory\n")

    def wait_for_stop_status(self, config_path: Path) -> dict:
        status_path = MODULE.stop_status_path(config_path)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = MODULE.read_stop_status(status_path)
            if status is not None:
                return status
            time.sleep(0.05)
        self.fail("background memory commit never recorded a result")

    def test_locked_stop_returns_at_once_and_commits_in_the_background(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            config_path = self.write_config(
                root, vault, auto_commit=True, commit_paths=["wiki"], stop_wait_seconds=0.2
            )
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            with MODULE.memory_commit_lock(vault):
                started = time.monotonic()
                stopped = subprocess.run(
                    [sys.executable, str(SCRIPT), "stop"], input="{}", env=env,
                    text=True, capture_output=True, check=False, timeout=5,
                )
                elapsed = time.monotonic() - started
                explicit = subprocess.run(
                    [sys.executable, str(SCRIPT), "commit"], env=env,
                    text=True, capture_output=True, check=False, timeout=5,
                )
                self.assertIsNone(MODULE.read_stop_status(MODULE.stop_status_path(config_path)))
            self.assertEqual(stopped.returncode, 0)
            self.assertEqual(json.loads(stopped.stdout), {})
            self.assertLess(elapsed, 4)
            self.assertEqual(explicit.returncode, 1)
            self.assertIn("deferred:", explicit.stderr)
            status = self.wait_for_stop_status(config_path)
            self.assertTrue(status["ok"], status)
            self.assertEqual(self.git_stdout(vault, "show", "HEAD:wiki/hot.md"), "new memory\n")

    def run_stop_hook_with_unfinished_worker(self, config_path: Path) -> dict:
        unfinished = mock.Mock()
        unfinished.wait.side_effect = subprocess.TimeoutExpired("stop-commit", 0)
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
            mock.patch.object(MODULE, "spawn_stop_commit", return_value=unfinished),
            mock.patch.object(MODULE.sys, "stdin", io.StringIO("{}")),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(MODULE.stop_hook(), 0)
        return json.loads(stdout.getvalue())

    def test_stop_without_vault_access_leaves_the_shared_status_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            config_path = self.write_config(root, vault, auto_commit=True, commit_paths=["wiki"])
            status_path = MODULE.stop_status_path(config_path)
            earlier = {"run_id": "earlier", "ok": True, "detail": "vault is clean", "reported": False}
            MODULE.write_stop_status(status_path, earlier)
            spawn = mock.Mock()
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.os, "scandir", side_effect=PermissionError(1, "Operation not permitted")),
                mock.patch.object(MODULE, "spawn_stop_commit", spawn),
                mock.patch.object(MODULE.sys, "stdin", io.StringIO("{}")),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(MODULE.stop_hook(), 0)
            self.assertEqual(json.loads(stdout.getvalue()), {})
            spawn.assert_not_called()
            self.assertEqual(MODULE.read_stop_status(status_path), earlier)
            self.assertEqual(self.git_stdout(vault, "status", "--short", "wiki"), " M wiki/hot.md\n")

    def test_an_unfinished_run_reports_an_earlier_background_failure_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, auto_commit=True, stop_wait_seconds=0)
            status_path = MODULE.stop_status_path(config_path)
            MODULE.write_stop_status(
                status_path,
                {"run_id": "earlier", "ok": False, "detail": "git commit failed", "reported": False},
            )
            first = self.run_stop_hook_with_unfinished_worker(config_path)
            second = self.run_stop_hook_with_unfinished_worker(config_path)
            self.assertEqual(
                first["systemMessage"],
                "Earlier background Obsidian memory auto-commit failed: git commit failed",
            )
            self.assertEqual(second, {})
            self.assertTrue(MODULE.read_stop_status(status_path)["reported"])

    def test_a_background_commit_starts_its_git_budget_once_it_holds_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            held, release = threading.Event(), threading.Event()
            released_at: list[float] = []

            def hold_lock() -> None:
                with MODULE.memory_commit_lock(vault):
                    held.set()
                    release.wait(10)
                    released_at.append(time.monotonic())

            holder = threading.Thread(target=hold_lock)
            holder.start()
            self.assertTrue(held.wait(10))
            deadlines: list[float] = []
            original = MODULE.run_git

            def recorded_git(*args):
                if not deadlines:
                    threading.Timer(0.3, release.set).start()
                deadlines.append(MODULE.COMMIT_DEADLINE.get())
                return original(*args)

            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "run_git", side_effect=recorded_git),
            ):
                config, _ = MODULE.load_config()
                ok, detail = MODULE.safe_commit_paths(config, config_path, lock_wait=10)
            holder.join()
            self.assertTrue(ok, detail)
            self.assertGreaterEqual(
                min(deadlines[1:]), released_at[0] + MODULE.COMMIT_TIMEOUT_SECONDS
            )
            self.assertEqual(self.git_stdout(vault, "show", "HEAD:wiki/hot.md"), "new memory\n")

    def test_stop_wait_seconds_must_be_a_bounded_number(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for value in (-1, 21, True, "fast", None):
                with self.subTest(value=value):
                    config_path = self.write_config(root, vault, stop_wait_seconds=value)
                    with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                        with self.assertRaisesRegex(MODULE.ConfigurationError, "stop_wait_seconds"):
                            MODULE.load_config()

    def write_project_hot_vault(self, root: Path) -> Path:
        vault = self.make_vault(root)
        (vault / "projects" / "factorio-bot" / "journal").mkdir(parents=True)
        (vault / "wiki" / "hot.md").write_text(
            "---\ntype: hot\n---\n# Hot context\n\n"
            "## ARIA checkpoint\n- campaign step 3, see [[projects/factorio-bot/journal/today]]\n\n"
            "## Alpha release\nProject: alpha\n- alpha freeze\n\n"
            "## Shared\n- cross-project note\n",
            encoding="utf-8",
        )
        return vault

    def capsule_for(self, root: Path, vault: Path, cwd: Path | None) -> str:
        config_path = self.write_config(root, vault)
        with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
            config, _ = MODULE.load_config()
            return MODULE.bounded_context(config, str(cwd) if cwd else None)

    def test_project_owned_hot_sections_stay_out_of_other_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_project_hot_vault(root)
            elsewhere = self.capsule_for(root, vault, root / "work" / "service")
            self.assertIn("cross-project note", elsewhere)
            for hidden in ("campaign step 3", "alpha freeze"):
                self.assertNotIn(hidden, elsewhere)
            factorio = self.capsule_for(root, vault, root / "Claude" / "Factorio Bot" / "mod")
            self.assertIn("campaign step 3", factorio)
            self.assertNotIn("alpha freeze", factorio)
            alpha = self.capsule_for(root, vault, root / "code" / "Alpha")
            self.assertIn("alpha freeze", alpha)
            self.assertNotIn("campaign step 3", alpha)

    def test_project_ownership_follows_the_current_entry_and_real_project_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for folder in ("factorio-bot", "Media Manager", "ai"):
                (vault / "projects" / folder).mkdir()
            (vault / "wiki" / "hot.md").write_text(
                "# Hot context\n\n"
                "## Last updated\n2026-09-22: campaign step 3 [[projects/factorio-bot/journal/x]]. "
                "Prior: [[projects/ai/log]]\n\n"
                "## Alias\n- alias note [[projects/factorio-bot|ARIA]]\n\n"
                "## Relative\n- relative note [log](../projects/factorio-bot/journal/x.md)\n\n"
                "## Encoded\n- encoded note [plan](projects/Media%20Manager/plan.md)\n\n"
                "## Catalog\n- catalog note [[projects/_index]]\n\n"
                "## Retired\n- retired note [[projects/retired/README]]\n\n"
                "## Unknown marker\nProject: retired\n- unknown marker note\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, context_profile="full")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                elsewhere = MODULE.bounded_context(config, str(root / "work"))
                factorio = MODULE.bounded_context(config, str(root / "factorio-bot"))
            for hidden in ("campaign step 3", "alias note", "relative note", "encoded note"):
                self.assertNotIn(hidden, elsewhere)
            for shown in ("catalog note", "retired note", "unknown marker note"):
                self.assertIn(shown, elsewhere)
            for shown in ("campaign step 3", "alias note", "relative note"):
                self.assertIn(shown, factorio)
            self.assertNotIn("encoded note", factorio)

    def test_the_home_directory_never_selects_a_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            home = root / "alpha"
            with mock.patch.object(MODULE.Path, "home", return_value=home):
                self.assertIsNone(MODULE.session_project(vault, str(home)))
                self.assertIsNone(MODULE.session_project(vault, str(home / "work")))
                self.assertEqual(MODULE.session_project(vault, str(home / "code" / "Alpha")), "alpha")

    def test_a_project_hot_file_replaces_the_global_capsule_for_that_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_project_hot_vault(root)
            (vault / "projects" / "factorio-bot" / "hot.md").write_text(
                "---\ntype: hot\n---\n## Resume\n- tutorial 17 open\n", encoding="utf-8"
            )
            config_path = self.write_config(root, vault)
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            hook = json.dumps({"cwd": str(root / "Claude" / "Factorio Bot")})
            started = subprocess.run(
                [sys.executable, str(SCRIPT), "session-start"], input=hook, env=env,
                text=True, capture_output=True, check=True, timeout=10,
            )
            self.assertIn("## Active capsule (projects/factorio-bot/hot.md)", started.stdout)
            self.assertIn("tutorial 17 open", started.stdout)
            self.assertNotIn("cross-project note", started.stdout)
            elsewhere = self.capsule_for(root, vault, root / "work")
            self.assertNotIn("tutorial 17 open", elsewhere)

    def test_a_capsule_with_only_other_projects_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "hot.md").write_text(
                "# Hot context\n\n## Alpha release\nProject: alpha\n- alpha freeze\n",
                encoding="utf-8",
            )
            context = self.capsule_for(root, vault, root / "work")
            self.assertIn("│ (empty)", context)
            self.assertNotIn("Hot context", context)

    def write_route_vault(self, root: Path) -> Path:
        vault = self.make_vault(root)
        (vault / "wiki" / "hot.md").write_text(
            "# Hot context\n\n## Alpha release\nProject: alpha\n- alpha freeze\n",
            encoding="utf-8",
        )
        for index, name in enumerate(("alpha", "beta", "gamma", "delta")):
            folder = vault / "projects" / name
            folder.mkdir(parents=True, exist_ok=True)
            hot = folder / "hot.md"
            frontmatter = "---\nupdated: 2026-11-0%d\n---\n" % (index + 1) if name != "gamma" else ""
            hot.write_text(frontmatter + "- resume\n", encoding="utf-8")
            os.utime(hot, (1_700_000_000 + index * 86_400,) * 2)
        return vault

    def test_an_empty_global_capsule_falls_back_to_recent_project_routes(self) -> None:
        """Catches sessions outside a project receiving an empty capsule."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_route_vault(root)
            context = self.capsule_for(root, vault, root / "work")
        self.assertNotIn("│ (empty)", context)
        self.assertIn("projects/delta/hot.md (updated 2026-11-04)", context)
        self.assertIn("projects/gamma/hot.md (updated 2023-11-1", context)
        self.assertIn("projects/beta/hot.md (updated 2026-11-02)", context)
        self.assertNotIn("projects/alpha/hot.md", context)
        self.assertLess(
            context.index("projects/delta/hot.md"),
            context.index("projects/gamma/hot.md"),
        )
        self.assertNotIn("alpha freeze", context)

    def test_project_routes_stay_within_the_context_token_cap(self) -> None:
        """Catches the route list escaping the configured token budget."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_route_vault(root)
            config_path = self.write_config(root, vault, max_context_tokens=128)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                context = MODULE.bounded_context(config, str(root / "work"))
        self.assertLessEqual(MODULE.estimated_tokens(context), 128)
        self.assertIn("projects/delta/hot.md", context)

    def test_an_existing_capsule_is_not_replaced_by_routes(self) -> None:
        """Catches routes displacing a non-empty capsule."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_route_vault(root)
            (vault / "wiki" / "hot.md").write_text(
                "# Hot context\n\n## Now\n- shared note\n", encoding="utf-8"
            )
            context = self.capsule_for(root, vault, root / "work")
        self.assertIn("shared note", context)
        self.assertNotIn("recent project capsules", context)

    @unittest.skipIf(os.name == "nt", "POSIX Git signal cleanup")
    def test_timed_out_git_cleans_owned_locks_before_returning(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            head = self.git_stdout(vault, "rev-parse", "HEAD")
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            hook = vault / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/bin/sh\nexec sleep 10\n", encoding="utf-8")
            hook.chmod(0o755)
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "COMMIT_TIMEOUT_SECONDS", 0.5),
            ):
                config, _ = MODULE.load_config()
                started = time.monotonic()
                ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertFalse(ok)
            self.assertIn("timed out", detail)
            self.assertLess(time.monotonic() - started, 3)
            self.assertFalse((vault / ".git" / "index.lock").exists())
            self.assertEqual(list((vault / ".git").glob("next-index-*.lock")), [])
            self.assertEqual(self.git_stdout(vault, "rev-parse", "HEAD"), head)
            self.assertIsNone(MODULE.COMMIT_DEADLINE.get())
            hook.unlink()
            ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertTrue(ok, detail)

    @unittest.skipIf(os.name == "nt", "POSIX Git signal cleanup")
    def test_a_git_group_that_exits_during_timeout_cleanup_still_reports_the_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            hook = vault / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/bin/sh\nexec sleep 10\n", encoding="utf-8")
            hook.chmod(0o755)
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            signal_group = os.killpg

            def group_exits_first(group: int, number: int) -> None:
                signal_group(group, number)
                raise PermissionError(1, "Operation not permitted")

            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "COMMIT_TIMEOUT_SECONDS", 0.5),
                mock.patch.object(MODULE.os, "killpg", side_effect=group_exits_first),
            ):
                config, _ = MODULE.load_config()
                ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertFalse(ok)
            self.assertIn("timed out", detail)
            self.assertFalse((vault / ".git" / "index.lock").exists())

    def test_commit_timeout_budget_is_shared_across_git_commands(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            deadlines = []
            original = MODULE.run_git
            now = [time.monotonic()]
            clock = mock.Mock(wraps=time)
            clock.monotonic = lambda: now[0]

            def delayed_git(*args):
                deadlines.append(MODULE.COMMIT_DEADLINE.get())
                now[0] += MODULE.COMMIT_TIMEOUT_SECONDS * 0.6
                return original(*args)

            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "time", clock),
                mock.patch.object(MODULE, "run_git", side_effect=delayed_git),
            ):
                config, _ = MODULE.load_config()
                ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertFalse(ok)
            self.assertIn("timed out", detail)
            self.assertEqual(len(deadlines), 2)
            self.assertEqual(len(set(deadlines)), 1)
            self.assertIsNone(MODULE.COMMIT_DEADLINE.get())

    @unittest.skipIf(os.name == "nt", "POSIX host cancellation")
    def test_host_sigterm_stops_owned_git_before_releasing_repository_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            self.init_git_vault(vault)
            (vault / "wiki" / "hot.md").write_text("new memory\n", encoding="utf-8")
            hook = vault / ".git" / "hooks" / "pre-commit"
            marker = vault / ".git" / "interrupt-hook-started"
            hook.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$PPID\" > .git/interrupt-hook-started\nexec sleep 10\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            process = subprocess.Popen(
                [sys.executable, str(SCRIPT), "commit"],
                env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "pre-commit hook did not start")
                process.terminate()
                process.communicate(timeout=5)
                self.assertEqual(process.returncode, 128 + signal.SIGTERM)
                self.assertFalse((vault / ".git" / "index.lock").exists())
                self.assertEqual(list((vault / ".git").glob("next-index-*.lock")), [])
                git_pid = int(marker.read_text(encoding="utf-8").strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(git_pid, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
            hook.unlink()
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            previous = signal.getsignal(signal.SIGTERM)
            ok, detail = MODULE.safe_commit_paths(config, config_path)
            self.assertTrue(ok, detail)
            self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_explicit_commit_accepts_uppercase_markdown_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "explicit.MD"
            target.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            target.write_text("after\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(
                config, config_path, ["wiki/explicit.MD"]
            )

            self.assertTrue(ok, detail)
            self.assertEqual(
                self.git_stdout(vault, "show", "--name-only", "--format=").splitlines(),
                ["wiki/explicit.MD"],
            )

    def test_configured_commit_discovers_uppercase_markdown_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "configured.MD"
            target.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
            target.write_text("after\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(config, config_path)

            self.assertTrue(ok, detail)
            self.assertNotEqual(before, self.git_stdout(vault, "rev-parse", "HEAD").strip())
            self.assertEqual(
                self.git_stdout(vault, "show", "--name-only", "--format=").splitlines(),
                ["wiki/configured.MD"],
            )

    def test_explicit_commit_paths_commit_only_exact_markdown_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            first = vault / "wiki" / "exact-one.md"
            second = vault / "projects" / "alpha" / "exact-two.md"
            third = vault / "daily" / "uncommitted.md"
            private = vault / ".obsidian" / "workspace.json"
            for path in (first, second, third, private):
                path.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            for path in (first, second, third, private):
                path.write_text("changed\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "commit",
                    "--path",
                    "wiki/exact-one.md",
                    "--path",
                    "projects/alpha/exact-two.md",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.splitlines()
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                committed, ["projects/alpha/exact-two.md", "wiki/exact-one.md"]
            )
            self.assertEqual(staged, "")
            self.assertIn(" daily/uncommitted.md", status)
            self.assertIn(" .obsidian/workspace.json", status)

    def test_explicit_commit_preserves_unrelated_prestaged_index_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "target.md"
            staged_markdown = vault / "daily" / "staged.md"
            staged_non_markdown = vault / "projects" / "alpha" / "state.json"
            for path in (target, staged_markdown, staged_non_markdown):
                path.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            target.write_text("target change\n", encoding="utf-8")
            staged_markdown.write_text("staged Markdown change\n", encoding="utf-8")
            staged_non_markdown.write_text("staged JSON change\n", encoding="utf-8")
            unrelated = ("daily/staged.md", "projects/alpha/state.json")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", *unrelated], check=True
            )
            blobs_before = self.index_blobs(vault, *unrelated)
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(
                config, config_path, ["wiki/target.md"]
            )

            self.assertTrue(ok, detail)
            self.assertEqual(
                self.git_stdout(vault, "show", "--name-only", "--format=").splitlines(),
                ["wiki/target.md"],
            )
            self.assertEqual(blobs_before, self.index_blobs(vault, *unrelated))
            self.assertEqual(
                self.git_stdout(vault, "diff", "--cached", "--name-only").splitlines(),
                list(unrelated),
            )

    def test_configured_commit_preserves_unrelated_prestaged_index_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "configured.md"
            staged_markdown = vault / "daily" / "staged.md"
            staged_non_markdown = vault / "projects" / "alpha" / "state.json"
            for path in (target, staged_markdown, staged_non_markdown):
                path.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            target.write_text("configured change\n", encoding="utf-8")
            staged_markdown.write_text("staged Markdown change\n", encoding="utf-8")
            staged_non_markdown.write_text("staged JSON change\n", encoding="utf-8")
            unrelated = ("daily/staged.md", "projects/alpha/state.json")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", *unrelated], check=True
            )
            blobs_before = self.index_blobs(vault, *unrelated)
            config_path = self.write_config(
                root, vault, commit_paths=["wiki/configured.md"]
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(config, config_path)

            self.assertTrue(ok, detail)
            self.assertEqual(
                self.git_stdout(vault, "show", "--name-only", "--format=").splitlines(),
                ["wiki/configured.md"],
            )
            self.assertEqual(blobs_before, self.index_blobs(vault, *unrelated))
            self.assertEqual(
                self.git_stdout(vault, "diff", "--cached", "--name-only").splitlines(),
                list(unrelated),
            )

    def test_commit_validation_rejection_preserves_prestaged_index_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "target.md"
            invalid = vault / "wiki" / "state.json"
            staged_markdown = vault / "daily" / "staged.md"
            staged_non_markdown = vault / "projects" / "alpha" / "state.json"
            for path in (target, invalid, staged_markdown, staged_non_markdown):
                path.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            target.write_text("target change\n", encoding="utf-8")
            invalid.write_text("invalid change\n", encoding="utf-8")
            staged_markdown.write_text("staged Markdown change\n", encoding="utf-8")
            staged_non_markdown.write_text("staged JSON change\n", encoding="utf-8")
            unrelated = ("daily/staged.md", "projects/alpha/state.json")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", *unrelated], check=True
            )
            blobs_before = self.index_blobs(vault, *unrelated)
            head_before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(
                config, config_path, ["wiki/target.md", "wiki/state.json"]
            )

            self.assertFalse(ok)
            self.assertIn("Markdown", detail)
            self.assertEqual(
                head_before, self.git_stdout(vault, "rev-parse", "HEAD").strip()
            )
            self.assertEqual(blobs_before, self.index_blobs(vault, *unrelated))
            self.assertEqual(
                self.git_stdout(vault, "diff", "--cached", "--name-only").splitlines(),
                list(unrelated),
            )

    def test_explicit_commit_paths_reject_invalid_overrides_before_staging(self) -> None:
        cases = (
            ("duplicate normalized path", ["wiki/valid.md", "wiki/./valid.md"]),
            ("non-markdown path", ["wiki/state.json"]),
            ("private raw path", [".raw/source.md"]),
            ("symlink to private raw path", ["wiki/public-link.md"]),
        )
        for label, paths in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                valid = vault / "wiki" / "valid.md"
                raw = vault / ".raw" / "source.md"
                valid.write_text("before\n", encoding="utf-8")
                raw.parent.mkdir()
                raw.write_text("before\n", encoding="utf-8")
                os.symlink("../.raw/source.md", vault / "wiki" / "public-link.md")
                subprocess.run(["git", "init", "-q", str(vault)], check=True)
                subprocess.run(
                    ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
                )
                subprocess.run(
                    ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                    check=True,
                )
                subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
                subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

                valid.write_text("changed\n", encoding="utf-8")
                raw.write_text("changed\n", encoding="utf-8")
                config_path = self.write_config(root, vault, commit_paths=["wiki"])
                before = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                command = [sys.executable, str(SCRIPT), "commit"]
                for path in paths:
                    command.extend(["--path", path])

                result = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )

                after = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                staged = subprocess.run(
                    ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("unrecognized arguments", result.stderr)
                self.assertEqual(before, after)
                self.assertEqual(staged, "")

    def test_explicit_commit_resolution_errors_preserve_head_and_index(self) -> None:
        cases = (
            ("NUL", ["wiki/target\0.md"], None),
            ("OSError", ["wiki/target.md"], OSError("mocked resolution failure")),
            (
                "RuntimeError",
                ["wiki/target.md"],
                RuntimeError("mocked symlink loop"),
            ),
            ("ValueError", ["wiki/target.md"], ValueError("mocked invalid path")),
        )
        for label, explicit_paths, failure in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                target = vault / "wiki" / "target.md"
                staged = vault / "daily" / "already-staged.md"
                target.write_text("before\n", encoding="utf-8")
                staged.write_text("before\n", encoding="utf-8")
                self.init_git_vault(vault)
                target.write_text("target change\n", encoding="utf-8")
                staged.write_text("staged change\n", encoding="utf-8")
                subprocess.run(
                    ["git", "-C", str(vault), "add", "--", "daily/already-staged.md"],
                    check=True,
                )
                config_path = self.write_config(root, vault, commit_paths=["wiki"])
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                head_before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
                blobs_before = self.index_blobs(vault, "daily/already-staged.md")

                try:
                    if failure is None:
                        ok, detail = MODULE.safe_commit_paths(
                            config, config_path, explicit_paths
                        )
                    else:
                        with mock.patch.object(
                            MODULE.Path, "resolve", side_effect=failure
                        ):
                            ok, detail = MODULE.safe_commit_paths(
                                config, config_path, explicit_paths
                            )
                except (OSError, RuntimeError, ValueError) as exc:
                    self.fail(f"untrusted path resolution escaped: {exc}")

                self.assertFalse(ok)
                self.assertLessEqual(len(detail), 600)
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD").strip()
                )
                self.assertEqual(
                    blobs_before, self.index_blobs(vault, "daily/already-staged.md")
                )

    def test_configured_status_resolution_errors_preserve_head_and_index(self) -> None:
        for failure_type in (OSError, RuntimeError, ValueError):
            with (
                self.subTest(failure=failure_type.__name__),
                tempfile.TemporaryDirectory() as temp,
            ):
                root = Path(temp)
                vault = self.make_vault(root)
                target = vault / "wiki" / "target.md"
                staged = vault / "daily" / "already-staged.md"
                target.write_text("before\n", encoding="utf-8")
                staged.write_text("before\n", encoding="utf-8")
                self.init_git_vault(vault)
                target.write_text("target change\n", encoding="utf-8")
                staged.write_text("staged change\n", encoding="utf-8")
                subprocess.run(
                    ["git", "-C", str(vault), "add", "--", "daily/already-staged.md"],
                    check=True,
                )
                config_path = self.write_config(root, vault, commit_paths=["wiki"])
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                head_before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
                blobs_before = self.index_blobs(vault, "daily/already-staged.md")
                real_resolve = MODULE.Path.resolve

                def resolve_or_fail(path: Path, *args: object, **kwargs: object) -> Path:
                    if path.name == "target.md":
                        raise failure_type("mocked status-path resolution failure")
                    return real_resolve(path, *args, **kwargs)

                try:
                    with mock.patch.object(
                        MODULE.Path,
                        "resolve",
                        autospec=True,
                        side_effect=resolve_or_fail,
                    ):
                        ok, detail = MODULE.safe_commit_paths(config, config_path)
                except (OSError, RuntimeError, ValueError) as exc:
                    self.fail(f"status-derived path resolution escaped: {exc}")

                self.assertFalse(ok)
                self.assertLessEqual(len(detail), 600)
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD").strip()
                )
                self.assertEqual(
                    blobs_before, self.index_blobs(vault, "daily/already-staged.md")
                )

    def test_explicit_commit_symlink_loop_fails_closed_before_staging(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            staged = vault / "daily" / "already-staged.md"
            staged.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            staged.write_text("staged change\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", "daily/already-staged.md"],
                check=True,
            )
            os.symlink("loop", vault / "wiki" / "loop")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            head_before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
            blobs_before = self.index_blobs(vault, "daily/already-staged.md")
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "commit",
                    "--path",
                    "wiki/loop/note.md",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertLessEqual(len(result.stderr), 700)
            self.assertEqual(
                head_before, self.git_stdout(vault, "rev-parse", "HEAD").strip()
            )
            self.assertEqual(blobs_before, self.index_blobs(vault, "daily/already-staged.md"))

    def test_stop_resolution_error_emits_valid_bounded_json_and_preserves_index(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            staged = vault / "daily" / "already-staged.md"
            staged.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            staged.write_text("staged change\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", "daily/already-staged.md"],
                check=True,
            )
            config_path = self.write_config(
                root,
                vault,
                auto_commit=True,
                commit_paths=["wiki/unsafe\0.MD"],
            )
            head_before = self.git_stdout(vault, "rev-parse", "HEAD").strip()
            blobs_before = self.index_blobs(vault, "daily/already-staged.md")
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "stop"],
                input="{}",
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            payload = json.loads(result.stdout)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("systemMessage", payload)
            self.assertLessEqual(len(payload["systemMessage"]), 700)
            self.assertEqual(
                head_before, self.git_stdout(vault, "rev-parse", "HEAD").strip()
            )
            self.assertEqual(blobs_before, self.index_blobs(vault, "daily/already-staged.md"))

    def test_explicit_commit_paths_reject_git_pathspec_magic_before_staging(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            private = vault / ".raw" / "source.md"
            private.parent.mkdir()
            private.write_text("private change\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "commit",
                    "--path",
                    ":(glob).raw/*.md",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("exact tracked Markdown file", result.stderr)
            self.assertEqual(before, after)
            self.assertEqual(staged, "")

    def test_auto_commit_rejects_private_configured_paths_before_staging(self) -> None:
        hostile_paths = [
            ".raw",
            ".obsidian",
            ".git",
            "projects/factorio-bot/.raw",
            "projects/factorio-bot/.ObSiDiAn",
        ]
        for hostile in hostile_paths:
            with self.subTest(hostile=hostile), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                (vault / "wiki" / "log.md").write_text("before\n", encoding="utf-8")
                private_target = vault / hostile / "secret.md"
                if hostile == ".git":
                    private_target = vault / ".git" / "private-memory"
                else:
                    private_target.parent.mkdir(parents=True, exist_ok=True)
                    private_target.write_text("before\n", encoding="utf-8")
                subprocess.run(["git", "init", "-q", str(vault)], check=True)
                subprocess.run(
                    ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
                )
                subprocess.run(
                    ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                    check=True,
                )
                subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
                subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

                (vault / "wiki" / "log.md").write_text("allowed change\n", encoding="utf-8")
                private_target.write_text("private change\n", encoding="utf-8")
                config_path = self.write_config(
                    root,
                    vault,
                    auto_commit=True,
                    commit_paths=["wiki/log.md", hostile],
                )
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                before = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout

                ok, detail = MODULE.safe_commit_paths(config, config_path)

                after = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                staged = subprocess.run(
                    ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                self.assertFalse(ok)
                self.assertIn(hostile, detail)
                self.assertEqual(before, after)
                self.assertEqual(staged, "")

    def test_auto_commit_rejects_symlink_to_private_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "log.md").write_text("before\n", encoding="utf-8")
            (vault / ".raw").mkdir()
            (vault / ".raw" / "secret.md").write_text("before\n", encoding="utf-8")
            os.symlink("../.raw", vault / "wiki" / "private-link")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            (vault / "wiki" / "log.md").write_text("allowed change\n", encoding="utf-8")
            (vault / ".raw" / "secret.md").write_text("private change\n", encoding="utf-8")
            config_path = self.write_config(
                root,
                vault,
                auto_commit=True,
                commit_paths=["wiki/log.md", "wiki/private-link"],
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout

            ok, detail = MODULE.safe_commit_paths(config, config_path)

            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertFalse(ok)
            self.assertIn("wiki/private-link", detail)
            self.assertEqual(before, after)
            self.assertEqual(staged, "")

    def test_auto_commit_accepts_exact_public_markdown_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            readme = vault / "projects" / "factorio-bot" / "README.md"
            readme.parent.mkdir(parents=True)
            readme.write_text("before\n", encoding="utf-8")
            log = vault / "wiki" / "log.md"
            log.write_text("before\n", encoding="utf-8")
            workspace = vault / ".obsidian" / "workspace.json"
            workspace.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            readme.write_text("readme change\n", encoding="utf-8")
            log.write_text("log change\n", encoding="utf-8")
            workspace.write_text("private change\n", encoding="utf-8")
            config_path = self.write_config(
                root,
                vault,
                auto_commit=True,
                commit_paths=["projects/factorio-bot/README.md", "wiki/log.md"],
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()

            ok, detail = MODULE.safe_commit_paths(config, config_path)

            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.splitlines()
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain", "--", ".obsidian"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertTrue(ok, detail)
            self.assertEqual(
                committed, ["projects/factorio-bot/README.md", "wiki/log.md"]
            )
            self.assertEqual(staged, "")
            self.assertIn(" .obsidian/workspace.json", status)

    def test_configured_directory_cannot_commit_nested_private_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            public = vault / "projects" / "alpha" / "public.md"
            private = vault / "projects" / "alpha" / ".private" / "secret.md"
            public.write_text("before\n", encoding="utf-8")
            private.parent.mkdir()
            private.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            public.write_text("public change\n", encoding="utf-8")
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            private.write_text("private change\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["projects"])
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "commit"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.splitlines()
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(result.returncode, 0, result.stderr)
            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertNotEqual(before, after, result.stdout + result.stderr)
            self.assertEqual(committed, ["projects/alpha/public.md"])
            self.assertEqual(staged, "")
            self.assertIn("projects/alpha/.private/secret.md", status)

    def test_configured_directories_commit_markdown_changes_deletions_and_inbox(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            changed = vault / "projects" / "alpha" / "changed.md"
            deleted = vault / "projects" / "alpha" / "deleted.md"
            non_markdown = vault / "projects" / "alpha" / "state.json"
            inbox = vault / "inbox" / "capture.md"
            for path in (changed, deleted, non_markdown, inbox):
                path.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            changed.write_text("changed\n", encoding="utf-8")
            deleted.unlink()
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            non_markdown.write_text("changed\n", encoding="utf-8")
            inbox.write_text("captured\n", encoding="utf-8")
            (vault / "projects" / "alpha" / "new.md").write_text(
                "new\n", encoding="utf-8"
            )
            config_path = self.write_config(
                root, vault, commit_paths=["projects", "inbox"]
            )
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "commit"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.splitlines()
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(result.returncode, 0, result.stderr)
            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertNotEqual(before, after, result.stdout + result.stderr)
            self.assertEqual(
                committed,
                [
                    "inbox/capture.md",
                    "projects/alpha/changed.md",
                    "projects/alpha/deleted.md",
                    "projects/alpha/new.md",
                ],
            )
            self.assertEqual(staged, "")
            self.assertIn("projects/alpha/state.json", status)

    def test_explicit_commit_rejects_markdown_directory_before_staging(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            nested = vault / "wiki" / "bundle.md" / "nested.md"
            nested.parent.mkdir()
            nested.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            nested.write_text("changed\n", encoding="utf-8")
            config_path = self.write_config(root, vault, commit_paths=["wiki"])
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "commit",
                    "--path",
                    "wiki/bundle.md",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            staged = subprocess.run(
                ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("file", result.stderr.casefold())
            self.assertEqual(before, after)
            self.assertEqual(staged, "")

    def test_explicit_commit_absent_paths_require_exact_tracked_markdown_file(
        self,
    ) -> None:
        cases = (
            (
                "deleted directory-like prefix",
                "wiki/bundle.md",
                (
                    "wiki/bundle.md/.private/secret.md",
                    "wiki/bundle.md/nested.md",
                    "wiki/bundle.md/state.json",
                ),
                "delete",
                None,
            ),
            (
                "deleted exact Markdown file",
                "wiki/deleted.md",
                ("wiki/deleted.md",),
                "delete",
                ("wiki/deleted.md",),
            ),
            (
                "never-tracked missing Markdown file",
                "wiki/missing.md",
                (),
                "none",
                None,
            ),
            (
                "new exact Markdown file",
                "wiki/new.md",
                (),
                "create",
                ("wiki/new.md",),
            ),
        )
        for label, explicit_path, initial_paths, mutation, expected_commit in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                for relative in initial_paths:
                    path = vault / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("before\n", encoding="utf-8")
                subprocess.run(["git", "init", "-q", str(vault)], check=True)
                subprocess.run(
                    ["git", "-C", str(vault), "config", "user.name", "Test"],
                    check=True,
                )
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(vault),
                        "config",
                        "user.email",
                        "test@example.com",
                    ],
                    check=True,
                )
                subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
                subprocess.run(
                    ["git", "-C", str(vault), "commit", "-qm", "initial"],
                    check=True,
                )

                if mutation == "delete":
                    for relative in initial_paths:
                        (vault / relative).unlink()
                    for directory in sorted(
                        {
                            (vault / relative).parent
                            for relative in initial_paths
                            if (vault / relative).parent != vault / "wiki"
                        },
                        key=lambda path: len(path.parts),
                        reverse=True,
                    ):
                        directory.rmdir()
                elif mutation == "create":
                    (vault / explicit_path).write_text("new\n", encoding="utf-8")

                config_path = self.write_config(root, vault, commit_paths=["wiki"])
                before = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout.strip()
                env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

                result = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT),
                        "commit",
                        "--path",
                        explicit_path,
                    ],
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )

                after = subprocess.run(
                    ["git", "-C", str(vault), "rev-parse", "HEAD"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout.strip()
                staged = subprocess.run(
                    ["git", "-C", str(vault), "diff", "--cached", "--name-only"],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                committed = subprocess.run(
                    ["git", "-C", str(vault), "diff", "--name-only", before, after],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout.splitlines()
                if expected_commit is None:
                    self.assertEqual(before, after, committed)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("exact tracked Markdown file", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotEqual(before, after)
                    self.assertEqual(committed, list(expected_commit))
                self.assertEqual(staged, "")

    def test_commit_help_describes_configured_and_exact_path_modes(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("configured", result.stdout)
        self.assertIn("repeat --path", result.stdout)

    def test_commit_without_path_uses_configured_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            configured = vault / "wiki" / "configured.md"
            unconfigured = vault / "daily" / "unconfigured.md"
            configured.write_text("before\n", encoding="utf-8")
            unconfigured.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.name", "Test"], check=True
            )
            subprocess.run(
                ["git", "-C", str(vault), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
            subprocess.run(["git", "-C", str(vault), "commit", "-qm", "initial"], check=True)

            configured.write_text("configured change\n", encoding="utf-8")
            before = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            unconfigured.write_text("unconfigured change\n", encoding="utf-8")
            config_path = self.write_config(
                root, vault, commit_paths=["wiki/configured.md"]
            )
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "commit"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

            committed = subprocess.run(
                ["git", "-C", str(vault), "show", "--name-only", "--format="],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.splitlines()
            status = subprocess.run(
                ["git", "-C", str(vault), "status", "--porcelain"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(result.returncode, 0, result.stderr)
            after = subprocess.run(
                ["git", "-C", str(vault), "rev-parse", "HEAD"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            self.assertNotEqual(before, after)
            self.assertEqual(committed, ["wiki/configured.md"])
            self.assertIn("daily/unconfigured.md", status)

    def test_recall_eval_suite_accepts_strict_schema_and_returns_frozen_cases(
        self,
    ) -> None:
        """Catches schema drift, query/scope normalization, and mutable cases."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "recall-evals.json"
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {
                                "id": "current-decision",
                                "query": "  portable   provider\n boundary  ",
                                "mode": "hybrid",
                                "provider": "auto",
                                "scope": "/projects/alpha/",
                                "expected_paths": ["projects/alpha/current.md"],
                                "any_of_paths": ["projects/alpha/alternative.md"],
                                "forbidden_paths": ["projects/alpha/old.md"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                cases = MODULE.load_recall_eval_suite(fixture, config)

            self.assertEqual(len(cases), 1)
            case = cases[0]
            self.assertEqual(case.query, "portable provider boundary")
            self.assertEqual(case.scope, "projects/alpha")
            self.assertIsNone(case.top)
            self.assertIsNone(case.max_tokens)
            self.assertFalse(case.allow_degraded)
            self.assertEqual(case.expected_paths, ("projects/alpha/current.md",))
            with self.assertRaises(AttributeError):
                case.id = "changed"  # type: ignore[misc]

    def test_recall_eval_case_ids_use_opaque_label_grammar(self) -> None:
        """Catches paths or free-form text in IDs that reports emit verbatim."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "recall-evals.json"
            base_case = {
                "query": "needle",
                "mode": "fast",
                "provider": "native",
                "expected_paths": [],
                "any_of_paths": [],
                "forbidden_paths": [],
            }
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                fixture.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "cases": [
                                {"id": "release.case-1_alpha", **base_case}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                cases = MODULE.load_recall_eval_suite(fixture, config)
                self.assertEqual(cases[0].id, "release.case-1_alpha")

                for case_id in (
                    "/private/suite.json",
                    "C:\\Users\\private\\suite.json",
                    "projects/private.md",
                    "../private",
                    "operator private label",
                ):
                    with self.subTest(case_id=case_id):
                        fixture.write_text(
                            json.dumps(
                                {
                                    "schema_version": 1,
                                    "cases": [{"id": case_id, **base_case}],
                                }
                            ),
                            encoding="utf-8",
                        )
                        with self.assertRaises(MODULE.EvaluationError) as raised:
                            MODULE.load_recall_eval_suite(fixture, config)
                        self.assertEqual(
                            str(raised.exception), "case 1 field 'id' is invalid"
                        )

    def test_recall_eval_fixture_rejects_non_boolean_sensitive_access(self) -> None:
        """Catches truthy strings widening sensitive evaluation recall."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "invalid-sensitive.json"
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {
                                "id": "invalid-sensitive",
                                "query": "private rule",
                                "mode": "fast",
                                "provider": "native",
                                "scope": "projects/alpha/private",
                                "include_sensitive": "false",
                                "expected_paths": [],
                                "any_of_paths": [],
                                "forbidden_paths": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                with self.assertRaises(MODULE.EvaluationError) as raised:
                    MODULE.load_recall_eval_suite(fixture, config)
            self.assertIn("include_sensitive", str(raised.exception))

    def test_recall_eval_fixture_rejects_every_malformed_schema_boundary(
        self,
    ) -> None:
        """Catches fail-open fixture parsing at every documented boundary."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "projects" / "alpha" / "escape").symlink_to(root)
            config_path = self.write_config(root, vault)
            fixture = root / "invalid.json"
            valid_case = {
                "id": "valid",
                "query": "needle",
                "mode": "fast",
                "provider": "native",
                "scope": "projects/alpha",
                "expected_paths": ["projects/alpha/current.md"],
                "any_of_paths": [],
                "forbidden_paths": [],
                "allow_degraded": False,
            }

            def case_with(**updates: object) -> dict[str, object]:
                item = dict(valid_case)
                item.update(updates)
                return item

            malformed: list[tuple[str, object]] = [
                ("top-level-object", []),
                ("top-level-keys", {"schema_version": 1, "cases": [valid_case], "extra": 1}),
                ("schema-version", {"schema_version": 2, "cases": [valid_case]}),
                ("schema-version-type", {"schema_version": True, "cases": [valid_case]}),
                ("cases-type", {"schema_version": 1, "cases": {}}),
                ("cases-empty", {"schema_version": 1, "cases": []}),
                ("cases-bounded", {"schema_version": 1, "cases": [valid_case] * 201}),
                ("case-object", {"schema_version": 1, "cases": ["not-an-object"]}),
                ("required-field", {"schema_version": 1, "cases": [{key: value for key, value in valid_case.items() if key != "query"}]}),
                ("case-keys", {"schema_version": 1, "cases": [case_with(unexpected=True)]}),
                ("id-type", {"schema_version": 1, "cases": [case_with(id=7)]}),
                ("id-empty", {"schema_version": 1, "cases": [case_with(id="   ")]}),
                ("id-length", {"schema_version": 1, "cases": [case_with(id="i" * 121)]}),
                ("duplicate-id", {"schema_version": 1, "cases": [valid_case, valid_case]}),
                ("query-type", {"schema_version": 1, "cases": [case_with(query=7)]}),
                ("query-empty", {"schema_version": 1, "cases": [case_with(query=" \n ")]}),
                ("query-length", {"schema_version": 1, "cases": [case_with(query="q" * 1001)]}),
                ("mode", {"schema_version": 1, "cases": [case_with(mode="slow")]}),
                ("provider", {"schema_version": 1, "cases": [case_with(provider="cloud")]}),
                ("scope-parent", {"schema_version": 1, "cases": [case_with(scope="../outside")]}),
                ("scope-private", {"schema_version": 1, "cases": [case_with(scope="projects/.raw")]}),
                ("scope-root", {"schema_version": 1, "cases": [case_with(scope="outside")]}),
                ("scope-symlink", {"schema_version": 1, "cases": [case_with(scope="projects/alpha/escape")]}),
                ("top-low", {"schema_version": 1, "cases": [case_with(top=0)]}),
                ("top-high", {"schema_version": 1, "cases": [case_with(top=21)]}),
                ("top-bool", {"schema_version": 1, "cases": [case_with(top=True)]}),
                ("tokens-low", {"schema_version": 1, "cases": [case_with(max_tokens=63)]}),
                ("tokens-high", {"schema_version": 1, "cases": [case_with(max_tokens=4001)]}),
                ("tokens-bool", {"schema_version": 1, "cases": [case_with(max_tokens=False)]}),
                ("allow-degraded", {"schema_version": 1, "cases": [case_with(allow_degraded="false")]}),
                ("include-sensitive", {"schema_version": 1, "cases": [case_with(include_sensitive="false")]}),
                ("paths-type", {"schema_version": 1, "cases": [case_with(expected_paths="projects/alpha/current.md")]}),
                ("path-item-type", {"schema_version": 1, "cases": [case_with(expected_paths=[7])]}),
                ("path-empty", {"schema_version": 1, "cases": [case_with(expected_paths=[""])]}),
                ("path-count", {"schema_version": 1, "cases": [case_with(expected_paths=[f"projects/alpha/{index}.md" for index in range(21)])]}),
                ("path-length", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/alpha/" + "p" * 1000 + ".md"])]}),
                ("path-duplicate", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/alpha/current.md", "projects/alpha/current.md"])]}),
                ("path-extension", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/alpha/current.txt"])]}),
                ("path-absolute", {"schema_version": 1, "cases": [case_with(expected_paths=[str(root / "secret.md")])]}),
                ("path-parent", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/../secret.md"])]}),
                ("path-private", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/.raw/secret.md"])]}),
                ("path-root", {"schema_version": 1, "cases": [case_with(expected_paths=["outside/secret.md"])]}),
                ("path-scope", {"schema_version": 1, "cases": [case_with(expected_paths=["wiki/secret.md"])]}),
                ("path-symlink", {"schema_version": 1, "cases": [case_with(expected_paths=["projects/alpha/escape/secret.md"])]}),
            ]

            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                for label, payload in malformed:
                    with self.subTest(label=label):
                        fixture.write_text(json.dumps(payload), encoding="utf-8")
                        with self.assertRaises(MODULE.EvaluationError) as raised:
                            MODULE.load_recall_eval_suite(fixture, config)
                        message = str(raised.exception)
                        self.assertNotIn(str(root), message)
                        self.assertNotIn("q" * 1001, message)

    def test_recall_eval_fixture_rejects_unknown_fields_and_unsafe_paths(self) -> None:
        """Catches fixtures that combine extension fields with private paths."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "invalid.json"
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {
                                "id": "unsafe",
                                "query": "x",
                                "mode": "fast",
                                "provider": "native",
                                "expected_paths": [".raw/secret.md"],
                                "any_of_paths": [],
                                "forbidden_paths": [],
                                "unexpected": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                with self.assertRaises(MODULE.EvaluationError) as raised:
                    MODULE.load_recall_eval_suite(fixture, config)
            self.assertIn("unsafe", str(raised.exception))
            self.assertIn("keys", str(raised.exception))

    def test_recall_evaluator_checks_paths_degradation_and_hides_bodies(self) -> None:
        """Catches expectation/degradation/token drift and private output leaks."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "recall-evals.json"
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {
                                "id": "passing",
                                "query": "SECRET PASSING QUERY",
                                "mode": "hybrid",
                                "provider": "auto",
                                "scope": "projects/alpha",
                                "include_sensitive": True,
                                "top": 3,
                                "max_tokens": 900,
                                "expected_paths": ["projects/alpha/current.md"],
                                "any_of_paths": ["projects/alpha/current.md"],
                                "forbidden_paths": ["projects/alpha/old.md"],
                                "allow_degraded": False,
                            },
                            {
                                "id": "failing",
                                "query": "SECRET FAILING QUERY",
                                "mode": "semantic",
                                "provider": "auto",
                                "scope": "projects/alpha",
                                "top": 2,
                                "max_tokens": 900,
                                "expected_paths": ["projects/alpha/missing.md"],
                                "any_of_paths": ["projects/alpha/alternative.md"],
                                "forbidden_paths": ["projects/alpha/old.md"],
                                "allow_degraded": False,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            payloads = iter(
                [
                    {
                        "provider": "qmd",
                        "requested_provider": "auto",
                        "mode": "hybrid",
                        "requested_mode": "hybrid",
                        "degraded": False,
                        "results": [
                            {
                                "path": "projects/alpha/current.md",
                                "title": "SECRET TITLE",
                                "snippet": "SECRET SNIPPET AND NOTE BODY",
                                "body": "SECRET BODY FIELD",
                            }
                        ],
                        "results_estimated_tokens": 42,
                        "result_token_limit": 900,
                        "filtered_stale": 2,
                        "filtered_sensitive": 3,
                    },
                    {
                        "provider": "native",
                        "requested_provider": "auto",
                        "mode": "fast",
                        "requested_mode": "semantic",
                        "degraded": True,
                        "results": [{"path": "projects/alpha/old.md"}],
                        "results_estimated_tokens": 901,
                        "result_token_limit": 900,
                        "filtered_stale": 0,
                        "filtered_sensitive": 1,
                    },
                ]
            )
            calls: list[tuple[object, ...]] = []

            def runner(*args: object, **kwargs: object) -> dict[str, object]:
                calls.append((*args, kwargs))
                return next(payloads)

            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE.time,
                    "perf_counter",
                    side_effect=[1.0, 1.012, 2.0, 2.020],
                ),
            ):
                config, _ = MODULE.load_config()
                cases = MODULE.load_recall_eval_suite(fixture, config)
                report = MODULE.evaluate_recall_cases(
                    config,
                    cases,
                    recall_runner=runner,
                )

            self.assertEqual(len(calls), 2)
            self.assertIs(calls[0][0], config)
            self.assertEqual(
                calls[0][1:6],
                ("SECRET PASSING QUERY", "hybrid", 3, 900, False),
            )
            self.assertEqual(
                calls[0][6],
                {
                    "provider": "auto",
                    "scope": "projects/alpha",
                    "include_sensitive": True,
                },
            )
            self.assertEqual(report["summary"]["passed"], 1)
            self.assertEqual(report["summary"]["failed"], 1)
            self.assertEqual(report["summary"]["median_elapsed_ms"], 16.0)
            self.assertEqual(report["summary"]["median_result_tokens"], 471.5)
            self.assertEqual(report["cases"][0]["paths"], ["projects/alpha/current.md"])
            self.assertEqual(report["cases"][0]["filtered_sensitive"], 3)
            self.assertEqual(
                report["cases"][1]["reasons"],
                [
                    "missing-expected",
                    "missing-any-of",
                    "forbidden-returned",
                    "unexpected-degradation",
                    "token-limit-exceeded",
                ],
            )
            encoded = json.dumps(report)
            for secret in (
                "SECRET PASSING QUERY",
                "SECRET FAILING QUERY",
                "SECRET TITLE",
                "SECRET SNIPPET AND NOTE BODY",
                "SECRET BODY FIELD",
            ):
                self.assertNotIn(secret, encoded)

    def test_recall_evaluator_allows_explicitly_declared_degradation(self) -> None:
        """Catches treating allowed provider fallback as a failed case."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "allowed-degradation.json"
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {
                                "id": "fallback-is-allowed",
                                "query": "PRIVATE ALLOWED QUERY",
                                "mode": "semantic",
                                "provider": "auto",
                                "expected_paths": [],
                                "any_of_paths": [],
                                "forbidden_paths": [],
                                "allow_degraded": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "provider": "native",
                "requested_provider": "auto",
                "mode": "fast",
                "requested_mode": "semantic",
                "degraded": True,
                "results": [],
                "results_estimated_tokens": 0,
                "result_token_limit": 900,
                "filtered_stale": 0,
                "filtered_sensitive": 0,
            }
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                cases = MODULE.load_recall_eval_suite(fixture, config)
                report = MODULE.evaluate_recall_cases(
                    config,
                    cases,
                    recall_runner=lambda *_args, **_kwargs: payload,
                )
        self.assertTrue(report["ok"])
        self.assertEqual(report["cases"][0]["reasons"], [])
        self.assertTrue(report["cases"][0]["degraded"])
        self.assertNotIn("PRIVATE ALLOWED QUERY", json.dumps(report))

    def test_recall_evaluator_rejects_incoherent_provider_mode_transitions(
        self,
    ) -> None:
        """Catches impossible effective providers, modes, and fallback flags."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            transitions = (
                ("auto-effective", "auto", "fast", "auto", "fast", False),
                ("explicit-native-changed", "native", "fast", "qmd", "fast", False),
                ("explicit-qmd-changed", "qmd", "fast", "native", "fast", True),
                ("unmarked-mode-change", "qmd", "hybrid", "qmd", "fast", False),
                ("native-semantic", "native", "semantic", "native", "semantic", True),
                ("qmd-mode-change", "qmd", "hybrid", "qmd", "fast", True),
                ("native-false-degradation", "native", "fast", "native", "fast", True),
                ("qmd-false-degradation", "qmd", "fast", "qmd", "fast", True),
                ("auto-qmd-false-degradation", "auto", "fast", "qmd", "fast", True),
            )
            for (
                case_id,
                requested_provider,
                requested_mode,
                effective_provider,
                effective_mode,
                degraded,
            ) in transitions:
                with self.subTest(case_id=case_id):
                    case = MODULE.RecallEvalCase(
                        id=case_id,
                        query="PRIVATE TRANSITION QUERY",
                        mode=requested_mode,
                        provider=requested_provider,
                        scope=None,
                        top=3,
                        max_tokens=900,
                        expected_paths=(),
                        any_of_paths=(),
                        forbidden_paths=(),
                        allow_degraded=True,
                    )
                    payload = {
                        "provider": effective_provider,
                        "requested_provider": requested_provider,
                        "mode": effective_mode,
                        "requested_mode": requested_mode,
                        "degraded": degraded,
                        "results": [],
                        "results_estimated_tokens": 0,
                        "result_token_limit": 900,
                        "filtered_stale": 0,
                        "filtered_sensitive": 0,
                    }
                    report = MODULE.evaluate_recall_cases(
                        config,
                        [case],
                        recall_runner=lambda *_args, **_kwargs: payload,
                    )
                    self.assertEqual(
                        report["cases"][0]["reasons"],
                        ["recall-error"],
                    )
                    self.assertNotIn("PRIVATE TRANSITION QUERY", json.dumps(report))

    def test_recall_evaluator_preserves_valid_provider_mode_transitions(self) -> None:
        """Catches rejection of real explicit-native and auto fallback payloads."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()

            transitions = (
                ("explicit-native", "native", "semantic", "native", "fast", True),
                ("explicit-qmd", "qmd", "hybrid", "qmd", "hybrid", False),
                ("auto-qmd", "auto", "hybrid", "qmd", "hybrid", False),
                ("auto-native-mode", "auto", "hybrid", "native", "fast", True),
                ("auto-native-provider", "auto", "fast", "native", "fast", True),
                ("auto-designed-fallback", "auto", "fast", "native", "fast", False),
            )
            for (
                case_id,
                requested_provider,
                requested_mode,
                effective_provider,
                effective_mode,
                degraded,
            ) in transitions:
                with self.subTest(case_id=case_id):
                    case = MODULE.RecallEvalCase(
                        id=case_id,
                        query="PRIVATE VALID TRANSITION QUERY",
                        mode=requested_mode,
                        provider=requested_provider,
                        scope=None,
                        top=3,
                        max_tokens=900,
                        expected_paths=(),
                        any_of_paths=(),
                        forbidden_paths=(),
                        allow_degraded=True,
                    )
                    payload = {
                        "provider": effective_provider,
                        "requested_provider": requested_provider,
                        "mode": effective_mode,
                        "requested_mode": requested_mode,
                        "degraded": degraded,
                        "results": [],
                        "results_estimated_tokens": 0,
                        "result_token_limit": 900,
                        "filtered_stale": 0,
                        "filtered_sensitive": 0,
                    }
                    report = MODULE.evaluate_recall_cases(
                        config,
                        [case],
                        recall_runner=lambda *_args, **_kwargs: payload,
                    )
                    self.assertTrue(report["ok"], report)
                    self.assertEqual(report["cases"][0]["reasons"], [])

    def test_recall_evaluator_sanitizes_runtime_and_malformed_provider_failures(
        self,
    ) -> None:
        """Catches exception, traceback, and absolute provider-path disclosure."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "ABSOLUTE-FIXTURE-SENTINEL.json"
            base_case = {
                "query": "RUNTIME QUERY SENTINEL",
                "mode": "fast",
                "provider": "native",
                "scope": "projects/alpha",
                "top": 3,
                "max_tokens": 900,
                "expected_paths": [],
                "any_of_paths": [],
                "forbidden_paths": [],
                "allow_degraded": False,
            }
            fixture.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cases": [
                            {"id": "runtime", **base_case},
                            {"id": "malformed", **base_case},
                            {"id": "unhashable", **base_case},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            calls = 0

            def runner(*_args: object, **_kwargs: object) -> dict[str, object]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise MODULE.RecallProviderError(
                        f"TRACEBACK SENTINEL {fixture} RUNTIME QUERY SENTINEL"
                    )
                if calls == 3:
                    return {
                        "provider": ["UNHASHABLE PROVIDER SENTINEL"],
                        "requested_provider": "native",
                        "mode": "fast",
                        "requested_mode": "fast",
                        "degraded": False,
                        "results": [],
                        "results_estimated_tokens": 0,
                        "result_token_limit": 900,
                        "filtered_stale": 0,
                        "filtered_sensitive": 0,
                    }
                return {
                    "provider": "native",
                    "requested_provider": "native",
                    "mode": "fast",
                    "requested_mode": "fast",
                    "degraded": False,
                    "results": [
                        {
                            "path": str(root / "ABSOLUTE-RESULT-SENTINEL.md"),
                            "title": "MALFORMED TITLE SENTINEL",
                            "snippet": "MALFORMED SNIPPET SENTINEL",
                        }
                    ],
                    "results_estimated_tokens": 1,
                    "result_token_limit": 900,
                    "filtered_stale": 0,
                    "filtered_sensitive": 0,
                }

            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                cases = MODULE.load_recall_eval_suite(fixture, config)
                report = MODULE.evaluate_recall_cases(
                    config,
                    cases,
                    recall_runner=runner,
                )

            self.assertEqual(calls, 3)
            self.assertEqual(report["cases"][0]["reasons"], ["recall-error"])
            self.assertEqual(report["cases"][1]["reasons"], ["recall-error"])
            self.assertEqual(report["cases"][2]["reasons"], ["recall-error"])
            self.assertEqual(report["cases"][0]["paths"], [])
            self.assertEqual(report["cases"][1]["paths"], [])
            self.assertEqual(report["cases"][2]["paths"], [])
            encoded = json.dumps(report)
            for secret in (
                str(fixture),
                str(root / "ABSOLUTE-RESULT-SENTINEL.md"),
                "TRACEBACK SENTINEL",
                "RUNTIME QUERY SENTINEL",
                "MALFORMED TITLE SENTINEL",
                "MALFORMED SNIPPET SENTINEL",
                "UNHASHABLE PROVIDER SENTINEL",
            ):
                self.assertNotIn(secret, encoded)

    def test_recall_evaluate_cli_resolves_paths_and_uses_documented_exits(self) -> None:
        """Catches wrong cwd resolution, output mode, privacy, and exit mappings."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            note = vault / "projects" / "alpha" / "current.md"
            note.write_text(
                "# CLI PRIVATE TITLE\nCLI_UNIQUE_NEEDLE PRIVATE NOTE BODY\n",
                encoding="utf-8",
            )
            config_path = self.write_config(
                root,
                vault,
                recall_provider="native",
                recall_roots=["projects"],
                global_memory_root="projects/global",
            )
            fixture = root / "suite.json"

            def write_fixture(*, forbidden: list[str]) -> None:
                fixture.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "cases": [
                                {
                                    "id": "cli-case",
                                    "query": "CLI_UNIQUE_NEEDLE",
                                    "mode": "fast",
                                    "provider": "native",
                                    "scope": "projects/alpha",
                                    "top": 3,
                                    "max_tokens": 900,
                                    "expected_paths": ["projects/alpha/current.md"],
                                    "any_of_paths": [],
                                    "forbidden_paths": forbidden,
                                    "allow_degraded": False,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            write_fixture(forbidden=[])
            passing = subprocess.run(
                [sys.executable, str(SCRIPT), "evaluate", "suite.json"],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(passing.returncode, 0, passing.stderr)
            self.assertEqual(len(passing.stdout.splitlines()), 1)
            self.assertTrue(json.loads(passing.stdout)["ok"])

            write_fixture(forbidden=["projects/alpha/current.md"])
            failing = subprocess.run(
                [sys.executable, str(SCRIPT), "evaluate", str(fixture), "--json"],
                cwd=vault,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(failing.returncode, 1, failing.stderr)
            self.assertGreater(len(failing.stdout.splitlines()), 1)
            self.assertFalse(json.loads(failing.stdout)["ok"])

            fixture.write_text('{"schema_version":', encoding="utf-8")
            invalid = subprocess.run(
                [sys.executable, str(SCRIPT), "evaluate", str(fixture), "--json"],
                cwd=vault,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(invalid.returncode, 2, invalid.stderr)
            self.assertEqual(json.loads(invalid.stdout)["error"], "fixture-error")

            missing_config = root / "ABSOLUTE-CONFIG-SENTINEL.json"
            config_error = subprocess.run(
                [sys.executable, str(SCRIPT), "evaluate", str(fixture), "--json"],
                cwd=vault,
                env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(missing_config)},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(config_error.returncode, 2, config_error.stderr)
            self.assertEqual(
                json.loads(config_error.stdout)["error"],
                "configuration-error",
            )

            for output in (
                passing.stdout + passing.stderr,
                failing.stdout + failing.stderr,
                invalid.stdout + invalid.stderr,
                config_error.stdout + config_error.stderr,
            ):
                self.assertNotIn("CLI_UNIQUE_NEEDLE", output)
                self.assertNotIn("CLI PRIVATE TITLE", output)
                self.assertNotIn("PRIVATE NOTE BODY", output)
                self.assertNotIn(str(fixture), output)
                self.assertNotIn(str(missing_config), output)

    def test_recall_evaluate_cli_sanitizes_malformed_utf8_configuration(self) -> None:
        """Catches decode failures escaping the evaluate configuration boundary."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_path = root / "PRIVATE-CONFIG-PATH.json"
            config_path.write_bytes(b"\xffPRIVATE CONFIG BYTES")
            fixture = root / "PRIVATE-FIXTURE-PATH.json"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "evaluate", str(fixture), "--json"],
                env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(
            json.loads(result.stdout),
            {"ok": False, "error": "configuration-error"},
        )
        self.assertEqual(result.stderr, "")
        output = result.stdout + result.stderr
        for secret in (
            str(config_path),
            str(fixture),
            "PRIVATE CONFIG BYTES",
            "UnicodeDecodeError",
            "Traceback",
        ):
            self.assertNotIn(secret, output)

    def test_recall_evaluate_sanitizes_vault_resolution_failure(self) -> None:
        """Catches vault path resolution failures leaking from load_config."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            fixture = root / "PRIVATE-FIXTURE-PATH.json"
            error_text = f"PRIVATE RESOLUTION ERROR {vault}"
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE.Path,
                    "resolve",
                    side_effect=RuntimeError(error_text),
                ),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                result = MODULE.evaluate_recall(fixture, True)
        self.assertEqual(result, 2)
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {"ok": False, "error": "configuration-error"},
        )
        self.assertEqual(stderr.getvalue(), "")
        output = stdout.getvalue() + stderr.getvalue()
        for secret in (str(config_path), str(vault), str(fixture), error_text, "Traceback"):
            self.assertNotIn(secret, output)

    def test_recall_eval_example_is_safe_and_loadable(self) -> None:
        """Catches a malformed or machine-specific checked-in example."""
        example = SCRIPT.parents[1] / "evals" / "recall-evals.example.json"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                cases = MODULE.load_recall_eval_suite(example, config)
        self.assertEqual(
            [case.id for case in cases],
            ["scoped-current-decision", "ordinary-global-record", "no-answer-query"],
        )
        self.assertTrue(cases[-1].expect_empty)
        self.assertNotIn(str(Path.home()), example.read_text(encoding="utf-8"))

    def load_repository_check(self):
        check_script = SCRIPT.parents[3] / "scripts" / "check.py"
        check_spec = importlib.util.spec_from_file_location(
            "obsidian_memory_repository_check", check_script
        )
        assert check_spec and check_spec.loader
        check_module = importlib.util.module_from_spec(check_spec)
        check_spec.loader.exec_module(check_module)
        return check_module

    def check_module_over_copy(self, root: Path):
        check_module = self.load_repository_check()
        copy = root / "wiki"
        shutil.copytree(
            check_module.ROOT,
            copy,
            ignore=shutil.ignore_patterns("__pycache__", "tests", ".git", "node_modules"),
        )
        check_module.ROOT = copy
        check_module.PLUGIN = copy / "plugins" / "obsidian-memory"
        return check_module

    def test_hook_contract_pins_codex_hooks_and_the_claude_mod(self) -> None:
        """Catches Claude double-loading hooks, or a mod manifest drifting from register.ts."""
        with tempfile.TemporaryDirectory() as temp:
            check_module = self.check_module_over_copy(Path(temp))
            plugin = check_module.PLUGIN
            check_module.validate_hooks()

            (plugin / "hooks" / "hooks.json").write_text(
                (plugin / "codex" / "hooks.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(check_module.ValidationError, "must not exist"):
                check_module.validate_hooks()
            (plugin / "hooks" / "hooks.json").unlink()

            mod = plugin / "hooks" / "mod.json"
            for variant in (
                {"modules": ["./register.ts", "./memory.ts"]},
                {"modules": ["./other.ts"]},
                {"modules": ["./register.ts"], "extra": True},
            ):
                with self.subTest(variant=variant):
                    mod.write_text(json.dumps(variant), encoding="utf-8")
                    with self.assertRaisesRegex(check_module.ValidationError, "mod.json"):
                        check_module.validate_hooks()
            mod.write_text('{"modules": ["./register.ts"]}', encoding="utf-8")

            (plugin / "hooks" / "register.ts").unlink()
            with self.assertRaisesRegex(check_module.ValidationError, "register.ts"):
                check_module.validate_hooks()

            (plugin / "codex" / "hooks.json").unlink()
            with self.assertRaisesRegex(check_module.ValidationError, "hooks.json"):
                check_module.validate_hooks()

    def test_recall_fixture_validates_expect_abstain_like_expect_empty(self) -> None:
        """Catches the repository check accepting a non-boolean or non-fast abstain expectation."""
        with tempfile.TemporaryDirectory() as temp:
            check_module = self.check_module_over_copy(Path(temp))
            check_module.validate_memory_policy()
            example = check_module.PLUGIN / "evals" / "recall-evals.example.json"
            baseline = json.loads(example.read_text(encoding="utf-8"))
            self.assertIs(baseline["cases"][-1]["expect_abstain"], True)
            for override in (
                {"expect_abstain": "yes"},
                {"expect_empty": False, "mode": "hybrid"},
                {"expect_empty": False, "expected_paths": ["wiki/a.md"]},
                {"expect_empty": False, "any_of_paths": ["wiki/a.md"]},
            ):
                with self.subTest(override=override):
                    document = json.loads(json.dumps(baseline))
                    document["cases"][-1].update(override)
                    example.write_text(json.dumps(document), encoding="utf-8")
                    with self.assertRaisesRegex(
                        check_module.ValidationError, "expect_abstain must be boolean"
                    ):
                        check_module.validate_memory_policy()

    def test_claude_mod_gate_runs_validate_and_test_and_never_passes_silently(self) -> None:
        """Catches a mod gate that ignores a failing claude run or hides that it did not run."""
        check_module = self.load_repository_check()
        plugin = str(check_module.PLUGIN)
        with mock.patch.object(check_module.shutil, "which", return_value=None):
            with contextlib.redirect_stdout(io.StringIO()) as skipped:
                check_module.validate_claude_mod()
        self.assertIn("skipped: claude CLI not found", skipped.getvalue())

        ran = []

        def fake_run(command, **_):
            ran.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            mock.patch.object(check_module.shutil, "which", return_value="/bin/claude"),
            mock.patch.object(check_module.subprocess, "run", side_effect=fake_run),
        ):
            check_module.validate_claude_mod()
        self.assertEqual(
            ran,
            [["claude", "plugin", "validate", plugin], ["claude", "plugin", "test", plugin]],
        )

        for failing in ("validate", "test"):
            with self.subTest(failing=failing):
                def failing_run(command, **_):
                    code = 3 if command[2] == failing else 0
                    return subprocess.CompletedProcess(command, code, "", "boom")

                with (
                    mock.patch.object(check_module.shutil, "which", return_value="/bin/claude"),
                    mock.patch.object(check_module.subprocess, "run", side_effect=failing_run),
                ):
                    with self.assertRaisesRegex(
                        check_module.ValidationError, f"claude plugin {failing} exited 3"
                    ):
                        check_module.validate_claude_mod()

    def test_hook_checker_rejects_chained_posix_and_windows_commands(self) -> None:
        """Catches a trailing allowed token laundering another lifecycle command."""
        check_module = self.load_repository_check()
        hooks_path = SCRIPT.parents[1] / "codex" / "hooks.json"
        baseline = json.loads(hooks_path.read_text(encoding="utf-8"))
        check_module.validate_hook_document(baseline)

        mutations = (
            (
                "command",
                'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/obsidian_memory.py" '
                "stop; echo session-start",
            ),
            (
                "command",
                'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/obsidian_memory.py" '
                "evaluate suite.json; echo session-start",
            ),
            (
                "commandWindows",
                'py -3 "%CLAUDE_PLUGIN_ROOT%\\scripts\\obsidian_memory.py" '
                "stop & echo session-start",
            ),
            (
                "commandWindows",
                'py -3 "%CLAUDE_PLUGIN_ROOT%\\scripts\\obsidian_memory.py" '
                "evaluate suite.json & echo session-start",
            ),
        )
        for field, command in mutations:
            with self.subTest(field=field, command=command):
                document = json.loads(json.dumps(baseline))
                document["hooks"]["SessionStart"][0]["hooks"][0][field] = command
                with self.assertRaises(check_module.ValidationError):
                    check_module.validate_hook_document(document)

    def test_governance_findings_enforce_full_action_driving_matrix(self) -> None:
        """Catches a wrong status/provenance/verification branch for any class."""
        statuses = (
            "candidate",
            "proposed",
            "verified",
            "accepted",
            "active",
            "superseded",
            "deprecated",
            "rejected",
        )
        current = {"verified", "accepted", "active"}
        private_path = Path("/PRIVATE/ABSOLUTE/audit-note.md")

        for memory_class in ("fact", "decision", "heuristic"):
            for status in statuses:
                with self.subTest(
                    branch="compliant", memory_class=memory_class, status=status
                ):
                    metadata: dict[str, object] = {
                        "memory_class": memory_class,
                        "status": status,
                    }
                    if memory_class in {"fact", "heuristic"}:
                        metadata["source"] = ["PRIVATE PROVENANCE VALUE"]
                    if status in current:
                        if memory_class == "decision":
                            metadata["source"] = "PRIVATE DECISION SOURCE"
                        else:
                            metadata["verified_by"] = ["PRIVATE VERIFIER VALUE"]
                    self.assertEqual(
                        MODULE.governance_findings(
                            private_path, "wiki/note.md", metadata
                        ),
                        [],
                    )

                with self.subTest(
                    branch="missing-verification",
                    memory_class=memory_class,
                    status=status,
                ):
                    metadata = {
                        "memory_class": memory_class,
                        "status": status,
                    }
                    if memory_class in {"fact", "heuristic"}:
                        metadata["source"] = "PRIVATE SOURCE VALUE"
                    codes = [
                        finding.code
                        for finding in MODULE.governance_findings(
                            private_path, "wiki/note.md", metadata
                        )
                    ]
                    self.assertEqual(
                        codes,
                        ["missing-verification"] if status in current else [],
                    )

                if memory_class in {"fact", "heuristic"}:
                    with self.subTest(
                        branch="missing-source",
                        memory_class=memory_class,
                        status=status,
                    ):
                        metadata = {
                            "memory_class": memory_class,
                            "status": status,
                        }
                        if status in current:
                            metadata["verified_by"] = "PRIVATE VERIFIER VALUE"
                        self.assertEqual(
                            [
                                finding.code
                                for finding in MODULE.governance_findings(
                                    private_path, "wiki/note.md", metadata
                                )
                            ],
                            ["missing-source"],
                        )

            with self.subTest(branch="missing-status", memory_class=memory_class):
                metadata = {"memory_class": memory_class}
                if memory_class in {"fact", "heuristic"}:
                    metadata["source"] = "PRIVATE SOURCE VALUE"
                findings = MODULE.governance_findings(
                    private_path, "wiki/note.md", metadata
                )
                self.assertEqual(
                    [finding.as_dict() for finding in findings],
                    [
                        {
                            "severity": "error",
                            "code": "missing-status",
                            "path": "wiki/note.md",
                            "detail": "status is required for action-driving memory",
                            "field": "status",
                        }
                    ],
                )

            with self.subTest(branch="invalid-status", memory_class=memory_class):
                metadata = {
                    "memory_class": memory_class,
                    "status": "PRIVATE INVALID STATUS",
                }
                if memory_class in {"fact", "heuristic"}:
                    metadata["source"] = "PRIVATE SOURCE VALUE"
                findings = MODULE.governance_findings(
                    private_path, "wiki/note.md", metadata
                )
                self.assertEqual(
                    [finding.as_dict() for finding in findings],
                    [
                        {
                            "severity": "error",
                            "code": "invalid-status",
                            "path": "wiki/note.md",
                            "detail": "status must be a recognized governance state",
                            "field": "status",
                        }
                    ],
                )

    def test_governance_findings_accept_project_statuses_only_for_projects(self) -> None:
        """Documented project statuses pass for type project and nowhere else."""
        path = Path("/PRIVATE/ABSOLUTE/audit-note.md")
        base: dict[str, object] = {
            "memory_class": "fact",
            "source": "PRIVATE SOURCE VALUE",
        }
        for status in ("dormant", "in-progress"):
            with self.subTest(branch="project-passes", status=status):
                self.assertEqual(
                    MODULE.governance_findings(
                        path,
                        "projects/p/README.md",
                        {**base, "type": "project", "status": status},
                    ),
                    [],
                )
            for note_type in ("concept", "decision", None):
                with self.subTest(branch="non-project-fails", status=status, type=note_type):
                    metadata = {**base, "status": status}
                    if note_type is not None:
                        metadata["type"] = note_type
                    codes = [
                        f.code
                        for f in MODULE.governance_findings(
                            path, "wiki/note.md", metadata
                        )
                    ]
                    self.assertEqual(codes, ["invalid-status"])
        with self.subTest(branch="project-unknown-status"):
            codes = [
                f.code
                for f in MODULE.governance_findings(
                    path,
                    "projects/p/README.md",
                    {**base, "type": "project", "status": "paused"},
                )
            ]
            self.assertEqual(codes, ["invalid-status"])

    def test_global_record_still_rejects_project_statuses(self) -> None:
        """The global-record status check stays on the strict vocabulary."""
        for status in ("dormant", "in-progress"):
            for note_type in (None, "project"):
                with self.subTest(status=status, type=note_type):
                    metadata: dict[str, object] = {
                        "id": "global.project_registry.agent_toolkit",
                        "memory_class": "fact",
                        "scope": "global",
                        "owner": "david",
                        "category": "project_registry",
                        "statement": "Agent Toolkit is the cross-agent workspace.",
                        "status": status,
                        "evidence_type": "environment_verified",
                        "source": ["repository"],
                        "verified_by": "repository checks",
                        "confidence": "high",
                        "stability": "review_periodically",
                        "sensitivity": "internal",
                        "observed": "2026-08-27",
                    }
                    if note_type is not None:
                        metadata["type"] = note_type
                    codes = [
                        f.code
                        for f in MODULE.global_record_findings(
                            "wiki/global/records/project-registry/test.md", metadata
                        )
                    ]
                    self.assertIn("global-invalid-status", codes)

    def test_governance_findings_accept_scalar_and_list_provenance(self) -> None:
        """Catches treating a populated provenance list as an empty scalar."""
        private_path = Path("/PRIVATE/ABSOLUTE/provenance.md")
        populated_values: tuple[object, ...] = (
            "PRIVATE SCALAR PROVENANCE",
            ["PRIVATE LIST PROVENANCE"],
        )
        for memory_class in ("fact", "heuristic"):
            for source in populated_values:
                for verified_by in populated_values:
                    with self.subTest(
                        memory_class=memory_class,
                        source=type(source).__name__,
                        verified_by=type(verified_by).__name__,
                    ):
                        self.assertEqual(
                            MODULE.governance_findings(
                                private_path,
                                "wiki/provenance.md",
                                {
                                    "memory_class": memory_class,
                                    "status": "active",
                                    "source": source,
                                    "verified_by": verified_by,
                                },
                            ),
                            [],
                        )

        for field in ("source", "verified_by"):
            for value in populated_values:
                with self.subTest(decision_field=field, shape=type(value).__name__):
                    self.assertEqual(
                        MODULE.governance_findings(
                            private_path,
                            "wiki/provenance.md",
                            {
                                "memory_class": "decision",
                                "status": "accepted",
                                field: value,
                            },
                        ),
                        [],
                    )

        empty_values: tuple[object, ...] = ("", [], ["   "])
        for value in empty_values:
            with self.subTest(empty_source=repr(value)):
                findings = MODULE.governance_findings(
                    private_path,
                    "wiki/provenance.md",
                    {
                        "memory_class": "fact",
                        "status": "active",
                        "source": value,
                        "verified_by": "PRIVATE VERIFIER VALUE",
                    },
                )
                self.assertEqual([finding.code for finding in findings], ["missing-source"])
            with self.subTest(empty_verification=repr(value)):
                findings = MODULE.governance_findings(
                    private_path,
                    "wiki/provenance.md",
                    {
                        "memory_class": "decision",
                        "status": "accepted",
                        "verified_by": value,
                    },
                )
                self.assertEqual(
                    [finding.code for finding in findings],
                    ["missing-verification"],
                )

    def test_governance_findings_validate_exact_dates_confidence_and_order(self) -> None:
        """Catches date truncation, invalid calendar dates, and loose confidence."""
        private_path = Path("/PRIVATE/ABSOLUTE/dated.md")
        base: dict[str, object] = {
            "memory_class": "fact",
            "status": "candidate",
            "source": "PRIVATE SOURCE VALUE",
        }
        for confidence in ("low", "medium", "high"):
            with self.subTest(valid_confidence=confidence):
                self.assertEqual(
                    MODULE.governance_findings(
                        private_path,
                        "wiki/dated.md",
                        {
                            **base,
                            "confidence": confidence,
                            "observed": "2024-02-29",
                            "valid_from": "2026-08-01",
                            "valid_until": "2026-08-01",
                        },
                    ),
                    [],
                )

        invalid_values = (
            ("confidence", "HIGH", "invalid-confidence"),
            ("confidence", ["high"], "invalid-confidence"),
            ("observed", "2026-08-01T00:00:00", "invalid-observed"),
            ("observed", "2026-02-29", "invalid-observed"),
            ("valid_from", "20260801", "invalid-valid-from"),
            ("valid_from", " 2026-08-01", "invalid-valid-from"),
            ("valid_until", "2026-08-01Z", "invalid-valid-until"),
            ("valid_until", ["2026-08-01"], "invalid-valid-until"),
        )
        for field, value, expected_code in invalid_values:
            with self.subTest(field=field, value=value):
                findings = MODULE.governance_findings(
                    private_path,
                    "wiki/dated.md",
                    {**base, field: value},
                )
                self.assertEqual([finding.code for finding in findings], [expected_code])

        ordered = MODULE.governance_findings(
            private_path,
            "wiki/dated.md",
            {
                **base,
                "valid_from": "2026-09-02",
                "valid_until": "2026-09-01",
            },
        )
        self.assertEqual(
            [finding.as_dict() for finding in ordered],
            [
                {
                    "severity": "error",
                    "code": "invalid-validity-order",
                    "path": "wiki/dated.md",
                    "detail": "valid_until must not be earlier than valid_from",
                    "field": "valid_until",
                }
            ],
        )

        fixed = MODULE.governance_findings(
            private_path,
            "wiki/private.md",
            {
                "memory_class": "fact",
                "status": "active",
                "confidence": "PRIVATE CONFIDENCE VALUE",
                "observed": "PRIVATE OBSERVED VALUE",
                "valid_from": "PRIVATE START VALUE",
                "valid_until": "PRIVATE END VALUE",
            },
        )
        self.assertEqual(
            [finding.as_dict() for finding in fixed],
            [
                {
                    "severity": "error",
                    "code": "missing-source",
                    "path": "wiki/private.md",
                    "detail": "source provenance is required for this memory class",
                    "field": "source",
                },
                {
                    "severity": "error",
                    "code": "missing-verification",
                    "path": "wiki/private.md",
                    "detail": "verification provenance is required for this current memory",
                    "field": "verified_by",
                },
                {
                    "severity": "error",
                    "code": "invalid-confidence",
                    "path": "wiki/private.md",
                    "detail": "confidence must be low, medium, or high",
                    "field": "confidence",
                },
                {
                    "severity": "error",
                    "code": "invalid-observed",
                    "path": "wiki/private.md",
                    "detail": "observed must be an exact ISO date",
                    "field": "observed",
                },
                {
                    "severity": "error",
                    "code": "invalid-valid-from",
                    "path": "wiki/private.md",
                    "detail": "valid_from must be an exact ISO date",
                    "field": "valid_from",
                },
                {
                    "severity": "error",
                    "code": "invalid-valid-until",
                    "path": "wiki/private.md",
                    "detail": "valid_until must be an exact ISO date",
                    "field": "valid_until",
                },
            ],
        )
        encoded = json.dumps([finding.as_dict() for finding in fixed])
        for secret in (
            str(private_path),
            "PRIVATE CONFIDENCE VALUE",
            "PRIVATE OBSERVED VALUE",
            "PRIVATE START VALUE",
            "PRIVATE END VALUE",
        ):
            self.assertNotIn(secret, encoded)

    def test_governance_findings_are_selective_and_immutable(self) -> None:
        """Catches blanket linting of legacy/task/episode notes and mutable findings."""
        private_path = Path("/PRIVATE/ABSOLUTE/selective.md")
        ignored_documents: tuple[dict[str, object], ...] = (
            {},
            {"memory_class": ""},
            {
                "memory_class": "task",
                "status": "PRIVATE INVALID STATUS",
                "confidence": "PRIVATE INVALID CONFIDENCE",
            },
            {
                "memory_class": "episode",
                "valid_from": "PRIVATE INVALID DATE",
            },
        )
        for metadata in ignored_documents:
            with self.subTest(metadata=metadata):
                self.assertEqual(
                    MODULE.governance_findings(
                        private_path, "wiki/selective.md", metadata
                    ),
                    [],
                )

        unknown = MODULE.governance_findings(
            private_path,
            "wiki/selective.md",
            {
                "memory_class": "PRIVATE UNKNOWN CLASS",
                "source": "PRIVATE UNKNOWN SOURCE",
            },
        )
        self.assertEqual(
            [finding.as_dict() for finding in unknown],
            [
                {
                    "severity": "warning",
                    "code": "unknown-memory-class",
                    "path": "wiki/selective.md",
                    "detail": "memory_class is not recognized by the governance audit",
                    "field": "memory_class",
                }
            ],
        )
        encoded = json.dumps(unknown[0].as_dict())
        for secret in (
            str(private_path),
            "PRIVATE UNKNOWN CLASS",
            "PRIVATE UNKNOWN SOURCE",
        ):
            self.assertNotIn(secret, encoded)
        with self.assertRaises(AttributeError):
            unknown[0].code = "mutated"

    def test_audit_scan_is_deterministic_selective_and_resolved_path_deduped(
        self,
    ) -> None:
        """Catches unsorted roots/files, overlap duplication, and unsafe file selection."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "vault"
            (vault / "wiki" / "nested").mkdir(parents=True)
            (vault / "projects").mkdir()
            (vault / "wiki" / ".hidden").mkdir()
            governed = "---\nmemory_class: PRIVATE UNKNOWN CLASS\n---\nPRIVATE BODY\n"
            (vault / "projects" / "b.md").write_text(governed, encoding="utf-8")
            (vault / "wiki" / "nested" / "a.md").write_text(
                governed, encoding="utf-8"
            )
            (vault / "wiki" / "z.MD").write_text(governed, encoding="utf-8")
            (vault / "wiki" / ".hidden" / "skip.md").write_text(
                governed, encoding="utf-8"
            )
            (vault / "wiki" / ".skip.md").write_text(governed, encoding="utf-8")
            (vault / "wiki" / "not-markdown.txt").write_text(
                governed, encoding="utf-8"
            )
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki/nested", "projects", "wiki", "projects"],
            )
            before = {
                path.relative_to(vault).as_posix(): path.read_bytes()
                for path in vault.rglob("*")
                if path.is_file()
            }
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                first = MODULE.audit_vault(config)
                second = MODULE.audit_vault(config)
            after = {
                path.relative_to(vault).as_posix(): path.read_bytes()
                for path in vault.rglob("*")
                if path.is_file()
            }

        self.assertEqual(first, second)
        self.assertEqual(first["roots"], ["projects", "wiki", "wiki/nested"])
        self.assertEqual(first["files_scanned"], 3)
        self.assertEqual(first["counts"], {"errors": 0, "warnings": 3})
        self.assertEqual(
            [finding["path"] for finding in first["findings"]],
            ["projects/b.md", "wiki/nested/a.md", "wiki/z.MD"],
        )
        self.assertFalse(first["truncated"])
        self.assertTrue(first["ok"])
        self.assertEqual(before, after)
        encoded = json.dumps(first)
        self.assertNotIn("PRIVATE UNKNOWN CLASS", encoded)
        self.assertNotIn("PRIVATE BODY", encoded)

    def test_audit_reports_root_and_file_symlinks_without_following_targets(self) -> None:
        """Catches audit traversal that follows a symlink into private content."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "vault"
            (vault / "wiki").mkdir(parents=True)
            outside = root / "PRIVATE-OUTSIDE"
            outside.mkdir()
            (outside / "nested").mkdir()
            secret = outside / "PRIVATE-SECRET.md"
            secret.write_text(
                "---\nmemory_class: fact\nstatus: active\n---\nPRIVATE BODY SENTINEL",
                encoding="utf-8",
            )
            (vault / "wiki" / "escaped.md").symlink_to(secret)
            (vault / "wiki" / "directory-link").symlink_to(outside, target_is_directory=True)
            (vault / "alias").symlink_to(outside, target_is_directory=True)
            (vault / "parent-link").symlink_to(outside, target_is_directory=True)
            (vault / "loop-root").symlink_to("loop-root", target_is_directory=True)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=[
                    "wiki",
                    "alias",
                    "parent-link/nested",
                    "loop-root/nested",
                ],
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(report["files_scanned"], 0)
        self.assertEqual(report["counts"], {"errors": 4, "warnings": 0})
        self.assertEqual(
            report["findings"],
            [
                {
                    "severity": "error",
                    "code": "symlink-root",
                    "path": "alias",
                    "detail": "configured recall root is a symlink and was not scanned",
                },
                {
                    "severity": "error",
                    "code": "symlink-root",
                    "path": "loop-root/nested",
                    "detail": "configured recall root is a symlink and was not scanned",
                },
                {
                    "severity": "error",
                    "code": "symlink-root",
                    "path": "parent-link/nested",
                    "detail": "configured recall root is a symlink and was not scanned",
                },
                {
                    "severity": "error",
                    "code": "symlink-file",
                    "path": "wiki/escaped.md",
                    "detail": "Markdown symlink was not followed or read",
                },
            ],
        )
        encoded = json.dumps(report)
        for secret_value in (
            str(outside),
            str(secret),
            "PRIVATE-SECRET.md",
            "PRIVATE BODY SENTINEL",
        ):
            self.assertNotIn(secret_value, encoded)

    def test_audit_finding_limit_preserves_total_count_semantics(self) -> None:
        """Catches truncating total counts or returning more than 200 findings."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "vault"
            (vault / "wiki").mkdir(parents=True)
            document = "---\nmemory_class: PRIVATE UNKNOWN CLASS\n---\nPRIVATE BODY\n"
            for index in range(205):
                (vault / "wiki" / f"{index:03}.md").write_text(
                    document, encoding="utf-8"
                )
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertEqual(report["files_scanned"], 205)
        self.assertEqual(report["counts"], {"errors": 0, "warnings": 205})
        self.assertEqual(len(report["findings"]), 200)
        self.assertEqual(report["findings"][0]["path"], "wiki/000.md")
        self.assertEqual(report["findings"][-1]["path"], "wiki/199.md")
        self.assertTrue(report["truncated"])
        self.assertTrue(report["ok"])

    def test_audit_cli_is_read_only_private_and_uses_documented_exits(self) -> None:
        """Catches CLI writes, body/value leaks, wrong formats, and wrong exits."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "PRIVATE-VAULT-PATH"
            (vault / "wiki").mkdir(parents=True)
            (vault / "daily").mkdir()
            note = vault / "wiki" / "bad.md"
            note.write_text(
                "---\n"
                "memory_class: fact\n"
                "status: active\n"
                "source: PRIVATE METADATA VALUE\n"
                "---\n"
                "PRIVATE NOTE BODY\n",
                encoding="utf-8",
            )
            (vault / "daily" / "global").mkdir()
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["daily"],
                global_memory_root="daily/global",
            )
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            clean = subprocess.run(
                [sys.executable, str(SCRIPT), "audit"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.write_config(root, vault, recall_roots=["wiki"])
            before = note.read_bytes()
            human = subprocess.run(
                [sys.executable, str(SCRIPT), "audit"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            machine = subprocess.run(
                [sys.executable, str(SCRIPT), "audit", "--json"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            after = note.read_bytes()

            invalid_config = root / "PRIVATE-CONFIG-PATH.json"
            invalid_config.write_bytes(b"\xffPRIVATE CONFIG BYTES")
            configuration_error = subprocess.run(
                [sys.executable, str(SCRIPT), "audit", "--json"],
                env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(invalid_config)},
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertEqual(
            clean.stdout,
            "audit: ok=true files=0 errors=0 warnings=0 truncated=false\n",
        )
        self.assertEqual(human.returncode, 1, human.stderr)
        self.assertEqual(
            human.stdout.splitlines(),
            [
                "audit: ok=false files=1 errors=1 warnings=0 truncated=false",
                "error missing-verification wiki/bad.md field=verified_by: "
                "verification provenance is required for this current memory",
            ],
        )
        self.assertEqual(machine.returncode, 1, machine.stderr)
        report = json.loads(machine.stdout)
        self.assertFalse(report["ok"])
        self.assertGreater(len(machine.stdout.splitlines()), 1)
        self.assertEqual(configuration_error.returncode, 2)
        self.assertEqual(
            json.loads(configuration_error.stdout),
            {"ok": False, "error": "configuration-error"},
        )
        self.assertEqual(configuration_error.stderr, "")
        self.assertEqual(before, after)

        all_output = "".join(
            (
                clean.stdout,
                clean.stderr,
                human.stdout,
                human.stderr,
                machine.stdout,
                machine.stderr,
                configuration_error.stdout,
                configuration_error.stderr,
            )
        )
        for secret in (
            str(vault),
            str(config_path),
            str(invalid_config),
            "PRIVATE METADATA VALUE",
            "PRIVATE NOTE BODY",
            "PRIVATE CONFIG BYTES",
            "UnicodeDecodeError",
            "Traceback",
        ):
            self.assertNotIn(secret, all_output)

    def test_audit_cli_escapes_and_bounds_only_the_human_path_display(self) -> None:
        """Catches control-character line forging and unbounded terminal paths."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "vault"
            (vault / "wiki").mkdir(parents=True)
            document = (
                "---\n"
                "memory_class: PRIVATE CLASS VALUE\n"
                "---\n"
                "PRIVATE NOTE BODY VALUE\n"
            )
            long_name = f"long-{'x' * 230}.md"
            requested_names = (
                "carriage\rreturn.md",
                "escape\x1b[31mred.md",
                "line\nbreak.md",
                long_name,
                "tab\tname.md",
            )
            created_names: list[str] = []
            for name in requested_names:
                try:
                    (vault / "wiki" / name).write_text(document, encoding="utf-8")
                except OSError:
                    if name == long_name:
                        raise
                else:
                    created_names.append(name)
            if os.name == "posix":
                self.assertEqual(created_names, list(requested_names))

            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            human = subprocess.run(
                [sys.executable, str(SCRIPT), "audit"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            machine = subprocess.run(
                [sys.executable, str(SCRIPT), "audit", "--json"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertEqual(machine.returncode, 0, machine.stderr)
        human_lines = human.stdout.splitlines()
        self.assertEqual(
            human_lines[0],
            f"audit: ok=true files={len(created_names)} errors=0 "
            f"warnings={len(created_names)} truncated=false",
        )
        self.assertEqual(len(human_lines), len(created_names) + 1)
        for character in human.stdout:
            if character != "\n":
                codepoint = ord(character)
                self.assertFalse(codepoint < 32 or 127 <= codepoint <= 159)
        self.assertNotIn("\x1b[", human.stdout)

        prefix = "warning unknown-memory-class "
        suffix = (
            " field=memory_class: "
            "memory_class is not recognized by the governance audit"
        )
        displays: set[str] = set()
        for line in human_lines[1:]:
            self.assertTrue(line.startswith(prefix), line)
            self.assertTrue(line.endswith(suffix), line)
            display = line[len(prefix) : -len(suffix)]
            self.assertLessEqual(len(display), 180)
            displays.add(display)

        escaped_displays = {
            "carriage\rreturn.md": "wiki/carriage\\rreturn.md",
            "escape\x1b[31mred.md": "wiki/escape\\u001b[31mred.md",
            "line\nbreak.md": "wiki/line\\nbreak.md",
            "tab\tname.md": "wiki/tab\\tname.md",
        }
        expected_displays = {
            escaped_displays[name]
            for name in created_names
            if name in escaped_displays
        }
        long_relative = f"wiki/{long_name}"
        expected_displays.add(f"{long_relative[:177]}...")
        self.assertEqual(displays, expected_displays)

        machine_report = json.loads(machine.stdout)
        self.assertCountEqual(
            [finding["path"] for finding in machine_report["findings"]],
            [f"wiki/{name}" for name in created_names],
        )
        self.assertIn(
            long_relative,
            [item["path"] for item in machine_report["findings"]],
        )
        combined = human.stdout + human.stderr + machine.stdout + machine.stderr
        for secret in ("PRIVATE CLASS VALUE", "PRIVATE NOTE BODY VALUE"):
            self.assertNotIn(secret, combined)

    def test_audit_reports_broken_supersession_and_never_follows_symlinks(
        self,
    ) -> None:
        """Catches routing audits that omit broken links or read symlink targets."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            decisions = vault / "projects" / "alpha" / "decisions"
            decisions.mkdir()
            old = decisions / "old.md"
            old.write_text(
                '---\nstatus: superseded\nsuperseded_by: "[[missing]]"\n---\n',
                encoding="utf-8",
            )
            outside = root / "outside.md"
            outside.write_text("PRIVATE SENTINEL", encoding="utf-8")
            (vault / "wiki" / "escaped.md").symlink_to(outside)
            config_path = self.write_config(root, vault)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        codes = {(item["path"], item["code"]) for item in report["findings"]}
        self.assertIn(
            ("projects/alpha/decisions/old.md", "supersession-missing"),
            codes,
        )
        self.assertIn(("wiki/escaped.md", "symlink-file"), codes)
        self.assertNotIn("PRIVATE SENTINEL", json.dumps(report))

    def test_qmd_status_reports_bounded_installed_version(self) -> None:
        """Catches a missing or unbounded QMD version health field."""
        config = {
            "qmd_enabled": True,
            "qmd_collections": ["obsidian-wiki"],
        }
        version = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
        )
        status = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=qmd_status_output(["obsidian-wiki"]), stderr=""
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[version, status]
            ),
        ):
            report = MODULE.qmd_status(config)

        self.assertEqual(report["version"], "qmd 2.8.3")
        self.assertTrue(report["healthy"])
        self.assertEqual(
            set(report),
            {
                "name",
                "role",
                "enabled",
                "available",
                "modes",
                "collections",
                "version",
                "index_lag_files",
                "index_refreshed_at",
                "healthy",
                "status",
            },
        )

    def qmd_report(self, stdout: str, collections: list[str]) -> dict[str, object]:
        version = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
        )
        status = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=stdout, stderr=""
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[version, status]
            ),
        ):
            return MODULE.qmd_status(
                {"qmd_enabled": True, "qmd_collections": collections}
            )

    def test_qmd_status_populated_index_is_healthy(self) -> None:
        """Catches populated collections being flagged unhealthy."""
        names = ["obsidian-wiki", "obsidian-projects"]
        report = self.qmd_report(qmd_status_output(names), names)
        self.assertTrue(report["healthy"])
        self.assertNotIn("reason", report)

    def test_qmd_status_empty_index_is_unhealthy(self) -> None:
        """Catches exit code 0 masking an index with zero files."""
        names = ["obsidian-wiki", "obsidian-projects"]
        report = self.qmd_report(
            qmd_status_output(names, files=0, updated="never"), names
        )
        self.assertFalse(report["healthy"])
        self.assertIn("obsidian-wiki has 0 files indexed", report["reason"])
        self.assertIn("obsidian-projects has 0 files indexed", report["reason"])

    def test_qmd_status_never_updated_collection_is_unhealthy(self) -> None:
        """Catches a collection that was never updated passing as healthy."""
        report = self.qmd_report(
            qmd_status_output(["obsidian-wiki"], files=5, updated="never"),
            ["obsidian-wiki"],
        )
        self.assertFalse(report["healthy"])
        self.assertEqual(
            report["reason"], "qmd index not populated: obsidian-wiki never updated"
        )

    def test_qmd_status_missing_collection_is_unhealthy(self) -> None:
        """Catches a configured collection absent from qmd status passing."""
        report = self.qmd_report(
            qmd_status_output(["obsidian-wiki"]), ["obsidian-wiki", "obsidian-daily"]
        )
        self.assertFalse(report["healthy"])
        self.assertEqual(
            report["reason"],
            "qmd index not populated: obsidian-daily missing from qmd status",
        )

    def test_qmd_unhealthy_index_is_audit_finding(self) -> None:
        """Catches audit and provider summaries ignoring an unpopulated index."""
        names = ["obsidian-wiki"]
        report = self.qmd_report(
            qmd_status_output(names, files=0, updated="never"), names
        )
        with mock.patch.object(
            MODULE, "recall_provider_status", return_value={
                "canonical": {"name": "obsidian-markdown"},
                "configured": "qmd",
                "active": "qmd",
                "providers": {"qmd": report},
            },
        ):
            summary, findings = MODULE._audit_provider_summary(
                {"recall_provider": "qmd", "qmd_enabled": True, "qmd_collections": names}
            )
        self.assertFalse(summary["qmd"]["healthy"])
        self.assertIn("qmd-unhealthy", [item.code for item in findings])

    def test_qmd_status_reports_real_commit_suffixed_version(self) -> None:
        """Catches rejection of QMD's bounded commit-suffixed version output."""
        config = {
            "qmd_enabled": True,
            "qmd_collections": ["obsidian-wiki"],
        }
        version = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout="qmd 2.8.3 (facd35e)\n", stderr=""
        )
        status = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=qmd_status_output(["obsidian-wiki"]), stderr=""
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[version, status]
            ),
        ):
            report = MODULE.qmd_status(config)

        self.assertEqual(report["version"], "qmd 2.8.3 (facd35e)")
        self.assertLessEqual(len(report["version"]), 120)
        self.assertTrue(report["healthy"])

    def test_audit_maps_every_supersession_issue_and_accepts_a_safe_successor(
        self,
    ) -> None:
        """Catches missing route codes, stale omissions, and false safe-route errors."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            routes = vault / "wiki" / "routes"
            routes.mkdir()

            def write_note(
                name: str,
                status: str,
                successor: str = "",
                extra: str = "",
            ) -> None:
                successor_line = (
                    f'superseded_by: "{successor}"\n' if successor else ""
                )
                (routes / name).write_text(
                    f"---\nstatus: {status}\n{successor_line}{extra}---\n",
                    encoding="utf-8",
                )

            write_note("missing.md", "superseded", "[[absent]]")
            write_note("missing-reference.md", "superseded", "[[stale-no-next]]")
            write_note("stale-no-next.md", "superseded")

            write_note("ambiguous.md", "superseded", "[[duplicate]]")
            (vault / "wiki" / "one").mkdir()
            (vault / "wiki" / "two").mkdir()
            write_note("safe-current.md", "accepted")
            for directory in (vault / "wiki" / "one", vault / "wiki" / "two"):
                (directory / "duplicate.md").write_text(
                    "---\nstatus: accepted\n---\n", encoding="utf-8"
                )

            write_note("cycle-a.md", "superseded", "[[cycle-b]]")
            write_note("cycle-b.md", "superseded", "[[cycle-a]]")
            write_note("unsafe.md", "superseded", "[[.raw/PRIVATE-SECRET]]")
            (vault / ".raw").mkdir()
            (vault / ".raw" / "PRIVATE-SECRET.md").write_text(
                "PRIVATE ROUTE BODY", encoding="utf-8"
            )
            write_note(
                "out-of-root.md",
                "superseded",
                "[[projects/alpha/outside]]",
            )
            (vault / "projects" / "alpha" / "outside.md").write_text(
                "---\nstatus: accepted\n---\n", encoding="utf-8"
            )
            write_note(
                "non-markdown.md",
                "superseded",
                "[[wiki/routes/current.txt]]",
            )
            (routes / "current.txt").write_text("PRIVATE TEXT BODY", encoding="utf-8")
            write_note(
                "future-source.md",
                "superseded",
                "[[future]]",
            )
            write_note("future.md", "accepted", extra="valid_from: 2999-01-01\n")
            write_note(
                "expired-source.md",
                "superseded",
                "[[expired]]",
            )
            write_note("expired.md", "accepted", extra="valid_until: 2000-01-01\n")

            for number in range(1, MODULE.MAX_SUPERSESSION_HOPS + 2):
                write_note(
                    f"hop-{number}.md",
                    "superseded",
                    f"[[hop-{number + 1}]]",
                )
            write_note(
                f"hop-{MODULE.MAX_SUPERSESSION_HOPS + 2}.md",
                "accepted",
            )
            write_note("safe-source.md", "superseded", "[[safe-current]]")

            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        codes = {(item["path"], item["code"]) for item in report["findings"]}
        expected = {
            ("wiki/routes/missing.md", "supersession-missing"),
            ("wiki/routes/missing-reference.md", "supersession-missing"),
            ("wiki/routes/ambiguous.md", "supersession-ambiguous"),
            ("wiki/routes/cycle-a.md", "supersession-cycle"),
            ("wiki/routes/hop-1.md", "supersession-hop-limit"),
            ("wiki/routes/unsafe.md", "supersession-unsafe"),
            ("wiki/routes/out-of-root.md", "supersession-out-of-root"),
            ("wiki/routes/non-markdown.md", "supersession-non-markdown"),
            ("wiki/routes/future-source.md", "supersession-future"),
            ("wiki/routes/expired-source.md", "supersession-expired"),
            ("wiki/routes/stale-no-next.md", "stale-without-successor"),
        }
        self.assertTrue(expected.issubset(codes), expected - codes)
        self.assertFalse(
            any(
                path == "wiki/routes/safe-source.md"
                and code.startswith("supersession-")
                for path, code in codes
            )
        )
        encoded = json.dumps(report)
        self.assertNotIn("PRIVATE ROUTE BODY", encoded)
        self.assertNotIn("PRIVATE TEXT BODY", encoded)

    def test_supersession_rejects_in_root_file_and_parent_symlinks_without_leakage(
        self,
    ) -> None:
        """Catches same-root successor links being followed by shared traversal."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            routes = vault / "wiki" / "routes"
            routes.mkdir()
            real_parent = routes / "real-parent"
            real_parent.mkdir()
            target = routes / "real-current.md"
            target.write_text(
                "---\nstatus: accepted\ntitle: PRIVATE TARGET TITLE\n---\n"
                "PRIVATE TARGET BODY\n",
                encoding="utf-8",
            )
            parent_target = real_parent / "current.md"
            parent_target.write_text(
                "---\nstatus: accepted\ntitle: PRIVATE PARENT TITLE\n---\n"
                "PRIVATE PARENT BODY\n",
                encoding="utf-8",
            )
            safe_target = routes / "safe-current.md"
            safe_target.write_text("---\nstatus: accepted\n---\n", encoding="utf-8")
            (routes / "direct-current.md").symlink_to(target)
            (routes / "linked-parent").symlink_to(
                real_parent, target_is_directory=True
            )
            sources = {
                "direct-source.md": "[[direct-current]]",
                "parent-source.md": "[[linked-parent/current]]",
                "safe-source.md": "[[safe-current]]",
            }
            for name, successor in sources.items():
                (routes / name).write_text(
                    "---\nstatus: superseded\n"
                    f'superseded_by: "{successor}"\n'
                    "---\n",
                    encoding="utf-8",
                )
            config_path = self.write_config(root, vault, recall_roots=["wiki"])
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                direct = MODULE.follow_supersession_chain(
                    config,
                    source_path=routes / "direct-source.md",
                    source_relative="wiki/routes/direct-source.md",
                    metadata=MODULE.parse_frontmatter(routes / "direct-source.md"),
                    allowed_roots=["wiki"],
                )
                parent = MODULE.follow_supersession_chain(
                    config,
                    source_path=routes / "parent-source.md",
                    source_relative="wiki/routes/parent-source.md",
                    metadata=MODULE.parse_frontmatter(routes / "parent-source.md"),
                    allowed_roots=["wiki"],
                )
                sibling = MODULE.follow_supersession_chain(
                    config,
                    source_path=routes / "safe-source.md",
                    source_relative="wiki/routes/safe-source.md",
                    metadata=MODULE.parse_frontmatter(routes / "safe-source.md"),
                    allowed_roots=["wiki"],
                )
                report = MODULE.audit_vault(config)

        for result in (direct, parent):
            self.assertEqual(result.issue, "unsafe")
            self.assertIsNone(result.path)
            self.assertIsNone(result.vault_relative)
            self.assertEqual(result.metadata, {})
        self.assertIsNone(sibling.issue)
        self.assertEqual(sibling.vault_relative, "wiki/routes/safe-current.md")
        route_codes = {
            (item["path"], item["code"])
            for item in report["findings"]
            if item["code"].startswith("supersession-")
        }
        self.assertIn(
            ("wiki/routes/direct-source.md", "supersession-unsafe"), route_codes
        )
        self.assertIn(
            ("wiki/routes/parent-source.md", "supersession-unsafe"), route_codes
        )
        self.assertFalse(
            any(path == "wiki/routes/safe-source.md" for path, _code in route_codes)
        )
        encoded = json.dumps(report)
        for secret in (
            "PRIVATE TARGET TITLE",
            "PRIVATE TARGET BODY",
            "PRIVATE PARENT TITLE",
            "PRIVATE PARENT BODY",
        ):
            self.assertNotIn(secret, encoded)

    def test_audit_reports_missing_recall_roots_alongside_symlink_roots(self) -> None:
        """Catches silent omission of missing roots and symlinked parent routes."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            outside = root / "PRIVATE-OUTSIDE"
            (outside / "nested").mkdir(parents=True)
            (outside / "nested" / "PRIVATE.md").write_text(
                "PRIVATE ROOT BODY", encoding="utf-8"
            )
            (vault / "root-link").symlink_to(outside, target_is_directory=True)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki", "missing", "root-link/nested"],
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        codes = {(item["path"], item["code"]) for item in report["findings"]}
        self.assertIn(("missing", "missing-recall-root"), codes)
        self.assertIn(("root-link/nested", "symlink-root"), codes)
        encoded = json.dumps(report)
        self.assertNotIn(str(outside), encoded)
        self.assertNotIn("PRIVATE ROOT BODY", encoded)

    def test_audit_classifies_commit_roots_without_touching_head_or_index(
        self,
    ) -> None:
        """Catches commit-root drift, unsafe resolution, and audit-side Git writes."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            safe_directory = vault / "wiki" / "safe-directory"
            safe_directory.mkdir()
            safe_markdown = vault / "wiki" / "safe.md"
            safe_markdown.write_text("safe\n", encoding="utf-8")
            (safe_directory / "note.md").write_text("safe\n", encoding="utf-8")
            non_markdown = vault / "wiki" / "state.txt"
            non_markdown.write_text("state\n", encoding="utf-8")
            private_link = vault / "wiki" / "private-link"
            private_link.symlink_to(vault / ".obsidian", target_is_directory=True)
            direct_link = vault / "wiki" / "direct-link"
            direct_link.symlink_to(safe_directory, target_is_directory=True)
            parent_link = vault / "wiki" / "parent-link"
            parent_link.symlink_to(safe_directory, target_is_directory=True)
            outside = root / "PRIVATE-OUTSIDE"
            outside.mkdir()
            outside_link = vault / "outside-link"
            outside_link.symlink_to(outside, target_is_directory=True)
            staged = vault / "daily" / "staged.md"
            staged.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)
            staged.write_text("PRIVATE STAGED CONTENT\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(vault), "add", "--", "daily/staged.md"],
                check=True,
            )

            private_absolute = root / "PRIVATE-ABSOLUTE-COMMIT-ROOT"
            commit_paths = [
                str(private_absolute),
                "wiki/../projects",
                "wiki/.private",
                "wiki/private-link",
                "outside-link",
                "wiki/direct-link",
                "wiki/parent-link/note.md",
                "wiki/missing",
                "wiki/state.txt",
                "wiki",
                "wiki/safe.md",
                ".",
            ]
            config_path = self.write_config(root, vault, commit_paths=commit_paths)
            head_before = self.git_stdout(vault, "rev-parse", "HEAD")
            index_before = self.git_stdout(vault, "diff", "--cached", "--binary")
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                first = MODULE.audit_vault(config)
                second = MODULE.audit_vault(config)
            head_after = self.git_stdout(vault, "rev-parse", "HEAD")
            index_after = self.git_stdout(vault, "diff", "--cached", "--binary")

        self.assertEqual(first, second)
        commit_findings = [
            finding
            for finding in first["findings"]
            if finding["code"].startswith("commit-root-")
        ]
        self.assertEqual(
            [(item.get("field"), item["code"]) for item in commit_findings],
            [
                ("commit_paths[0]", "commit-root-absolute"),
                ("commit_paths[1]", "commit-root-parent"),
                ("commit_paths[2]", "commit-root-private"),
                ("commit_paths[3]", "commit-root-private"),
                ("commit_paths[4]", "commit-root-escape"),
                ("commit_paths[5]", "commit-root-symlink"),
                ("commit_paths[6]", "commit-root-symlink"),
                ("commit_paths[7]", "commit-root-missing"),
                ("commit_paths[8]", "commit-root-shape"),
                ("commit_paths[11]", "commit-root-unsafe"),
            ],
        )
        self.assertFalse(
            any(
                item.get("field") in {"commit_paths[9]", "commit_paths[10]"}
                for item in commit_findings
            )
        )
        self.assertEqual(head_before, head_after)
        self.assertEqual(index_before, index_after)
        encoded = json.dumps(first)
        for secret in (
            str(private_absolute),
            str(outside),
            str(vault),
            "PRIVATE STAGED CONTENT",
        ):
            self.assertNotIn(secret, encoded)

    def test_audit_reports_qmd_mapping_boundaries_and_safe_provider_summary(
        self,
    ) -> None:
        """Catches unsafe collection roots and provider-summary path leakage."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "qmd-target"
            target.mkdir()
            (vault / "wiki" / "qmd-direct").symlink_to(
                target, target_is_directory=True
            )
            (vault / "wiki" / "qmd-parent").symlink_to(
                target, target_is_directory=True
            )
            outside_target = root / "PRIVATE-QMD-OUTSIDE"
            outside_target.mkdir()
            (vault / "wiki" / "qmd-escape").symlink_to(
                outside_target, target_is_directory=True
            )
            collections = [
                "safe",
                "missing",
                "direct",
                "parent",
                "escape",
            ]
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki"],
                recall_provider="auto",
                qmd_enabled=True,
                qmd_collections=collections,
                qmd_collection_roots={
                    "safe": "wiki",
                    "missing": "wiki/qmd-missing",
                    "direct": "wiki/qmd-direct",
                    "parent": "wiki/qmd-parent/nested",
                    "escape": "wiki/qmd-escape",
                },
            )
            version = subprocess.CompletedProcess(
                ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
            )
            status = subprocess.CompletedProcess(
                ["qmd", "status"], 0, stdout=qmd_status_output(collections), stderr=""
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE.shutil,
                    "which",
                    return_value="/PRIVATE/QMD/EXECUTABLE",
                ),
                mock.patch.object(
                    MODULE.subprocess, "run", side_effect=[version, status]
                ),
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        mapping_findings = [
            (item.get("field"), item["code"])
            for item in report["findings"]
            if item["code"].startswith("qmd-root-")
        ]
        self.assertEqual(
            mapping_findings,
            [
                ("qmd_collection_roots[missing]", "qmd-root-missing"),
                ("qmd_collection_roots[direct]", "qmd-root-symlink"),
                ("qmd_collection_roots[parent]", "qmd-root-symlink"),
                ("qmd_collection_roots[escape]", "qmd-root-symlink"),
            ],
        )
        self.assertEqual(
            report["provider"],
            {
                "canonical": "obsidian-markdown",
                "configured": "auto",
                "active": "qmd",
                "qmd": {
                    "enabled": True,
                    "available": True,
                    "healthy": True,
                    "version": "qmd 2.8.3",
                    "collections": collections,
                },
            },
        )
        encoded = json.dumps(report)
        for secret in (
            "/PRIVATE/QMD/EXECUTABLE",
            "PRIVATE RAW STATUS",
            str(config_path),
            str(vault),
            str(outside_target),
        ):
            self.assertNotIn(secret, encoded)

    def test_audit_qmd_health_severity_matches_auto_and_strict_policy(self) -> None:
        """Catches silent provider failure or wrong auto/strict severity."""
        cases = (
            ("auto", "unavailable", "warning", "qmd-unavailable", "native"),
            ("qmd", "unavailable", "error", "qmd-unavailable", None),
            ("qmd", "disabled", "error", "qmd-unavailable", None),
            ("auto", "unhealthy", "warning", "qmd-unhealthy", "qmd"),
            ("qmd", "unhealthy", "error", "qmd-unhealthy", "qmd"),
            ("native", "unhealthy", None, None, "native"),
        )
        for provider, health, severity, code, active in cases:
            with (
                self.subTest(provider=provider, health=health),
                tempfile.TemporaryDirectory() as temp,
            ):
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(
                    root,
                    vault,
                    recall_provider=provider,
                    qmd_enabled=health != "disabled",
                )
                if health in {"unavailable", "disabled"}:
                    executable = None
                    run_side_effect: list[object] = []
                else:
                    executable = "/PRIVATE/QMD/EXECUTABLE"
                    run_side_effect = [
                        subprocess.CompletedProcess(
                            ["qmd", "--version"],
                            0,
                            stdout="qmd 2.8.3\n",
                            stderr="",
                        ),
                        subprocess.CompletedProcess(
                            ["qmd", "status"],
                            1,
                            stdout="",
                            stderr="PRIVATE PROVIDER FAILURE /PRIVATE/CACHE",
                        ),
                    ]
                with (
                    mock.patch.dict(
                        os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                    ),
                    mock.patch.object(
                        MODULE.shutil, "which", return_value=executable
                    ),
                    mock.patch.object(
                        MODULE.subprocess, "run", side_effect=run_side_effect
                    ),
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)

                health_findings = [
                    item
                    for item in report["findings"]
                    if item["code"] in {"qmd-unavailable", "qmd-unhealthy"}
                ]
                if code is None:
                    self.assertEqual(health_findings, [])
                else:
                    self.assertEqual(
                        [(item["severity"], item["code"]) for item in health_findings],
                        [(severity, code)],
                    )
                self.assertEqual(report["provider"]["active"], active)
                encoded = json.dumps(report)
                for secret in (
                    "/PRIVATE/QMD/EXECUTABLE",
                    "PRIVATE PROVIDER FAILURE",
                    "/PRIVATE/CACHE",
                    str(config_path),
                    str(vault),
                ):
                    self.assertNotIn(secret, encoded)

    def test_configuration_rejects_outside_qmd_mapping_even_when_qmd_is_disabled(
        self,
    ) -> None:
        """Catches a dormant mapping reaching audit as accepted configuration."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki"],
                qmd_enabled=False,
                qmd_collections=["outside"],
                qmd_collection_roots={"outside": "projects"},
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                with self.assertRaisesRegex(
                    MODULE.ConfigurationError,
                    "qmd_collection_roots.*outside configured recall_roots",
                ):
                    MODULE.load_config()

    def test_audit_checks_default_commit_roots_only_when_auto_commit_is_active(
        self,
    ) -> None:
        """Catches defaults being hidden even though Stop can commit through them."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = root / "vault"
            (vault / "wiki").mkdir(parents=True)
            dormant_path = self.write_config(root, vault, auto_commit=False)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(dormant_path)}
            ):
                dormant, _ = MODULE.load_config()
                dormant_report = MODULE.audit_vault(dormant)

            active_path = self.write_config(root, vault, auto_commit=True)
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(active_path)}
            ):
                active, _ = MODULE.load_config()
                active_report = MODULE.audit_vault(active)

        self.assertNotIn(
            "commit-root-missing",
            {item["code"] for item in dormant_report["findings"]},
        )
        self.assertEqual(
            [
                (item["field"], item["code"])
                for item in active_report["findings"]
                if item["code"].startswith("commit-root-")
            ],
            [
                ("commit_paths[1]", "commit-root-missing"),
                ("commit_paths[2]", "commit-root-missing"),
                ("commit_paths[3]", "commit-root-missing"),
            ],
        )

    def test_audit_and_stop_share_safe_existing_and_tracked_deletion_roots(
        self,
    ) -> None:
        """Catches audit/writer drift for every safe configured-root shape."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            directory_note = vault / "wiki" / "safe-directory" / "note.md"
            directory_note.parent.mkdir()
            directory_note.write_text("before\n", encoding="utf-8")
            exact_note = vault / "wiki" / "safe-note.MD"
            exact_note.write_text("before\n", encoding="utf-8")
            deleted_note = vault / "projects" / "deleted-root" / "gone.MD"
            deleted_note.parent.mkdir()
            deleted_note.write_text("before\n", encoding="utf-8")
            self.init_git_vault(vault)

            directory_note.write_text("after\n", encoding="utf-8")
            exact_note.write_text("after\n", encoding="utf-8")
            deleted_note.unlink()
            deleted_note.parent.rmdir()
            config_path = self.write_config(
                root,
                vault,
                auto_commit=True,
                commit_paths=[
                    "wiki/safe-directory",
                    "wiki/safe-note.MD",
                    "projects/deleted-root",
                ],
            )
            head_before = self.git_stdout(vault, "rev-parse", "HEAD")
            index_before = self.git_stdout(vault, "diff", "--cached", "--binary")
            index_bytes_before = (vault / ".git" / "index").read_bytes()
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)
            self.assertEqual(head_before, self.git_stdout(vault, "rev-parse", "HEAD"))
            self.assertEqual(
                index_before, self.git_stdout(vault, "diff", "--cached", "--binary")
            )
            self.assertEqual(
                index_bytes_before, (vault / ".git" / "index").read_bytes()
            )

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "stop"],
                input="{}",
                text=True,
                capture_output=True,
                env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                check=False,
            )
            self.assertFalse(
                any(
                    item["code"].startswith("commit-root-")
                    for item in report["findings"]
                )
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {})
            self.assertEqual(
                self.git_stdout(
                    vault, "show", "--name-only", "--format="
                ).splitlines(),
                [
                    "projects/deleted-root/gone.MD",
                    "wiki/safe-directory/note.md",
                    "wiki/safe-note.MD",
                ],
            )

    def test_audit_and_stop_accept_staged_and_mixed_markdown_deletion_roots(
        self,
    ) -> None:
        """Catches index-only evidence and all-descendants-must-be-Markdown drift."""
        cases = (
            ("staged deletion", "projects/staged-root", True, ()),
            (
                "mixed deletion",
                "projects/mixed-root",
                False,
                (
                    "attachment.png",
                    "state.json",
                    ".private/secret.md",
                ),
            ),
        )
        for label, configured_root, stage_deletion, irrelevant_names in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                deletion_root = vault / configured_root
                deletion_root.mkdir()
                note = deletion_root / "gone.MD"
                note.write_text("before\n", encoding="utf-8")
                irrelevant_paths: list[Path] = []
                for name in irrelevant_names:
                    path = deletion_root / name
                    path.parent.mkdir(exist_ok=True)
                    path.write_text("irrelevant\n", encoding="utf-8")
                    irrelevant_paths.append(path)
                self.init_git_vault(vault)

                note.unlink()
                for path in irrelevant_paths:
                    path.unlink()
                private_directory = deletion_root / ".private"
                if private_directory.exists():
                    private_directory.rmdir()
                deletion_root.rmdir()
                relative_note = f"{configured_root}/gone.MD"
                if stage_deletion:
                    subprocess.run(
                        ["git", "-C", str(vault), "add", "-A", "--", relative_note],
                        check=True,
                        capture_output=True,
                        text=True,
                    )

                config_path = self.write_config(
                    root,
                    vault,
                    auto_commit=True,
                    commit_paths=[configured_root],
                )
                head_before = self.git_stdout(vault, "rev-parse", "HEAD")
                index_bytes_before = (vault / ".git" / "index").read_bytes()
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)

                self.assertFalse(
                    any(
                        item["code"].startswith("commit-root-")
                        for item in report["findings"]
                    )
                )
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    index_bytes_before, (vault / ".git" / "index").read_bytes()
                )

                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "stop"],
                    input="{}",
                    text=True,
                    capture_output=True,
                    env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                    check=False,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {})
                self.assertNotEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    self.git_stdout(
                        vault, "show", "--name-only", "--format="
                    ).splitlines(),
                    [relative_note],
                )
                remaining = self.git_stdout(vault, "status", "--porcelain")
                self.assertNotIn(relative_note, remaining)
                for path in irrelevant_paths:
                    self.assertIn(path.relative_to(vault).as_posix(), remaining)

    def test_audit_and_stop_reject_absent_clean_index_entries_as_deletions(
        self,
    ) -> None:
        """Catches skip-worktree/assume-unchanged absence masquerading as deletion."""
        flags = ("--skip-worktree", "--assume-unchanged")
        for flag in flags:
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                target = vault / "wiki" / "hidden.md"
                target.write_text("before\n", encoding="utf-8")
                self.init_git_vault(vault)
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(vault),
                        "update-index",
                        flag,
                        "--",
                        "wiki/hidden.md",
                    ],
                    check=True,
                )
                target.unlink()
                config_path = self.write_config(
                    root,
                    vault,
                    auto_commit=True,
                    commit_paths=["wiki/hidden.md"],
                )
                head_before = self.git_stdout(vault, "rev-parse", "HEAD")
                index_bytes_before = (vault / ".git" / "index").read_bytes()
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)

                self.assertEqual(
                    [
                        (item.get("field"), item["code"])
                        for item in report["findings"]
                        if item["code"].startswith("commit-root-")
                    ],
                    [("commit_paths[0]", "commit-root-missing")],
                )
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    index_bytes_before, (vault / ".git" / "index").read_bytes()
                )

                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "stop"],
                    input="{}",
                    text=True,
                    capture_output=True,
                    env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                    check=False,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("systemMessage", json.loads(result.stdout))
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    index_bytes_before, (vault / ".git" / "index").read_bytes()
                )

    def test_raw_deletion_evidence_rejects_unsafe_or_malformed_records(self) -> None:
        """Catches malformed, non-deletion, unmerged, or symlink evidence."""
        old_object = "1" * 40
        new_object = "2" * 40
        zero_object = "0" * 40
        cases = (
            ("malformed", "not-a-raw-record\0wiki/gone.md\0"),
            (
                "modified",
                f":100644 100644 {old_object} {new_object} M\0wiki/gone.md\0",
            ),
            (
                "unmerged",
                f":000000 100644 {zero_object} {new_object} U\0wiki/gone.md\0",
            ),
            (
                "symlink deletion",
                f":120000 000000 {old_object} {zero_object} D\0wiki/gone.md\0",
            ),
        )
        with tempfile.TemporaryDirectory() as temp:
            vault = Path(temp) / "vault"
            (vault / ".git").mkdir(parents=True)
            for label, output in cases:
                completed = subprocess.CompletedProcess(
                    ["git", "diff"], 0, stdout=output, stderr=""
                )
                with (
                    self.subTest(label=label),
                    mock.patch.object(MODULE.shutil, "which", return_value="/usr/bin/git"),
                    mock.patch.object(
                        MODULE, "run_git", return_value=completed
                    ) as run,
                ):
                    accepted = MODULE._tracked_deleted_markdown_paths(
                        vault, "wiki/gone.md", exact=True
                    )

                self.assertFalse(accepted)
                self.assertEqual(
                    run.call_args.args,
                    (
                        vault,
                        [
                            "diff",
                            "--raw",
                            "-z",
                            "--no-renames",
                            "HEAD",
                            "--",
                            "wiki/gone.md",
                        ],
                    ),
                )

    def test_audit_and_stop_reject_the_same_unsafe_commit_roots_read_only(
        self,
    ) -> None:
        """Catches same-vault symlinks or unsafe roots accepted by the writer."""
        cases = (
            ("direct symlink", "wiki/direct-link", "commit-root-symlink"),
            ("parent symlink", "wiki/parent-link/note.md", "commit-root-symlink"),
            ("escape", "outside-link", "commit-root-escape"),
            ("private", "wiki/.private", "commit-root-private"),
            ("shape", "wiki/state.txt", "commit-root-shape"),
            ("missing", "wiki/missing", "commit-root-missing"),
        )
        for label, configured_root, expected_code in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.make_vault(root)
                safe = vault / "wiki" / "safe-target"
                safe.mkdir()
                (safe / "note.md").write_text("before\n", encoding="utf-8")
                (vault / "wiki" / "direct-link").symlink_to(
                    safe, target_is_directory=True
                )
                (vault / "wiki" / "parent-link").symlink_to(
                    safe, target_is_directory=True
                )
                outside = root / "outside"
                outside.mkdir()
                (vault / "outside-link").symlink_to(outside, target_is_directory=True)
                (vault / "wiki" / ".private").mkdir()
                (vault / "wiki" / "state.txt").write_text("state\n", encoding="utf-8")
                staged = vault / "daily" / "already-staged.md"
                staged.write_text("before\n", encoding="utf-8")
                self.init_git_vault(vault)
                staged.write_text("PRIVATE STAGED CONTENT\n", encoding="utf-8")
                subprocess.run(
                    ["git", "-C", str(vault), "add", "--", "daily/already-staged.md"],
                    check=True,
                )
                config_path = self.write_config(
                    root,
                    vault,
                    auto_commit=True,
                    commit_paths=[configured_root],
                )
                head_before = self.git_stdout(vault, "rev-parse", "HEAD")
                index_before = self.git_stdout(vault, "diff", "--cached", "--binary")
                index_bytes_before = (vault / ".git" / "index").read_bytes()
                with mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    config, _ = MODULE.load_config()
                    report = MODULE.audit_vault(config)
                self.assertEqual(
                    [(item.get("field"), item["code"]) for item in report["findings"]],
                    [("commit_paths[0]", expected_code)],
                )
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    index_before,
                    self.git_stdout(vault, "diff", "--cached", "--binary"),
                )
                self.assertEqual(
                    index_bytes_before, (vault / ".git" / "index").read_bytes()
                )

                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "stop"],
                    input="{}",
                    text=True,
                    capture_output=True,
                    env={**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                    check=False,
                )

                payload = json.loads(result.stdout)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("systemMessage", payload)
                self.assertEqual(
                    head_before, self.git_stdout(vault, "rev-parse", "HEAD")
                )
                self.assertEqual(
                    index_before,
                    self.git_stdout(vault, "diff", "--cached", "--binary"),
                )
                self.assertEqual(
                    index_bytes_before, (vault / ".git" / "index").read_bytes()
                )
                self.assertNotIn("PRIVATE STAGED CONTENT", json.dumps(report))

    def test_audit_checks_every_explicit_qmd_mapping_while_disabled(self) -> None:
        """Catches disabled mappings, parent links, and unused keys being hidden."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            target = vault / "wiki" / "qmd-target"
            target.mkdir()
            (vault / "wiki" / "qmd-direct").symlink_to(
                target, target_is_directory=True
            )
            (vault / "wiki" / "qmd-parent").symlink_to(
                target, target_is_directory=True
            )
            config_path = self.write_config(
                root,
                vault,
                recall_roots=["wiki"],
                qmd_enabled=False,
                qmd_collections=["missing", "direct", "parent"],
                qmd_collection_roots={
                    "missing": "wiki/qmd-missing",
                    "direct": "wiki/qmd-direct",
                    "parent": "wiki/qmd-parent/nested",
                    "unused": "wiki/qmd-unused",
                },
            )
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                report = MODULE.audit_vault(config)

        self.assertFalse(config["_qmd_collections_from_defaults"])
        self.assertFalse(config["_qmd_collection_roots_from_defaults"])
        self.assertEqual(
            [
                (item.get("field"), item["code"])
                for item in report["findings"]
                if item["code"].startswith("qmd-root-")
            ],
            [
                ("qmd_collection_roots[missing]", "qmd-root-missing"),
                ("qmd_collection_roots[direct]", "qmd-root-symlink"),
                ("qmd_collection_roots[parent]", "qmd-root-symlink"),
                ("qmd_collection_roots[unused]", "qmd-root-missing"),
            ],
        )

    def test_qmd_status_rejects_unbounded_version_and_survives_probe_failures(
        self,
    ) -> None:
        """Catches unbounded probes and failures that suppress the status check."""
        config = {
            "qmd_enabled": True,
            "qmd_collections": ["obsidian-wiki"],
        }
        healthy = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=qmd_status_output(["obsidian-wiki"]), stderr=""
        )
        long_version = subprocess.CompletedProcess(
            ["qmd", "--version"],
            0,
            stdout=f"qmd {'x' * 300}\nsecond line",
            stderr="",
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[long_version, healthy]
            ) as run,
        ):
            clipped = MODULE.qmd_status(config)
        self.assertEqual(clipped["version"], "")
        self.assertTrue(clipped["healthy"])
        self.assertEqual(run.call_args_list[0].args[0], ["/tmp/qmd", "--version"])
        self.assertEqual(run.call_args_list[0].kwargs["timeout"], 5)
        self.assertEqual(run.call_args_list[1].args[0], ["/tmp/qmd", "status"])

        timeout = subprocess.TimeoutExpired(["qmd", "--version"], 5)
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[timeout, healthy]
            ),
        ):
            timed_out = MODULE.qmd_status(config)
        self.assertEqual(timed_out["version"], "")
        self.assertTrue(timed_out["healthy"])

        malformed = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout=None, stderr=None
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[malformed, healthy]
            ),
        ):
            malformed_report = MODULE.qmd_status(config)
        self.assertEqual(malformed_report["version"], "")
        self.assertTrue(malformed_report["healthy"])

        with (
            mock.patch.object(MODULE.shutil, "which", return_value=None),
            mock.patch.object(
                MODULE.subprocess,
                "run",
                side_effect=AssertionError("missing QMD must not be executed"),
            ),
        ):
            missing = MODULE.qmd_status(config)
        self.assertEqual(missing["version"], "")
        self.assertFalse(missing["available"])
        self.assertNotIn("healthy", missing)

    def test_qmd_version_probe_is_strict_and_runs_while_disabled(self) -> None:
        """Catches stderr/path leakage and enabled-only version discovery."""
        disabled = {
            "qmd_enabled": False,
            "qmd_collections": ["obsidian-wiki"],
        }
        canonical = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", return_value=canonical
            ) as run,
        ):
            disabled_report = MODULE.qmd_status(disabled)
        self.assertEqual(disabled_report["version"], "qmd 2.8.3")
        self.assertNotIn("healthy", disabled_report)
        self.assertEqual(len(run.call_args_list), 1)
        self.assertEqual(run.call_args.args[0], ["/opt/bin/qmd", "--version"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

        enabled = {**disabled, "qmd_enabled": True}
        healthy = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=qmd_status_output(["obsidian-wiki"]), stderr=""
        )
        hostile_versions = (
            subprocess.CompletedProcess(
                ["qmd", "--version"],
                1,
                stdout="",
                stderr="PRIVATE /vault/.raw/token qmd 2.8.3",
            ),
            subprocess.CompletedProcess(
                ["qmd", "--version"],
                0,
                stdout="qmd 2.8.3 /PRIVATE/EXECUTABLE\n",
                stderr="",
            ),
            subprocess.CompletedProcess(
                ["qmd", "--version"],
                0,
                stdout="qmd 2.8.3\nadditional diagnostics",
                stderr="",
            ),
            subprocess.CompletedProcess(
                ["qmd", "--version"],
                0,
                stdout="qmd 2.8.3\n",
                stderr="PRIVATE SECRET DIAGNOSTIC",
            ),
        )
        for hostile in hostile_versions:
            with (
                self.subTest(version=hostile),
                mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
                mock.patch.object(
                    MODULE.subprocess, "run", side_effect=[hostile, healthy]
                ) as run,
            ):
                report = MODULE.qmd_status(enabled)
            self.assertEqual(report["version"], "")
            self.assertTrue(report["healthy"])
            self.assertEqual(
                [call.args[0] for call in run.call_args_list],
                [["/tmp/qmd", "--version"], ["/tmp/qmd", "status"]],
            )
            encoded = json.dumps(report)
            for secret in (
                "PRIVATE",
                "/vault/.raw/token",
                "/PRIVATE/EXECUTABLE",
                "SECRET DIAGNOSTIC",
            ):
                self.assertNotIn(secret, encoded)

    def test_qmd_version_decode_errors_are_safe_enabled_and_disabled(self) -> None:
        """Catches text decoding failures escaping or suppressing health checks."""
        healthy = subprocess.CompletedProcess(
            ["qmd", "status"], 0, stdout=qmd_status_output(["obsidian-wiki"]), stderr=""
        )
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                decode_error = UnicodeDecodeError(
                    "utf-8", b"\xff", 0, 1, "invalid provider output"
                )
                side_effects: list[object] = [decode_error]
                if enabled:
                    side_effects.append(healthy)
                with (
                    mock.patch.object(
                        MODULE.shutil, "which", return_value="/opt/bin/qmd"
                    ),
                    mock.patch.object(
                        MODULE.subprocess, "run", side_effect=side_effects
                    ) as run,
                ):
                    report = MODULE.qmd_status(
                        {
                            "qmd_enabled": enabled,
                            "qmd_collections": ["obsidian-wiki"],
                        }
                    )

                self.assertEqual(report["version"], "")
                if enabled:
                    self.assertTrue(report["healthy"])
                    self.assertEqual(
                        [call.args[0] for call in run.call_args_list],
                        [
                            ["/opt/bin/qmd", "--version"],
                            ["/opt/bin/qmd", "status"],
                        ],
                    )
                else:
                    self.assertNotIn("healthy", report)
                    self.assertEqual(len(run.call_args_list), 1)

    def test_qmd_status_decode_error_returns_fixed_unhealthy_state(self) -> None:
        """Catches malformed status bytes escaping or entering provider output."""
        version = subprocess.CompletedProcess(
            ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
        )
        decode_error = UnicodeDecodeError(
            "utf-8",
            b"\xffPRIVATE STATUS BYTES",
            0,
            1,
            "PRIVATE DECODER DETAIL",
        )
        with (
            mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=[version, decode_error]
            ),
        ):
            report = MODULE.qmd_status(
                {"qmd_enabled": True, "qmd_collections": ["obsidian-wiki"]}
            )

        self.assertFalse(report["healthy"])
        self.assertEqual(report["status"], "")
        self.assertNotIn("error", report)
        encoded = json.dumps(report)
        for secret in (
            "PRIVATE STATUS BYTES",
            "PRIVATE DECODER DETAIL",
            "UnicodeDecodeError",
            "Traceback",
        ):
            self.assertNotIn(secret, encoded)

    def test_provider_status_contains_decode_failure_as_unhealthy_qmd(self) -> None:
        """Catches provider health aggregation losing malformed-status isolation."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root, vault, qmd_enabled=True, recall_provider="auto"
            )
            version = subprocess.CompletedProcess(
                ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
            )
            decode_error = UnicodeDecodeError(
                "utf-8", b"\xffPRIVATE PROVIDER BYTES", 0, 1, "invalid"
            )
            with (
                mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ),
                mock.patch.object(
                    MODULE.shutil, "which", return_value="/opt/bin/qmd"
                ),
                mock.patch.object(
                    MODULE.subprocess,
                    "run",
                    side_effect=[version, decode_error],
                ),
            ):
                config, _ = MODULE.load_config()
                report = MODULE.recall_provider_status(config)

        self.assertFalse(report["providers"]["qmd"]["healthy"])
        self.assertEqual(report["providers"]["qmd"]["status"], "")
        self.assertNotIn("PRIVATE PROVIDER BYTES", json.dumps(report))

    def test_audit_completes_on_qmd_status_decode_error_with_policy_exit(self) -> None:
        """Catches malformed QMD bytes aborting audit or changing auto/strict exits."""
        for provider, expected_status, severity in (
            ("auto", 0, "warning"),
            ("qmd", 1, "error"),
        ):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as temp,
            ):
                root = Path(temp)
                vault = self.make_vault(root)
                config_path = self.write_config(
                    root,
                    vault,
                    qmd_enabled=True,
                    recall_provider=provider,
                )
                version = subprocess.CompletedProcess(
                    ["qmd", "--version"], 0, stdout="qmd 2.8.3\n", stderr=""
                )
                decode_error = UnicodeDecodeError(
                    "utf-8",
                    b"\xffPRIVATE AUDIT BYTES",
                    0,
                    1,
                    "PRIVATE AUDIT DETAIL",
                )
                with (
                    mock.patch.dict(
                        os.environ,
                        {"OBSIDIAN_MEMORY_CONFIG": str(config_path)},
                    ),
                    mock.patch.object(
                        MODULE.shutil, "which", return_value="/opt/bin/qmd"
                    ),
                    mock.patch.object(
                        MODULE.subprocess,
                        "run",
                        side_effect=[version, decode_error],
                    ),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    status = MODULE.audit(True)

                self.assertEqual(status, expected_status)
                self.assertEqual(stderr.getvalue(), "")
                report = json.loads(stdout.getvalue())
                self.assertEqual(report["files_scanned"], 3)
                self.assertEqual(
                    [
                        (item["severity"], item["code"])
                        for item in report["findings"]
                        if item["code"] == "qmd-unhealthy"
                    ],
                    [(severity, "qmd-unhealthy")],
                )
                combined = stdout.getvalue() + stderr.getvalue()
                for secret in (
                    "PRIVATE AUDIT BYTES",
                    "PRIVATE AUDIT DETAIL",
                    "UnicodeDecodeError",
                    "Traceback",
                ):
                    self.assertNotIn(secret, combined)

    def test_audit_extended_findings_preserve_bounds_counts_privacy_and_bytes(
        self,
    ) -> None:
        """Catches route findings that bypass Task 4 bounds or mutate notes."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for index in range(205):
                (vault / "wiki" / f"route-{index:03}.md").write_text(
                    "---\n"
                    "status: superseded\n"
                    f"superseded_by: '[[PRIVATE-MISSING-{index:03}]]'\n"
                    "---\n"
                    "PRIVATE NOTE BODY\n",
                    encoding="utf-8",
                )
            config_path = self.write_config(root, vault)
            before = {
                path.relative_to(vault).as_posix(): path.read_bytes()
                for path in vault.rglob("*")
                if path.is_file()
            }
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            ):
                config, _ = MODULE.load_config()
                first = MODULE.audit_vault(config)
                second = MODULE.audit_vault(config)
            after = {
                path.relative_to(vault).as_posix(): path.read_bytes()
                for path in vault.rglob("*")
                if path.is_file()
            }

        self.assertEqual(first, second)
        self.assertEqual(first["counts"], {"errors": 205, "warnings": 0})
        self.assertEqual(len(first["findings"]), MODULE.MAX_AUDIT_FINDINGS)
        self.assertEqual(first["findings"][0]["path"], "wiki/route-000.md")
        self.assertEqual(first["findings"][-1]["path"], "wiki/route-199.md")
        self.assertTrue(first["truncated"])
        self.assertFalse(first["ok"])
        self.assertEqual(before, after)
        encoded = json.dumps(first)
        for secret in (
            str(vault),
            "PRIVATE-MISSING",
            "PRIVATE NOTE BODY",
        ):
            self.assertNotIn(secret, encoded)

    def write_files(self, vault: Path, files: dict[str, str]) -> None:
        for relative, text in files.items():
            target = vault / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def write_lint_vault(self, root: Path, extra: dict[str, str] | None = None) -> Path:
        vault = root / "vault"
        front = "---\ntype: concept\nstatus: active\ncreated: 2026-01-01\n---\n"
        self.write_files(
            vault,
            {
                "CLAUDE.md": "# Rules\n",
                "wiki/hot.md": "---\ntype: hot\ncreated: 2026-01-01\n---\n# Hot\n\nShort capsule\n",
                "wiki/index.md": "---\ntype: meta\ncreated: 2026-01-01\n---\n[[wiki/concepts/alpha]]\n",
                "wiki/log.md": "---\ntype: meta\ncreated: 2026-01-01\n---\n",
                "wiki/concepts/alpha.md": front + "Body\n",
                "projects/_index.md": "---\ntype: meta\ncreated: 2026-01-01\n---\n[[projects/alpha/README]]\n",
                "projects/alpha/README.md": (
                    f"---\ntype: project\nstatus: active\ncreated: 2026-01-01\nupdated: {dt.date.today()}\n---\n"
                ),
                "inbox/_index.md": "---\ntype: meta\ncreated: 2026-01-01\n---\n",
                **(extra or {}),
            },
        )
        return vault

    def lint_findings(self, vault: Path, **options: int) -> list[tuple[str, str, str | None]]:
        report = MODULE.lint_vault({"vault": vault}, **options)
        return [(f["code"], f["path"], f.get("field")) for f in report["findings"]]

    def test_lint_clean_vault_reports_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp))
            report = MODULE.lint_vault({"vault": vault})
        self.assertEqual(report["findings"], [])
        self.assertTrue(report["ok"])
        self.assertFalse(report["truncated"])

    def test_lint_frontmatter_missing_exempts_only_the_root_claude_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(
                Path(temp),
                {"wiki/concepts/bare.md": "no block\n", "projects/alpha/CLAUDE.md": "x\n"},
            )
            found = self.lint_findings(vault)
        self.assertIn(("frontmatter-missing", "wiki/concepts/bare.md", None), found)
        self.assertIn(("frontmatter-missing", "projects/alpha/CLAUDE.md", None), found)
        self.assertNotIn(("frontmatter-missing", "CLAUDE.md", None), found)
        self.assertNotIn(("frontmatter-missing", "wiki/concepts/alpha.md", None), found)

    def test_lint_frontmatter_keys_follow_the_per_type_requirements(self) -> None:
        notes = {
            "wiki/concepts/no-type.md": "---\ncreated: 2026-01-01\n---\n",
            "wiki/concepts/no-date.md": "---\ntype: concept\nstatus: active\n---\n",
            "wiki/concepts/no-status.md": "---\ntype: concept\ncreated: 2026-01-01\n---\n",
            "projects/alpha/decisions/0001-x.md": "---\ntype: decision\nstatus: accepted\ndate: 2026-01-01\n---\n",
            "projects/alpha/decisions/0002-x.md": "---\ntype: ddr\ncreated: 2026-01-01\n---\n",
            "projects/alpha/journal/2026-01-01.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
            "wiki/concepts/null-type.md": "---\ntype: null\ncreated: 2026-01-01\n---\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), notes)
            keyed = {
                (path, field)
                for code, path, field in self.lint_findings(vault)
                if code == "frontmatter-key"
            }
        self.assertEqual(
            keyed,
            {
                ("wiki/concepts/no-type.md", "type"),
                ("wiki/concepts/no-date.md", "created"),
                ("wiki/concepts/no-status.md", "status"),
                ("projects/alpha/decisions/0002-x.md", "status"),
                ("wiki/concepts/null-type.md", "type"),
            },
        )

    def test_lint_status_requirement_covers_exactly_the_documented_types(self) -> None:
        self.assertEqual(
            MODULE.LINT_STATUS_TYPES,
            {
                "project", "decision", "ddr", "design", "concept",
                "entity", "source", "question", "comparison", "domain",
            },
        )

    def test_lint_resolves_links_by_obsidian_rules(self) -> None:
        body = (
            "---\ntype: journal\ncreated: 2026-01-01\n---\n"
            "[[wiki/concepts/alpha]] [[wiki/concepts/alpha.md]] [[alpha]] [[concepts/alpha]]\n"
            "[[alpha|Alias]] [[alpha#Heading]] [[alpha^block]] [[Alpha]]\n"
            "| a |\n|---|\n| [[alpha\\|Alias]] |\n"
            "[[../concepts/alpha]] [[./sub/deep]] [[picture.png]] [[board.excalidraw]]\n"
            "[[#local]] [[README]]\n"
        )
        extra = {
            "wiki/journal/note.md": body,
            "wiki/journal/sub/deep.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
            "wiki/journal/assets/picture.png": "x",
            "wiki/diagrams/board.excalidraw.md": "x",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = [i for i in self.lint_findings(vault) if i[0] == "link-unresolved"]
        self.assertEqual(found, [])

    def test_lint_flags_unresolved_links_once_per_target(self) -> None:
        body = (
            "---\ntype: journal\ncreated: 2026-01-01\n---\n"
            "[[missing]] [[missing|again]] [[wiki/missing#h]] [[missing.png]] "
            "[[alpha\\|x]] [[projects/alpha]]\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), {"wiki/journal/note.md": body})
            report = MODULE.lint_vault({"vault": vault})
        details = [
            f["detail"] for f in report["findings"]
            if f["code"] == "link-unresolved" and f["path"] == "wiki/journal/note.md"
        ]
        self.assertEqual(len(details), 4)
        self.assertTrue(any("missing.png" in d for d in details))
        self.assertTrue(any("projects/alpha does" in d for d in details))

    def test_lint_suffix_match_accepts_one_or_many_candidates(self) -> None:
        extra = {
            "wiki/journal/note.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n[[a/dup]] [[b/dup]] [[dup]] [[x/dup]]\n",
            "projects/p1/a/dup.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
            "projects/p2/b/dup.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
            "projects/p3/a/dup.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            report = MODULE.lint_vault({"vault": vault})
        unresolved = [
            f["detail"] for f in report["findings"]
            if f["code"] == "link-unresolved" and f["path"] == "wiki/journal/note.md"
        ]
        self.assertEqual(len(unresolved), 1)
        self.assertIn("x/dup", unresolved[0])

    def test_lint_ignores_links_in_code_and_template_tags(self) -> None:
        body = (
            "---\ntype: journal\ncreated: 2026-01-01\n---\n"
            "`[[inline-missing]]` and ``[[double`tick]]`` here\n"
            "```\n[[fenced-missing]]\n```\n"
            "~~~md\n[[tilde-missing]]\n~~~\n"
            "[[<% tp.file.title %>]] [[real-missing]]\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), {"wiki/journal/note.md": body})
            report = MODULE.lint_vault({"vault": vault})
        details = [f["detail"] for f in report["findings"] if f["code"] == "link-unresolved"]
        self.assertEqual(len(details), 1)
        self.assertIn("real-missing", details[0])

    def test_lint_scan_skips_hidden_template_and_raw_trees(self) -> None:
        bare = "[[nowhere]]\n"
        extra = {
            f"{folder}/x.md": bare
            for folder in (
                ".raw", ".obsidian", ".trash", ".claude", "_templates",
                "Excalidraw", "projects/_TEMPLATE",
            )
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            report = MODULE.lint_vault({"vault": vault})
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["files_scanned"], 8)

    def test_lint_inbox_staleness_uses_filename_date_then_mtime(self) -> None:
        today = dt.date.today()
        fresh = f"inbox/{today.isoformat()}-fresh.md"
        extra = {
            "inbox/2020-01-01-old.md": "---\ntype: fleeting\ncreated: 2020-01-01\n---\n",
            fresh: "---\ntype: fleeting\ncreated: 2026-01-01\n---\n",
            "inbox/undated-old.md": "---\ntype: fleeting\ncreated: 2026-01-01\n---\n",
            "inbox/undated-new.md": "---\ntype: fleeting\ncreated: 2026-01-01\n---\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            os.utime(vault / "inbox" / "undated-old.md", (1_600_000_000,) * 2)
            default = {p for c, p, _ in self.lint_findings(vault) if c == "inbox-stale"}
            wide = {p for c, p, _ in self.lint_findings(vault, inbox_days=100_000) if c == "inbox-stale"}
            tight = {p for c, p, _ in self.lint_findings(vault, inbox_days=-1) if c == "inbox-stale"}
        self.assertEqual(default, {"inbox/2020-01-01-old.md", "inbox/undated-old.md"})
        self.assertEqual(wide, set())
        self.assertNotIn("inbox/_index.md", tight)
        self.assertIn(fresh, tight)

    def test_lint_capsule_checks_use_the_outside_project_capsule(self) -> None:
        hot = "wiki/hot.md"
        cases = {
            "---\ntype: hot\ncreated: 2026-01-01\n---\n# Hot\n": ["capsule-empty"],
            "# Hot\n\n## Alpha\nProject: alpha\n- private\n": ["capsule-empty"],
            "# Hot\n\n" + "Recent fact line\n" * 200: ["capsule-oversize"],
            "# Hot\n\nShort capsule\n": [],
        }
        for text, expected in cases.items():
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as temp:
                vault = self.write_lint_vault(Path(temp), {hot: text})
                found = [c for c, p, _ in self.lint_findings(vault) if p == hot and c.startswith("capsule")]
            self.assertEqual(found, expected)

    def test_lint_capsule_cap_follows_the_configured_context_tokens(self) -> None:
        text = "# Hot\n\n" + "word " * 120
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), {"wiki/hot.md": text})
            small = MODULE.lint_vault({"vault": vault, "max_context_tokens": 128})
            large = MODULE.lint_vault({"vault": vault, "max_context_tokens": 3000})
        self.assertEqual(small["counts"]["checks"]["capsule-oversize"], 1)
        self.assertEqual(large["counts"]["checks"]["capsule-oversize"], 0)

    def test_lint_index_missing_covers_wiki_pages_and_project_folders(self) -> None:
        fm = "---\ntype: concept\nstatus: active\ncreated: 2026-01-01\n---\n"
        extra = {
            "wiki/concepts/orphan.md": fm,
            "wiki/sources/skip/_index.md": fm,
            "wiki/global/records/a/rec.md": fm,
            "wiki/meta/lint-report-2026.md": fm,
            "wiki/meta/dashboard.md": fm,
            "projects/beta/README.md": "---\ntype: project\nstatus: active\ncreated: 2026-01-01\n---\n",
            "projects/_TEMPLATE/README.md": "x",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = {p for c, p, _ in self.lint_findings(vault) if c == "index-missing"}
        self.assertEqual(
            found, {"wiki/concepts/orphan.md", "wiki/meta/dashboard.md", "projects/beta"}
        )

    def lint_codes(self, vault: Path, code: str, **options: int) -> list[tuple[str, str | None]]:
        report = MODULE.lint_vault({"vault": vault}, **options)
        return [(f["path"], f.get("field")) for f in report["findings"] if f["code"] == code]

    def test_lint_link_ambiguous_flags_only_unqualified_names_matching_several_notes(self) -> None:
        head = "---\ntype: journal\ncreated: 2026-01-01\n---\n"
        extra = {
            "projects/alpha/hot.md": "---\ntype: hot\ncreated: 2026-01-01\n---\n",
            "wiki/journal/note.md": head + "[[hot]] [[hot|alias]] [[wiki/hot]] [[alpha]] [[Hot.md]]\n",
            "projects/alpha/journal/auto/digest.md": head + "[[hot]]\n",
            "_templates/beta.md": head,
            "wiki/concepts/beta.md": head,
            "wiki/journal/solo.md": head + "[[beta]]\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            report = MODULE.lint_vault({"vault": vault})
        found = [f for f in report["findings"] if f["code"] == "link-ambiguous"]
        self.assertEqual([f["path"] for f in found], ["wiki/journal/note.md"] * 2)
        self.assertTrue(all(f["severity"] == "warning" for f in found))
        self.assertTrue(all("2 notes" in f["detail"] for f in found))

    def test_lint_ddr_number_duplicate_reports_repeated_prefix_within_one_folder(self) -> None:
        head = "---\ntype: decision\nstatus: accepted\ndate: 2026-01-01\n---\n"
        extra = {
            "projects/alpha/decisions/0001-first.md": head,
            "projects/alpha/decisions/0001-second.md": head,
            "projects/alpha/decisions/0002-third.md": head,
            "projects/beta/decisions/0001-other.md": head,
            "projects/alpha/notes/0002-not-a-decision.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = self.lint_codes(vault, "ddr-number-duplicate")
        self.assertEqual(found, [("projects/alpha/decisions/0001-second.md", None)])

    def test_lint_synthesis_stale_compares_updated_with_newest_timeline_entry(self) -> None:
        def page(updated: str, timeline: str) -> str:
            return (
                f"---\ntype: concept\nstatus: active\ncreated: 2026-01-01\nupdated: {updated}\n---\n"
                f"# T\nSynthesis\n\n## Timeline\n{timeline}\n## Other\n- **2030-01-01** — ignored\n"
            )

        extra = {
            "wiki/concepts/stale.md": page("2026-02-01", "- **2026-01-05** — a\n- **2026-03-01** — b\n"),
            "wiki/concepts/fresh.md": page("2026-03-01", "- **2026-03-01** — b\n"),
            "wiki/concepts/empty.md": page("2026-03-01", ""),
            "wiki/concepts/undated.md": "---\ntype: concept\nstatus: active\ncreated: 2026-01-01\n---\n## Timeline\n- **2026-03-01** — b\n",
            "wiki/journal/elsewhere.md": page("2026-02-01", "- **2026-03-01** — b\n").replace("concept", "journal"),
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = self.lint_codes(vault, "synthesis-stale")
        self.assertEqual(found, [("wiki/concepts/stale.md", "updated")])

    def test_lint_type_unknown_flags_types_outside_the_vocabulary(self) -> None:
        def note(note_type: str) -> str:
            return f"---\ntype: {note_type}\ncreated: 2026-01-01\n---\n"

        extra = {
            "wiki/journal/odd.md": note("gizmo"),
            "wiki/journal/also-odd.md": note("Concept"),
            "wiki/journal/untyped.md": "---\ncreated: 2026-01-01\n---\n",
            **{f"wiki/journal/ok-{kind}.md": note(kind) for kind in sorted(MODULE.LINT_KNOWN_TYPES - MODULE.LINT_STATUS_TYPES)},
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = self.lint_codes(vault, "type-unknown")
        self.assertEqual(
            found, [("wiki/journal/also-odd.md", "type"), ("wiki/journal/odd.md", "type")]
        )

    def test_lint_type_vocabulary_covers_the_documented_and_template_types(self) -> None:
        self.assertTrue(MODULE.LINT_STATUS_TYPES <= MODULE.LINT_KNOWN_TYPES)
        self.assertTrue(
            {"journal", "daily", "meta", "hot", "inbox", "session-digest", "tasks", "moc", "fleeting", "diagram"}
            <= MODULE.LINT_KNOWN_TYPES
        )

    def test_lint_inbox_checkpoint_flags_checkpoint_slugs_and_headings(self) -> None:
        head = "---\ntype: inbox\ncreated: {}\n---\n".format(dt.date.today())
        extra = {
            "inbox/2026-01-01-desk-checkpoint.md": head + "# Desk\n",
            "inbox/2026-01-01-notes.md": head + "## Request\nx\n## Next steps\n- y\n",
            "inbox/2026-01-01-idea.md": head + "## Request\nonly one heading\n",
            "inbox/2026-01-01-plain.md": head + "# Plain idea\n",
            "wiki/journal/2026-01-01-checkpoint.md": head,
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            found = [p for p, _ in self.lint_codes(vault, "inbox-checkpoint")]
        self.assertEqual(
            found, ["inbox/2026-01-01-desk-checkpoint.md", "inbox/2026-01-01-notes.md"]
        )

    def test_lint_project_dormant_is_info_and_uses_the_threshold(self) -> None:
        today = dt.date.today()
        old = (today - dt.timedelta(days=120)).isoformat()
        recent = (today - dt.timedelta(days=10)).isoformat()

        def readme(status: str, updated: str) -> str:
            return f"---\ntype: project\nstatus: {status}\ncreated: 2025-01-01\nupdated: {updated}\n---\n"

        extra = {
            "projects/stale/README.md": readme("active", old),
            "projects/lively/README.md": readme("active", old),
            "projects/lively/journal/%s.md" % recent: "---\ntype: journal\ncreated: %s\n---\n" % recent,
            "projects/done/README.md": readme("done", old),
            "projects/fresh/README.md": readme("active", recent),
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            report = MODULE.lint_vault({"vault": vault})
            tight = self.lint_codes(vault, "project-dormant", dormant_days=5)
            loose = self.lint_codes(vault, "project-dormant", dormant_days=200)
        dormant = [f for f in report["findings"] if f["code"] == "project-dormant"]
        self.assertEqual([f["path"] for f in dormant], ["projects/stale/README.md"])
        self.assertEqual(dormant[0]["severity"], "info")
        self.assertEqual(report["counts"]["info"], 1)
        self.assertEqual(
            [p for p, _ in tight],
            ["projects/fresh/README.md", "projects/lively/README.md", "projects/stale/README.md"],
        )
        self.assertEqual(loose, [])

    def test_lint_findings_are_capped_with_full_counts_and_a_truncated_flag(self) -> None:
        extra = {
            f"wiki/journal/n{i}.md": "---\ntype: journal\ncreated: 2026-01-01\n---\n[[gone-%d]]\n" % i
            for i in range(5)
        }
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp), extra)
            with mock.patch.object(MODULE, "MAX_LINT_FINDINGS", 3):
                report = MODULE.lint_vault({"vault": vault})
        self.assertTrue(report["truncated"])
        self.assertEqual(len(report["findings"]), 3)
        self.assertEqual(report["counts"]["checks"]["link-unresolved"], 5)
        self.assertEqual(report["counts"]["warnings"], 10)
        self.assertGreater(MODULE.MAX_LINT_FINDINGS, MODULE.MAX_AUDIT_FINDINGS)

    def test_lint_cli_is_read_only_warning_only_and_shaped_like_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.write_lint_vault(root, {"wiki/concepts/bare.md": "[[gone]]\n"})
            config_path = self.write_config(root, vault)
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config_path)}

            def snapshot() -> dict[str, tuple[bytes, int]]:
                return {
                    str(p.relative_to(vault)): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in sorted(vault.rglob("*"))
                    if p.is_file()
                }

            before = snapshot()
            human = subprocess.run(
                [sys.executable, str(SCRIPT), "lint"],
                env=env, text=True, capture_output=True, check=False,
            )
            machine = subprocess.run(
                [sys.executable, str(SCRIPT), "lint", "--json", "--inbox-days", "3"],
                env=env, text=True, capture_output=True, check=False,
            )
            after = snapshot()
            config_path.write_text(json.dumps({"vault": str(root / "absent")}), encoding="utf-8")
            broken = subprocess.run(
                [sys.executable, str(SCRIPT), "lint"],
                env=env, text=True, capture_output=True, check=False,
            )
        self.assertEqual(before, after)
        self.assertEqual(human.returncode, 0)
        lines = human.stdout.splitlines()
        self.assertTrue(lines[0].startswith("lint: ok=true files="))
        self.assertIn("frontmatter-missing=1", lines[0])
        self.assertIn("link-unresolved=1", lines[0])
        self.assertIn("index-missing=1", lines[0])
        self.assertIn("truncated=false", lines[0])
        self.assertTrue(all(line.startswith("warning ") for line in lines[1:]))
        self.assertEqual(machine.returncode, 0)
        payload = json.loads(machine.stdout)
        self.assertEqual(
            set(payload), {"ok", "files_scanned", "counts", "truncated", "findings"}
        )
        self.assertEqual(set(payload["counts"]["checks"]), set(MODULE.LINT_CHECKS))
        self.assertEqual(payload["counts"]["warnings"], len(payload["findings"]))
        self.assertTrue(all(f["severity"] == "warning" for f in payload["findings"]))
        self.assertEqual(set(payload["counts"]), {"errors", "warnings", "info", "checks"})
        self.assertEqual(broken.returncode, 2)
        self.assertIn("configuration-error", broken.stderr)

    def test_yaml_null_scalars_are_absent_frontmatter_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            note = Path(temp) / "n.md"
            note.write_text(
                "---\nsuperseded_by: null\nsupersedes: ~\nvalid_until: Null\n"
                "empty:\nquoted: \"null\"\nword: nullable\ntags:\n  - null\n  - real\n---\n",
                encoding="utf-8",
            )
            document = MODULE.parse_frontmatter_document(note)
        self.assertNotIn("superseded_by", document)
        self.assertNotIn("supersedes", document)
        self.assertNotIn("valid_until", document)
        self.assertNotIn("empty", document)
        self.assertEqual(document["quoted"], "null")
        self.assertEqual(document["word"], "nullable")
        self.assertEqual(document["tags"], ["real"])

    def test_audit_ignores_null_superseded_by(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config = self.write_list_successor_vault(root)
            (vault / "wiki" / "nullish.md").write_text(
                "---\nmemory_class: fact\nstatus: active\nsuperseded_by: null\n---\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "named.md").write_text(
                "---\nstatus: superseded\nsuperseded_by: nobody\n---\n", encoding="utf-8"
            )
            report = MODULE.audit_vault(config)
        codes = {(f["path"], f["code"]) for f in report["findings"]}
        self.assertNotIn(("wiki/nullish.md", "supersession-missing"), codes)
        self.assertIn(("wiki/named.md", "supersession-missing"), codes)


    def qmd_lag_config(self, root: Path, vault: Path, **overrides: object) -> tuple[dict, Path]:
        config_path = self.write_config(root, vault, qmd_enabled=True, **overrides)
        with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
            config, _ = MODULE.load_config()
        return config, config_path

    def write_stamp(self, config_path: Path, updated_at: float) -> Path:
        stamp = MODULE.qmd_refresh_stamp_path(config_path)
        stamp.write_text(json.dumps({"updated_at": updated_at, "embedded": False}), encoding="utf-8")
        return stamp

    def touch_note(self, vault: Path, relative: str, mtime: float) -> None:
        target = vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("note\n", encoding="utf-8")
        os.utime(target, (mtime, mtime))

    def test_qmd_refresh_writes_stamp_only_after_every_command_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)
            stamp = MODULE.qmd_refresh_stamp_path(config_path)
            ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            bad = subprocess.CompletedProcess(args=[], returncode=3, stdout="", stderr="boom")
            env = {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
            ):
                with mock.patch.object(MODULE.subprocess, "run", side_effect=[ok, bad]):
                    self.assertEqual(MODULE.qmd_refresh(embed=True), 3)
                self.assertFalse(stamp.exists())
                before = time.time()
                with mock.patch.object(MODULE.subprocess, "run", return_value=ok):
                    self.assertEqual(MODULE.qmd_refresh(embed=True), 0)
                after = time.time()
            written = json.loads(stamp.read_text(encoding="utf-8"))
            self.assertTrue(before <= written["updated_at"] <= after)
            self.assertIs(written["embedded"], True)

    def age_refresh_run(self, config_path: Path, seconds: float) -> None:
        run_path = MODULE.qmd_refresh_run_path(config_path)
        run = json.loads(run_path.read_text(encoding="utf-8"))
        run["at"] = time.time() - seconds
        run_path.write_text(json.dumps(run), encoding="utf-8")

    def test_auto_refresh_runs_qmd_only_when_enabled_due_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)
            stamp = self.write_stamp(config_path, time.time() + 1)
            run_path = MODULE.qmd_refresh_run_path(config_path)
            ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            bad = subprocess.CompletedProcess(args=[], returncode=3, stdout="", stderr="boom")
            forbidden = AssertionError("qmd must not run")
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
            ):
                with mock.patch.object(MODULE.subprocess, "run", side_effect=forbidden):
                    self.assertEqual(MODULE.qmd_auto_refresh(embed=True), 0)
                self.assertFalse(run_path.exists())

                self.write_config(root, vault, qmd_enabled=True, auto_refresh_index=True)
                with mock.patch.object(MODULE.subprocess, "run", side_effect=forbidden):
                    self.assertEqual(MODULE.qmd_auto_refresh(embed=True), 0)
                self.assertEqual(MODULE.read_qmd_refresh_run(config_path)["detail"], "index current")

                self.touch_note(vault, "wiki/new.md", time.time() + 30)
                with mock.patch.object(MODULE.subprocess, "run", side_effect=forbidden):
                    MODULE.qmd_auto_refresh(embed=True)

                self.age_refresh_run(config_path, MODULE.QMD_AUTO_REFRESH_INTERVAL_SECONDS + 1)
                with mock.patch.object(MODULE.subprocess, "run", return_value=ok) as run:
                    MODULE.qmd_auto_refresh(embed=True)
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [["/opt/bin/qmd", "update"], ["/opt/bin/qmd", "embed"]],
                )
                self.assertIs(json.loads(stamp.read_text(encoding="utf-8"))["embedded"], True)
                self.assertEqual(
                    MODULE.read_qmd_refresh_run(config_path)["detail"], "refreshed with embeddings"
                )

                self.age_refresh_run(config_path, MODULE.QMD_AUTO_REFRESH_INTERVAL_SECONDS + 1)
                with mock.patch.object(MODULE.subprocess, "run", side_effect=[ok, bad]):
                    MODULE.qmd_auto_refresh(embed=True)
                failed = MODULE.read_qmd_refresh_run(config_path)
                self.assertIs(failed["ok"], False)
                self.assertEqual(failed["detail"], "embed exited 3: boom")

                self.age_refresh_run(config_path, MODULE.QMD_AUTO_REFRESH_INTERVAL_SECONDS + 1)
                with mock.patch.object(MODULE.subprocess, "run", side_effect=forbidden):
                    MODULE.qmd_auto_refresh(embed=True)
                self.age_refresh_run(config_path, MODULE.QMD_AUTO_REFRESH_RETRY_SECONDS + 1)
                with mock.patch.object(MODULE.subprocess, "run", return_value=ok) as run:
                    MODULE.qmd_auto_refresh(embed=True)
                self.assertEqual(run.call_count, 2)
                self.assertIs(MODULE.read_qmd_refresh_run(config_path)["ok"], True)

    def test_auto_refresh_records_a_missing_qmd_as_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True, auto_refresh_index=True)
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value=None),
                mock.patch.object(MODULE.subprocess, "run", side_effect=AssertionError("qmd")),
            ):
                self.assertEqual(MODULE.qmd_auto_refresh(embed=True), 0)
            run = MODULE.read_qmd_refresh_run(config_path)
            self.assertIs(run["ok"], False)
            self.assertIn("qmd", run["detail"].lower())

    def test_refreshes_skip_while_another_refresh_holds_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True, auto_refresh_index=True)
            err = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", side_effect=AssertionError("qmd")),
                contextlib.redirect_stderr(err),
                MODULE.qmd_refresh_lock(config_path),
            ):
                self.assertEqual(MODULE.qmd_auto_refresh(embed=True), 0)
                self.assertEqual(MODULE.qmd_refresh(embed=True), 1)
            self.assertFalse(MODULE.qmd_refresh_run_path(config_path).exists())
            self.assertIn("another QMD refresh is in progress", err.getvalue())

    def test_auto_refresh_due_honours_interval_and_failure_backoff(self) -> None:
        import random

        rng = random.Random()
        with tempfile.TemporaryDirectory() as temp:
            config_path = Path(temp) / "config.json"
            run_path = MODULE.qmd_refresh_run_path(config_path)
            self.assertTrue(MODULE.qmd_auto_refresh_due(config_path, time.time()))
            for _ in range(200):
                ok = rng.random() < 0.5
                at = rng.uniform(0, 2_000_000_000)
                age = rng.choice([0.0, rng.uniform(-5000, 5000), rng.uniform(0, 8000)])
                run_path.write_text(json.dumps({"ok": ok, "at": at, "detail": "x"}), encoding="utf-8")
                wait = (
                    MODULE.QMD_AUTO_REFRESH_INTERVAL_SECONDS
                    if ok
                    else MODULE.QMD_AUTO_REFRESH_RETRY_SECONDS
                )
                expected = not 0 <= age < wait
                self.assertEqual(
                    MODULE.qmd_auto_refresh_due(config_path, at + age),
                    expected,
                    f"ok={ok} at={at!r} age={age!r}",
                )

    def test_hooks_start_a_detached_refresh_only_when_enabled_and_due(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True)

            def run_hooks() -> mock.Mock:
                with (
                    mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                    mock.patch.object(MODULE, "spawn_detached") as detached,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"cwd": str(root)}))):
                        self.assertEqual(MODULE.session_start(), 0)
                    with mock.patch.object(sys, "stdin", io.StringIO("{}")):
                        self.assertEqual(MODULE.stop_hook(), 0)
                return detached

            run_hooks().assert_not_called()
            self.write_config(root, vault, qmd_enabled=True, auto_refresh_index=True)
            detached = run_hooks()
            self.assertEqual(
                detached.call_args_list,
                [mock.call(["refresh-index", "--embed", "--auto"])] * 2,
            )
            MODULE.record_qmd_refresh_run(config_path, True, "running")
            run_hooks().assert_not_called()
            self.write_config(root, vault, qmd_enabled=False, auto_refresh_index=True)
            self.age_refresh_run(config_path, MODULE.QMD_AUTO_REFRESH_INTERVAL_SECONDS + 1)
            run_hooks().assert_not_called()

    def test_auto_refresh_replaces_stale_warnings_with_failures_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=True, auto_refresh_index=True)
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["index"]["auto_refresh"], "pending")
            self.assertEqual(report["attention"], [])
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            self.assertNotIn("qmd index", MODULE.bounded_context(config))

            MODULE.record_qmd_refresh_run(config_path, True, "running")
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["index"]["auto_refresh"], "running")
            self.assertEqual(report["attention"], [])

            MODULE.record_qmd_refresh_run(config_path, False, "embed exited 3: boom")
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["index"]["auto_refresh"], "failed")
            self.assertEqual(
                report["attention"],
                [
                    {
                        "code": "index-refresh-failed",
                        "detail": "background QMD refresh failed: embed exited 3: boom",
                    }
                ],
            )
            self.assertIn(
                "- qmd index: background refresh failed: embed exited 3: boom",
                MODULE.bounded_context(config),
            )

    def test_qmd_index_lag_counts_only_newer_markdown_in_collection_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config, config_path = self.qmd_lag_config(root, vault)
            self.assertEqual(MODULE.qmd_index_lag(config), (None, None))
            self.write_stamp(config_path, BASE)
            self.touch_note(vault, "wiki/new.md", BASE + 1000)
            self.touch_note(vault, "projects/alpha/new.md", BASE + 1000)
            self.touch_note(vault, "wiki/old.md", BASE - 500)
            self.touch_note(vault, "wiki/data.txt", BASE + 1000)
            self.touch_note(vault, "inbox/outside.md", BASE + 1000)
            self.touch_note(vault, "wiki/.hidden/skip.md", BASE + 1000)
            self.assertEqual(MODULE.qmd_index_lag(config), (2, BASE))
            config_path.with_name("config.qmd-refresh.json").write_text("{", encoding="utf-8")
            self.assertEqual(MODULE.qmd_index_lag(config), (None, None))
            config_path.with_name("config.qmd-refresh.json").write_text(
                json.dumps({"updated_at": True}), encoding="utf-8"
            )
            self.assertEqual(MODULE.qmd_index_lag(config), (None, None))
            self.assertEqual(MODULE.qmd_index_lag({"vault": vault}), (None, None))

    def test_qmd_status_reports_index_lag_without_changing_health(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config, config_path = self.qmd_lag_config(root, vault)
            names = config["qmd_collections"]
            version = subprocess.CompletedProcess(["qmd"], 0, stdout="qmd 2.8.3\n", stderr="")
            status = subprocess.CompletedProcess(
                ["qmd"], 0, stdout=qmd_status_output(names), stderr=""
            )

            def report() -> dict:
                with (
                    mock.patch.object(MODULE.shutil, "which", return_value="/tmp/qmd"),
                    mock.patch.object(MODULE.subprocess, "run", side_effect=[version, status]),
                ):
                    return MODULE.qmd_status(config)

            missing = report()
            self.assertIsNone(missing["index_lag_files"])
            self.assertIsNone(missing["index_refreshed_at"])
            self.assertTrue(missing["healthy"])
            self.write_stamp(config_path, BASE)
            self.touch_note(vault, "wiki/new.md", BASE + 1000)
            stale = report()
            self.assertEqual(stale["index_lag_files"], 1)
            self.assertIsInstance(stale["index_refreshed_at"], str)
            self.assertTrue(stale["healthy"])

    def test_lint_qmd_index_stale_needs_missing_stamp_or_old_stamp_with_changes(self) -> None:
        now = time.time()
        cases = {
            "missing": (None, False, 1),
            "fresh-with-changes": (now - 3600, True, 0),
            "old-without-changes": (now - 3 * 86400, False, 0),
            "old-with-changes": (now - 3 * 86400, True, 1),
        }
        for label, (stamp_time, changed, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.write_lint_vault(root)
                config, config_path = self.qmd_lag_config(root, vault)
                if stamp_time is not None:
                    self.write_stamp(config_path, stamp_time)
                    for note in vault.rglob("*.md"):
                        os.utime(note, (stamp_time - 1000, stamp_time - 1000))
                if changed:
                    self.touch_note(vault, "wiki/concepts/alpha.md", now)
                report = MODULE.lint_vault(config)
                self.assertEqual(report["counts"]["checks"]["qmd-index-stale"], expected)
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(Path(temp))
            report = MODULE.lint_vault({"vault": vault, "qmd_enabled": False})
        self.assertEqual(report["counts"]["checks"]["qmd-index-stale"], 0)

    def test_session_start_qmd_line_only_when_stale_and_within_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config, config_path = self.qmd_lag_config(root, vault)
            self.assertIn("- qmd index: refresh stamp missing", MODULE.bounded_context(config))
            self.write_stamp(config_path, BASE)
            for index in range(MODULE.QMD_LAG_SESSION_FILES - 1):
                self.touch_note(vault, f"wiki/n{index}.md", BASE + 1000)
            self.assertNotIn("qmd index", MODULE.bounded_context(config))
            self.touch_note(vault, "wiki/last.md", BASE + 1000)
            context = MODULE.bounded_context(config)
            self.assertIn(
                f"- qmd index: {MODULE.QMD_LAG_SESSION_FILES} notes changed since refresh on "
                f"{dt.date.fromtimestamp(BASE).isoformat()}",
                context,
            )
            self.assertLessEqual(len(context), 3000)
            self.assertTrue(context.endswith("</obsidian-memory-context>"))
            config["qmd_enabled"] = False
            self.assertNotIn("qmd index", MODULE.bounded_context(config))

    def capsule_vault(self, root: Path, updated: str, journal: str | None) -> Path:
        vault = self.write_lint_vault(root)
        files = {
            "projects/alpha/hot.md": f"---\ntype: hot\nupdated: {updated}\n---\n# Hot\n\nAlpha capsule\n"
        }
        if journal:
            files[f"projects/alpha/journal/{journal}.md"] = "---\ntype: journal\n---\n"
        self.write_files(vault, files)
        return vault

    def test_lint_capsule_stale_for_project_and_global_capsules(self) -> None:
        cases = {
            ("2026-11-20", "2026-11-24"): 1,
            ("2026-11-24", "2026-11-24"): 0,
            ("2026-11-24", "2026-11-20"): 0,
            ("2026-11-24", None): 0,
            ("bogus", "2026-11-24"): 0,
        }
        for (updated, journal), expected in cases.items():
            with self.subTest(updated=updated, journal=journal), tempfile.TemporaryDirectory() as temp:
                vault = self.capsule_vault(Path(temp), updated, journal)
                findings = [
                    f for f in MODULE.lint_vault({"vault": vault})["findings"]
                    if f["code"] == "capsule-stale"
                ]
                self.assertEqual(len(findings), expected)
                if expected:
                    self.assertEqual(findings[0]["path"], "projects/alpha/hot.md")
                    self.assertIn("2026-11-20", findings[0]["detail"])
                    self.assertIn("2026-11-24", findings[0]["detail"])
        today = dt.date.today()
        for age, expected in ((45, 1), (10, 0)):
            with self.subTest(age=age), tempfile.TemporaryDirectory() as temp:
                stamp = (today - dt.timedelta(days=age)).isoformat()
                vault = self.write_lint_vault(
                    Path(temp),
                    {"wiki/hot.md": f"---\ntype: hot\nupdated: {stamp}\n---\n# Hot\n\nShort\n"},
                )
                default = MODULE.lint_vault({"vault": vault})["counts"]["checks"]
                tight = MODULE.lint_vault({"vault": vault}, capsule_days=5)["counts"]["checks"]
                self.assertEqual(default["capsule-stale"], expected)
                self.assertEqual(tight["capsule-stale"], 1)

    def test_lint_is_read_only_for_staleness_checks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.capsule_vault(root, "2026-11-20", "2026-11-24")
            config, _ = self.qmd_lag_config(root, vault)

            def snapshot() -> dict[str, tuple[bytes, int]]:
                return {
                    str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in sorted(root.rglob("*"))
                    if p.is_file()
                }

            before = snapshot()
            MODULE.lint_vault(config)
            self.assertEqual(before, snapshot())

    def test_active_capsule_header_names_staleness_only_when_stale(self) -> None:
        for updated, journal, expected in (
            ("2026-11-20", "2026-11-24", True),
            ("2026-11-24", "2026-11-24", False),
            ("2026-11-24", None, False),
        ):
            with self.subTest(updated=updated, journal=journal), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                vault = self.capsule_vault(root, updated, journal)
                config_path = self.write_config(root, vault)
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                    config, _ = MODULE.load_config()
                context = MODULE.bounded_context(config, str(root / "alpha"))
                self.assertIn("## Active capsule (projects/alpha/hot.md", context)
                self.assertEqual(
                    "; updated 2026-11-20; latest journal 2026-11-24)" in context, expected
                )
                outside = MODULE.bounded_context(config, str(root))
                self.assertNotIn("latest journal", outside)

    def eval_payload(self, paths: list[str], mode: str = "fast") -> dict:
        return {
            "provider": "native",
            "requested_provider": "native",
            "mode": "fast",
            "requested_mode": mode,
            "degraded": mode != "fast",
            "results": [{"path": path} for path in paths],
            "results_estimated_tokens": 10,
            "result_token_limit": 900,
            "filtered_stale": 0,
            "filtered_sensitive": 0,
        }

    def eval_case(self, **overrides: object):
        values = dict(
            id="c", query="q", mode="fast", provider="native", scope=None, top=None,
            max_tokens=None, expected_paths=(), any_of_paths=(), forbidden_paths=(),
            allow_degraded=False,
        )
        values.update(overrides)
        return MODULE.RecallEvalCase(**values)

    def test_evaluator_expect_empty_and_first_hit_rank(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, _ = self.qmd_lag_config(root, self.make_vault(root))
        paths = ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
        runner = lambda *a, **k: self.eval_payload(paths)
        empty = lambda *a, **k: self.eval_payload([])
        cases = [
            self.eval_case(id="ranked", expected_paths=("wiki/c.md", "wiki/b.md")),
            self.eval_case(id="anyof", any_of_paths=("wiki/zzz.md", "wiki/a.md")),
            self.eval_case(id="miss", expected_paths=("wiki/zzz.md",)),
            self.eval_case(id="no-expectation"),
            self.eval_case(id="must-be-empty", expect_empty=True),
        ]
        report = MODULE.evaluate_recall_cases(config, cases, recall_runner=runner)
        by_id = {c["id"]: c for c in report["cases"]}
        self.assertEqual(by_id["ranked"]["first_hit_rank"], 2)
        self.assertEqual(by_id["anyof"]["first_hit_rank"], 1)
        self.assertIsNone(by_id["miss"]["first_hit_rank"])
        self.assertIsNone(by_id["no-expectation"]["first_hit_rank"])
        self.assertTrue(by_id["no-expectation"]["passed"])
        self.assertFalse(by_id["must-be-empty"]["passed"])
        self.assertEqual(by_id["must-be-empty"]["reasons"], ["unexpected-results"])
        again = MODULE.evaluate_recall_cases(
            config, [self.eval_case(id="must-be-empty", expect_empty=True)], recall_runner=empty
        )
        self.assertTrue(again["cases"][0]["passed"])
        self.assertIsNone(again["cases"][0]["first_hit_rank"])

    def test_evaluator_fixture_validates_expect_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, _ = self.qmd_lag_config(root, self.make_vault(root))

            def load(**case: object):
                body = {
                    "id": "c", "query": "q", "mode": "fast", "provider": "native",
                    "expected_paths": [], "any_of_paths": [], "forbidden_paths": [],
                    **case,
                }
                fixture = root / "fixture.json"
                fixture.write_text(
                    json.dumps({"schema_version": 1, "cases": [body]}), encoding="utf-8"
                )
                return MODULE.load_recall_eval_suite(fixture, config)

            self.assertTrue(load(expect_empty=True)[0].expect_empty)
            self.assertFalse(load()[0].expect_empty)
            for bad in (
                {"expect_empty": "yes"},
                {"expect_empty": True, "mode": "hybrid"},
                {"expect_empty": True, "expected_paths": ["wiki/a.md"]},
                {"expect_empty": True, "any_of_paths": ["wiki/a.md"]},
            ):
                with self.subTest(bad), self.assertRaises(MODULE.EvaluationError):
                    load(**bad)

    def test_qmd_index_lag_ignores_auto_digest_folders(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config, config_path = self.qmd_lag_config(root, vault)
            self.write_stamp(config_path, BASE)
            self.touch_note(vault, "projects/alpha/journal/auto/2026-03-01-claude-abcdef12.md", BASE + 1000)
            self.touch_note(vault, "projects/alpha/journal/auto/deeper/x.md", BASE + 1000)
            self.touch_note(vault, "projects/beta/journal/auto/2026-03-01-codex-abcdef12.md", BASE + 1000)
            self.assertEqual(MODULE.qmd_index_lag(config)[0], 0)
            self.touch_note(vault, "projects/alpha/journal/2026-03-01.md", BASE + 1000)
            self.touch_note(vault, "projects/alpha/auto/kept.md", BASE + 1000)
            self.assertEqual(MODULE.qmd_index_lag(config)[0], 2)

    def test_lint_capsule_stale_ignores_the_auto_journal_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            vault = self.capsule_vault(Path(temp), "2026-11-20", None)
            self.write_files(
                vault,
                {
                    "projects/alpha/journal/auto/2026-11-24-claude-abcdef12.md": (
                        "---\ntype: session-digest\ncreated: 2026-11-24\n---\n# Digest\n"
                    )
                },
            )
            findings = MODULE.lint_vault({"vault": vault})["findings"]
        self.assertEqual([f for f in findings if f["code"] == "capsule-stale"], [])
        self.assertEqual(
            [f for f in findings if f["path"].startswith("projects/alpha/journal/auto/")], []
        )

    def test_project_paths_are_validated_when_the_configuration_loads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            invalid = (
                ["alpha"],
                {"relative/dir": "alpha"},
                {"/abs": ""},
                {"/abs": 7},
                {"": "alpha"},
                {f"/abs/{number}": "alpha" for number in range(65)},
            )
            for value in invalid:
                config_path = self.write_config(root, vault, project_paths=value)
                with self.subTest(value=str(value)[:40]), mock.patch.dict(
                    os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}
                ):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.load_config()
            config_path = self.write_config(root, vault, project_paths={"~/code/svc": "alpha"})
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
            self.assertEqual(
                config["project_paths"],
                {os.path.realpath(os.path.expanduser("~/code/svc")): "alpha"},
            )

    def test_project_paths_select_the_longest_mapped_directory_or_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            vault = self.make_vault(root)
            (vault / "projects" / "beta").mkdir()
            (vault / "projects" / "_hidden").mkdir()
            checkouts = root / "checkouts"
            service = checkouts / "service"
            (service / "deep").mkdir(parents=True)
            mapping = {str(checkouts): "alpha", str(service): "beta"}
            with mock.patch.object(MODULE.Path, "home", return_value=root / "home"):
                select = lambda cwd, paths=mapping: MODULE.session_project(vault, str(cwd), paths)
                self.assertEqual(select(service / "deep"), "beta")
                self.assertEqual(select(checkouts / "other"), "alpha")
                self.assertIsNone(select(root / "elsewhere"))
                self.assertIsNone(select(service, {str(service): "missing"}))
                self.assertIsNone(select(service, {str(service): "_hidden"}))
                self.assertEqual(select(root / "x" / "Alpha", {str(service): "missing"}), "alpha")

    def test_background_commit_streak_counts_consecutive_runs_that_are_not_ok(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, auto_commit=True)
            status_path = MODULE.stop_status_path(config_path)
            outcomes = [(False, "deferred: busy"), (False, "git commit failed"), (True, "vault is clean"), (False, "x")]
            streaks = []
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                for number, outcome in enumerate(outcomes):
                    with mock.patch.object(MODULE, "safe_commit_paths", return_value=outcome):
                        MODULE.stop_commit(f"run-{number}")
                    streaks.append(MODULE.read_stop_status(status_path)["streak"])
            self.assertEqual(streaks, [1, 2, 0, 1])

    def status_report(self, config_path: Path, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
            mock.patch.object(sys, "argv", ["obsidian_memory.py", "status", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            mock.patch.object(MODULE, "run_git", side_effect=AssertionError("git")),
            mock.patch.object(MODULE.subprocess, "Popen", side_effect=AssertionError("spawn")),
            mock.patch.object(MODULE.subprocess, "run", side_effect=AssertionError("spawn")),
        ):
            code = MODULE.main()
        return code, out.getvalue(), err.getvalue()

    def test_status_reports_commit_health_and_attention_without_running_git(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / ".git").mkdir()
            config_path = self.write_config(root, vault, auto_commit=True, qmd_enabled=True)
            code, out, _ = self.status_report(config_path, "--json", f"--cwd={root / 'alpha'}")
            self.assertEqual(code, 0)
            report = json.loads(out)
            self.assertEqual(
                list(report),
                ["ok", "vault", "project", "auto_digest", "counts", "commit", "index", "attention"],
            )
            self.assertEqual(report["project"], "alpha")
            self.assertEqual(report["counts"], {"tasks_open": 2, "inbox": 0})
            self.assertEqual(
                report["commit"],
                {"enabled": True, "state": "unknown", "streak": 0, "index_lock_age_seconds": None},
            )
            self.assertEqual(
                report["index"],
                {"provider": "qmd", "lag_files": None, "auto_refresh": "off", "refreshed_at": None},
            )
            self.assertEqual(
                report["attention"],
                [{"code": "index-stale", "detail": "QMD index refresh stamp is missing"}],
            )
            self.assertFalse(report["ok"])

            self.write_stamp(config_path, time.time())
            MODULE.write_stop_status(
                MODULE.stop_status_path(config_path),
                {"run_id": "r", "ok": False, "detail": "deferred: busy", "reported": True, "streak": 3},
            )
            lock = vault / ".git" / "index.lock"
            lock.write_text("", encoding="utf-8")
            old = time.time() - 700
            os.utime(lock, (old, old))
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["commit"]["state"], "deferred")
            self.assertEqual(report["commit"]["streak"], 3)
            self.assertGreaterEqual(report["commit"]["index_lock_age_seconds"], 700)
            self.assertEqual(
                [item["code"] for item in report["attention"]],
                ["commit-deferred", "index-lock-stale"],
            )
            self.assertEqual(
                report["attention"][0]["detail"],
                "last background commit deferred; 3 consecutive runs not ok",
            )
            self.assertTrue(lock.exists())

            fresh = time.time() - 30
            os.utime(lock, (fresh, fresh))
            MODULE.write_stop_status(
                MODULE.stop_status_path(config_path),
                {"run_id": "r", "ok": True, "detail": "vault is clean", "reported": True, "streak": 0},
            )
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["attention"], [])
            self.assertTrue(report["ok"])
            self.assertEqual(report["commit"]["state"], "ok")
            code, text, _ = self.status_report(config_path)
            self.assertEqual(code, 0)
            self.assertIn("status: ok", text)
            self.assertNotIn("{", text)

    def test_status_disabled_commit_raises_no_commit_attention_and_bad_config_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, auto_commit=False)
            MODULE.write_stop_status(
                MODULE.stop_status_path(config_path),
                {"run_id": "r", "ok": False, "detail": "git commit failed", "reported": True, "streak": 4},
            )
            report = json.loads(self.status_report(config_path, "--json")[1])
            self.assertEqual(report["commit"]["state"], "disabled")
            self.assertEqual(report["attention"], [])
            code, out, err = self.status_report(root / "missing.json", "--json")
            self.assertEqual((code, out), (1, ""))
            self.assertTrue(err.startswith("ERROR:"))

    def test_status_flags_a_capsule_that_trails_its_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.capsule_vault(root, "2026-11-20", "2026-11-24")
            config_path = self.write_config(root, vault)
            report = json.loads(self.status_report(config_path, "--json", f"--cwd={root / 'alpha'}")[1])
            self.assertEqual(
                report["attention"],
                [{"code": "capsule-stale", "detail": "project capsule is 4 days behind its newest journal entry"}],
            )

    def test_doctor_json_reports_commit_health(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, auto_commit=True)
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                contextlib.redirect_stdout(out),
            ):
                MODULE.doctor(True)
            self.assertEqual(
                json.loads(out.getvalue())["commit"],
                {"enabled": True, "state": "unknown", "streak": 0, "index_lock_age_seconds": None},
            )

    def test_native_recall_abstains_when_no_note_covers_the_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "bread.md").write_text(
                "# Bread\nA baking note about flour and water.\n", encoding="utf-8"
            )
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                found = MODULE.recall_payload(config, "flour water", "fast", 3)
                missed = MODULE.recall_payload(config, "flour kubernetes ingress", "fast", 3)
            self.assertEqual([hit["path"] for hit in found["results"]], ["wiki/bread.md"])
            self.assertFalse(found["abstained"])
            self.assertEqual(missed["results"], [])
            self.assertTrue(missed["abstained"])
            self.assertFalse(missed["degraded"])

    def test_native_fast_keeps_terms_the_gate_found_beyond_the_snippet_centre(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            for gap in (100, 330, 400):
                (vault / "wiki" / f"gap{gap}.md").write_text(
                    "# Notes\n\nzebracorn " + "x" * gap + " quokkaplan end.\n", encoding="utf-8"
                )
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(config, "zebracorn quokkaplan", "fast", 10)
            self.assertEqual(
                sorted(hit["path"] for hit in payload["results"]),
                ["wiki/gap100.md", "wiki/gap330.md", "wiki/gap400.md"],
            )
            self.assertFalse(payload["abstained"])
            self.assertNotIn("filtered_low_coverage", payload["diagnostics"])

    def test_native_fast_matches_single_and_non_ascii_terms(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            notes = {
                "soup.md": "# Заметка\n\nРецепт борща: свекла и капуста.\n",
                "dip.md": "# הערה\n\nמתכון לחומוס עם טחינה.\n",
                "bread.md": "# Bread\n\nFeed the sourdough starter daily.\n",
            }
            for name, text in notes.items():
                (vault / "wiki" / name).write_text(text, encoding="utf-8")
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                for query, path in (
                    ("sourdough", "wiki/bread.md"),
                    ("борща", "wiki/soup.md"),
                    ("חומוס", "wiki/dip.md"),
                ):
                    payload = MODULE.recall_payload(config, query, "fast", 3)
                    self.assertEqual([hit["path"] for hit in payload["results"]], [path], query)
                    self.assertFalse(payload["abstained"], query)
                missed = MODULE.recall_payload(config, "sourdough zeppelin", "fast", 3)
            self.assertEqual(missed["results"], [])
            self.assertTrue(missed["abstained"])

    def test_native_fast_results_must_cover_enough_query_terms(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, recall_provider="native")
            weak = [{"path": "wiki/a.md", "title": "A", "snippet": "alpha only", "score": 0.9}]
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                with mock.patch.object(
                    MODULE, "native_recall_candidates", return_value=(weak, {"files_scanned": 1})
                ):
                    payload = MODULE.recall_payload(config, "alpha beta gamma delta", "fast", 3)
            self.assertEqual(payload["results"], [])
            self.assertTrue(payload["abstained"])
            self.assertEqual(payload["diagnostics"]["filtered_low_coverage"], 1)

    def test_governance_filtered_results_do_not_count_as_abstention(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "old.md").write_text(
                "---\nstatus: deprecated\n---\n# Retired flux\nThe retired flux capacitor note.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(config, "retired flux capacitor", "fast", 3)
            self.assertEqual(payload["results"], [])
            self.assertEqual(payload["filtered_stale"], 1)
            self.assertFalse(payload["abstained"])

    def test_provider_failure_stays_degraded_and_abstains_only_without_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, recall_provider="auto", qmd_enabled=True)
            failed = subprocess.CompletedProcess(args=[], returncode=7, stdout="", stderr="down")
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value="/opt/bin/qmd"),
                mock.patch.object(MODULE.subprocess, "run", return_value=failed),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(config, "nothing matches this", "fast", 3)
            self.assertTrue(payload["degraded"])
            self.assertTrue(payload["abstained"])
            self.assertIn("QMD failed", payload["warnings"][0])

    def test_auto_with_qmd_disabled_by_config_is_not_degraded_in_fast_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "wiki" / "bread.md").write_text(
                "# Bread\nA baking note about flour and water.\n", encoding="utf-8"
            )
            config_path = self.write_config(
                root, vault, recall_provider="auto", qmd_enabled=False
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                fast = MODULE.recall_payload(config, "flour water", "fast", 3)
                semantic = MODULE.recall_payload(config, "flour water", "semantic", 3)
            self.assertEqual(fast["provider"], "native")
            self.assertFalse(fast["degraded"])
            self.assertNotIn("warnings", fast)
            self.assertIn("QMD is disabled", fast["selection_note"])
            self.assertEqual([hit["path"] for hit in fast["results"]], ["wiki/bread.md"])
            self.assertTrue(semantic["degraded"])
            self.assertEqual(semantic["mode"], "fast")
            self.assertEqual(len(semantic["warnings"]), 1)
            self.assertIn("does not support semantic", semantic["warnings"][0])

    def test_auto_with_qmd_enabled_but_missing_executable_stays_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(
                root, vault, recall_provider="auto", qmd_enabled=True
            )
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE.shutil, "which", return_value=None),
            ):
                config, _ = MODULE.load_config()
                payload = MODULE.recall_payload(config, "flour water", "fast", 3)
            self.assertEqual(payload["provider"], "native")
            self.assertTrue(payload["degraded"])
            self.assertIn("QMD is unavailable", payload["warnings"][0])
            self.assertNotIn("selection_note", payload)

    def test_explicit_qmd_provider_with_qmd_disabled_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            config_path = self.write_config(root, vault, qmd_enabled=False)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                with self.assertRaises(MODULE.ConfigurationError):
                    MODULE.recall_payload(config, "flour water", "fast", 3, provider="qmd")

    def test_project_boost_ranks_the_project_ahead_without_excluding_others(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "projects" / "beta").mkdir()
            (vault / "projects" / "beta" / "n.md").write_text(
                "# Cache design\nCache design decision, with a short tail.\n" + "pad " * 3,
                encoding="utf-8",
            )
            (vault / "wiki" / "cache-design.md").write_text(
                "# Cache design\nCache design decision: the cache design is settled.\n",
                encoding="utf-8",
            )
            config_path = self.write_config(root, vault, recall_provider="native")
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}):
                config, _ = MODULE.load_config()
                plain = MODULE.recall_payload(config, "cache design decision", "fast", 5)
                boosted = MODULE.recall_payload(
                    config, "cache design decision", "fast", 5, project="beta"
                )
                with self.assertRaises(ValueError):
                    MODULE.recall_payload(config, "cache", "fast", 5, project="missing")
                with self.assertRaises(ValueError):
                    MODULE.recall_payload(config, "cache", "fast", 5, project="../wiki")
            plain_paths = [hit["path"] for hit in plain["results"]]
            boosted_paths = [hit["path"] for hit in boosted["results"]]
            self.assertEqual(plain_paths[0], "wiki/cache-design.md")
            self.assertEqual(boosted_paths[0], "projects/beta/n.md")
            self.assertEqual(set(plain_paths), set(boosted_paths))

    def test_project_boost_reorders_qmd_candidates_and_cli_rejects_unknown_projects(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = self.make_vault(root)
            (vault / "projects" / "alpha" / "n.md").write_text("# Cache\ncache note\n", encoding="utf-8")
            (vault / "wiki" / "w.md").write_text("# Cache\ncache note\n", encoding="utf-8")
            config_path = self.write_config(root, vault, recall_provider="qmd", qmd_enabled=True)
            rows = [
                {"file": "qmd://obsidian-wiki/w.md", "title": "Cache", "snippet": "cache note", "score": 0.9},
                {"file": "qmd://obsidian-projects/alpha/n.md", "title": "Cache", "snippet": "cache note", "score": 0.8},
            ]
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "qmd_recall_candidates", return_value=rows),
            ):
                config, _ = MODULE.load_config()
                plain = MODULE.recall_payload(config, "cache note", "fast", 5)
                rows = [dict(row) for row in rows]
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(MODULE, "qmd_recall_candidates", return_value=rows),
            ):
                boosted = MODULE.recall_payload(config, "cache note", "fast", 5, project="alpha")
            self.assertEqual(
                [hit["path"] for hit in plain["results"]], ["wiki/w.md", "projects/alpha/n.md"]
            )
            self.assertEqual(
                [hit["path"] for hit in boosted["results"]], ["projects/alpha/n.md", "wiki/w.md"]
            )
            err = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config_path)}),
                mock.patch.object(sys, "argv", ["obsidian_memory.py", "recall", "cache", "--project", "nope"]),
                contextlib.redirect_stderr(err),
            ):
                self.assertEqual(MODULE.main(), 2)
            self.assertTrue(err.getvalue().startswith("ERROR:"))

    def test_evaluator_expect_abstain_requires_zero_results_and_abstention(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, _ = self.qmd_lag_config(root, self.make_vault(root))
            case = self.eval_case(id="no-answer", expect_abstain=True)

            def run(paths: list[str], abstained: object) -> dict:
                payload = {**self.eval_payload(paths), "abstained": abstained}
                return MODULE.evaluate_recall_cases(
                    config, [case], recall_runner=lambda *a, **k: payload
                )["cases"][0]

            self.assertTrue(run([], True)["passed"])
            self.assertEqual(run([], False)["reasons"], ["not-abstained"])
            self.assertEqual(
                run(["wiki/a.md"], False)["reasons"], ["unexpected-results", "not-abstained"]
            )
            load_case = {
                "id": "c", "query": "q", "mode": "fast", "provider": "native",
                "expected_paths": [], "any_of_paths": [], "forbidden_paths": [],
            }

            def load(**extra: object):
                fixture = root / "fixture.json"
                fixture.write_text(
                    json.dumps({"schema_version": 1, "cases": [{**load_case, **extra}]}),
                    encoding="utf-8",
                )
                return MODULE.load_recall_eval_suite(fixture, config)

            self.assertTrue(load(expect_abstain=True)[0].expect_abstain)
            self.assertFalse(load()[0].expect_abstain)
            for bad in (
                {"expect_abstain": "yes"},
                {"expect_abstain": True, "mode": "hybrid"},
                {"expect_abstain": True, "expected_paths": ["wiki/a.md"]},
            ):
                with self.subTest(bad), self.assertRaises(MODULE.EvaluationError):
                    load(**bad)

    def test_lint_flags_project_capsules_above_the_limit_applied_at_session_start(self) -> None:
        big = "# Hot\n\n" + "Recent fact line\n" * 100
        small = "# Hot\n\nShort capsule\n"
        with tempfile.TemporaryDirectory() as temp:
            vault = self.write_lint_vault(
                Path(temp),
                {"projects/alpha/hot.md": big, "projects/beta/hot.md": small},
            )
            focused = MODULE.lint_vault({"vault": vault, "max_hot_chars": 4800})
            full = MODULE.lint_vault(
                {"vault": vault, "context_profile": "full", "max_hot_chars": 4800}
            )
            tight = MODULE.lint_vault({"vault": vault, "max_hot_chars": 300})
        flagged = lambda report: {
            f["path"] for f in report["findings"] if f["code"] == "capsule-oversize"
        }
        self.assertEqual(flagged(focused), {"projects/alpha/hot.md"})
        self.assertEqual(flagged(full), set())
        self.assertEqual(flagged(tight), {"projects/alpha/hot.md"})


class DigestTests(unittest.TestCase):
    SECRETS = {
        "private-key": "-----BEGIN RSA PRIVATE KEY-----",
        "aws": "key AKIAABCDEFGHIJKLMNOP here",
        "github": "tok ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
        "slack": "xoxb-1234567890-abcdefghij",
        "openai": "sk-ant-abcdefghijklmnop1234",
        "jwt": "eyJhbGciOiJI.eyJzdWIiOiIx.sigsigsig",
        "auth-header": "Authorization: Basic abc",
        "bearer": "use Bearer abcdef123456",
        "url-credentials": "clone https://user:pw@example.com/repo",
        "assignment": "set password=hunter2 now",
        "env-line": "\nDATABASE_URL=postgres-thing\n",
        "entropy": "x9Kq2LmZ8vB4nR7tY1wC5eD3fG6hJ0aS",
        "private-tag": "keep <private>this",
    }

    def make_world(self, root: Path) -> tuple[Path, Path, Path]:
        vault = root / "vault"
        (vault / "projects" / "alpha" / "journal").mkdir(parents=True)
        (vault / "wiki").mkdir()
        config = root / "config.json"
        config.write_text(json.dumps({"vault": str(vault), "auto_commit": False}), encoding="utf-8")
        home = root / "home"
        cwd = home / "code" / "alpha"
        cwd.mkdir(parents=True)
        return vault, config, cwd

    def jsonl(self, path: Path, records: list, extra: str = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(
            (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records
        )
        path.write_text(text + extra, encoding="utf-8")
        return path

    def claude_records(self, cwd: Path, prompt: object = "Build the widget", reply: str = "All done") -> list:
        base = {"cwd": str(cwd), "sessionId": "abcdef12-3456-7890", "isSidechain": False}
        return [
            {"type": "mode", "mode": "x"},
            {**base, "type": "user", "timestamp": "2026-03-01T10:00:00.000Z",
             "message": {"role": "user", "content": prompt}},
            {**base, "type": "user", "isMeta": True, "timestamp": "2026-03-01T10:00:01.000Z",
             "message": {"role": "user", "content": "META-PROMPT"}},
            {**base, "type": "assistant", "timestamp": "2026-03-01T10:00:02.000Z",
             "message": {"role": "assistant", "content": [
                 {"type": "thinking", "thinking": "THINK-SECRET"},
                 {"type": "tool_use", "name": "Bash", "input": {"command": "cd x && git commit -m 'MSG-ARG' --amend | tee OUT-FILE > redirect.txt"}},
                 {"type": "tool_use", "name": "Bash", "input": {"command": "FOO=1 bun test --watch ARG-ONE"}},
                 {"type": "tool_use", "name": "Bash", "input": {"command": "cat <<EOF\nHEREDOC-BODY | leaked\nEOF"}},
                 {"type": "tool_use", "name": "Edit", "input": {"file_path": str(cwd / "src" / "a.py"), "old_string": "OLD-BODY", "new_string": "NEW-BODY"}},
                 {"type": "tool_use", "name": "Write", "input": {"file_path": str(cwd.parent / "outside.txt"), "content": "WRITE-BODY"}},
                 {"type": "tool_use", "name": "Read", "input": {"file_path": str(cwd / "README.md")}},
                 {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "Explore", "prompt": "AGENT-PROMPT"}},
             ]}},
            {**base, "type": "user", "timestamp": "2026-03-01T10:00:03.000Z",
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t", "content": "TOOL-OUTPUT"}]}},
            {**base, "type": "assistant", "isSidechain": True, "timestamp": "2026-03-01T10:00:04.000Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "SIDECHAIN-REPLY"}]}},
            {**base, "type": "api-request-blob", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "blob-only run"}}]}},
            {**base, "type": "future-type", "payload": 1},
            "{not json",
            {**base, "type": "assistant", "timestamp": "2026-03-01T10:05:00.000Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}},
        ]

    def run_digest(self, config: Path, *argv: str, cwd: Path | None = None, env: dict | None = None):
        environment = {"OBSIDIAN_MEMORY_CONFIG": str(config), **(env or {})}
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(sys, "argv", ["obsidian_memory.py", "digest", *argv]),
            mock.patch.object(MODULE.Path, "home", return_value=config.parent / "home"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            if cwd is not None:
                previous = Path.cwd()
                os.chdir(cwd)
            try:
                code = MODULE.main()
            finally:
                if cwd is not None:
                    os.chdir(previous)
        return code, out.getvalue(), err.getvalue()

    def tree(self, root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file()
        }

    def test_claude_digest_keeps_only_allow_listed_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(root / "t" / "s.jsonl", self.claude_records(cwd))
            self.jsonl(
                root / "t" / "s" / "subagents" / "a.jsonl",
                [{"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": str(cwd / "sub.py"), "new_string": "SUB-BODY"}},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -k SUB-ARG"}},
                    {"type": "text", "text": "SUB-REPLY"}]}}],
            )
            code, out, err = self.run_digest(config, "--session", str(session))
            self.assertEqual((code, err), (0, ""))
            self.assertIn("type: session-digest", out)
            self.assertIn("origin: transcript", out)
            self.assertIn("agent: claude", out)
            self.assertIn('project: "alpha"', out)
            self.assertIn("session: abcdef12", out)
            self.assertIn("created: 2026-03-01", out)
            self.assertIn("verified: false", out)
            self.assertIn("- Working directory: ~/code/alpha", out)
            self.assertIn("- Turns: 1", out)
            self.assertIn("- Malformed lines: 1", out)
            self.assertIn("`src/a.py`", out)
            self.assertIn("`sub.py`", out)
            self.assertIn("`~/code/outside.txt`", out)
            self.assertIn("`README.md`", out)
            self.assertIn("- Bash: 4", out)
            self.assertIn("- Explore: 1", out)
            self.assertIn("> Build the widget", out)
            self.assertIn("> All done", out)
            for head in ("`git commit`: 1", "`tee`: 1", "`bun test`: 1", "`pytest`: 1", "`cat`: 1"):
                self.assertIn(head, out)
            for leaked in (
                "MSG-ARG", "OUT-FILE", "redirect.txt", "ARG-ONE", "--watch", "SUB-ARG",
                "HEREDOC-BODY", "leaked", "OLD-BODY", "NEW-BODY", "WRITE-BODY", "SUB-BODY",
                "THINK-SECRET", "TOOL-OUTPUT", "SIDECHAIN-REPLY", "SUB-REPLY", "META-PROMPT",
                "AGENT-PROMPT", "blob-only", "future-type", "`cd`", "`FOO",
            ):
                self.assertNotIn(leaked, out)

    def test_codex_digest_reads_item_completed_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)

            def item(body: dict) -> dict:
                return {"type": "event_msg", "timestamp": "2026-04-01T09:00:00.000Z",
                        "payload": {"type": "item_completed", "item": body}}

            records = [
                {"type": "session_meta", "timestamp": "2026-04-01T08:59:00.000Z",
                 "payload": {"id": "01a20d3b-d2ee", "cwd": str(cwd)}},
                {"type": "session_meta", "payload": {"id": "ffffffff-other", "cwd": "/elsewhere"}},
                item({"type": "UserMessage", "content": [
                    {"type": "local_image", "path": "/x/IMG"},
                    {"type": "text", "text": "Fix the parser", "text_elements": []}]}),
                item({"type": "Reasoning", "summary_text": ["REASON-SECRET"]}),
                item({"type": "CommandExecution", "command": ["/bin/zsh", "-lc", "git status --short ARG"],
                      "cwd": str(cwd), "exit_code": 0, "aggregated_output": "CMD-OUTPUT"}),
                item({"type": "CommandExecution", "command": ["rg", "needle", "FILE-ARG"],
                      "cwd": str(cwd), "exit_code": 1, "aggregated_output": ""}),
                item({"type": "FileChange", "changes": {str(cwd / "lib" / "p.py"): {
                    "type": "update", "unified_diff": "DIFF-BODY", "move_path": None}}}),
                item({"type": "AgentMessage", "content": [{"type": "Text", "text": "interim"}]}),
                {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Parser fixed"}},
                {"type": "response_item", "payload": {"type": "message", "content": "RESPONSE-ITEM"}},
            ]
            session = self.jsonl(root / "rollout.jsonl", records)
            code, out, err = self.run_digest(config, "--session", str(session))
            self.assertEqual((code, err), (0, ""))
            for expected in (
                "agent: codex", "session: 01a20d3b", "created: 2026-04-01", 'project: "alpha"',
                "- Turns: 1", "`git status`: 1", "`rg`: 1", "`lib/p.py`",
                "- CommandExecution: 2", "- FileChange: 1", "> Fix the parser", "> Parser fixed",
            ):
                self.assertIn(expected, out)
            for leaked in (
                "REASON-SECRET", "CMD-OUTPUT", "DIFF-BODY", "--short", "FILE-ARG", "needle",
                "RESPONSE-ITEM", "interim", "ffffffff", "/elsewhere",
            ):
                self.assertNotIn(leaked, out)

    def test_each_sensitive_class_withholds_the_free_text_field(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            for name, text in self.SECRETS.items():
                with self.subTest(name):
                    session = self.jsonl(
                        root / f"{name}.jsonl",
                        self.claude_records(cwd, prompt=f"Please {text} go", reply=f"Done {text}"),
                    )
                    code, out, _ = self.run_digest(config, "--session", str(session))
                    self.assertEqual(code, 0)
                    self.assertEqual(out.count(MODULE.DIGEST_WITHHELD), 2)
                    self.assertNotIn(text, out)
                    self.assertNotIn("Please", out)

    def test_system_reminders_are_stripped_and_wikilinks_neutralised(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            prompt = "<system-reminder>token=abc123 REMINDER-BODY</system-reminder>See [[Secret Note]] now"
            session = self.jsonl(
                root / "w.jsonl", self.claude_records(cwd, prompt=prompt, reply="link [[A]] and [[B]]")
            )
            code, out, _ = self.run_digest(config, "--session", str(session))
            self.assertEqual(code, 0)
            self.assertNotIn("REMINDER-BODY", out)
            self.assertNotIn(MODULE.DIGEST_WITHHELD, out)
            self.assertNotIn("[[", out)
            self.assertNotIn("]]", out)
            self.assertIn("See [ [Secret Note] ] now", out)

    def test_long_free_text_is_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(
                root / "l.jsonl", self.claude_records(cwd, prompt="word " * 400)
            )
            _, out, _ = self.run_digest(config, "--session", str(session))
            quoted = next(l for l in out.splitlines() if l.startswith("> word"))
            self.assertLessEqual(len(quoted), 2 + MODULE.DIGEST_TEXT_CHARS)

    def test_byte_cap_and_long_lines_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            records = self.claude_records(cwd)
            filler = json.dumps({"type": "api-request-blob", "x": "y" * 3000})
            long_line = json.dumps({"type": "api-request-blob", "x": "z" * 3000})
            session = self.jsonl(
                root / "c.jsonl", [*records[:2], long_line, *records[2:], *([filler] * 20)]
            )
            with (
                mock.patch.object(MODULE, "DIGEST_MAX_LINE_BYTES", 2000),
                mock.patch.object(MODULE, "DIGEST_MAX_BYTES", 6000),
            ):
                code, out, _ = self.run_digest(config, "--session", str(session))
            self.assertEqual(code, 0)
            self.assertIn("Transcript truncated at 6000 bytes", out)
            self.assertIn("Skipped oversize lines: 1", out)
            with mock.patch.object(MODULE, "DIGEST_MAX_LINE_BYTES", 2000):
                _, out, _ = self.run_digest(config, "--session", str(session))
            self.assertNotIn("truncated", out)
            self.assertIn("Skipped oversize lines:", out)

    def test_unknown_format_is_rejected_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(root / "u.jsonl", [{"type": "mode"}, "garbage"])
            code, out, err = self.run_digest(config, "--session", str(session))
            self.assertEqual((code, out), (1, ""))
            self.assertIn("unrecognised", err)

    def test_stdout_mode_writes_nothing_and_write_creates_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            (vault / "projects" / "alpha" / "journal" / "2026-03-01.md").write_text("human\n", encoding="utf-8")
            session = self.jsonl(root / "t" / "s.jsonl", self.claude_records(cwd))
            before = self.tree(vault)
            self.run_digest(config, "--session", str(session))
            self.assertEqual(self.tree(vault), before)

            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            target = vault / "projects" / "alpha" / "journal" / "auto" / "2026-03-01-claude-abcdef12.md"
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("written:"))
            after = self.tree(vault)
            self.assertEqual(set(after) - set(before), {target.relative_to(vault).as_posix()})
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertIn("type: session-digest", target.read_text(encoding="utf-8"))
            self.assertEqual(list(target.parent.glob(".*")), [])

            target.write_text("edited by a human\n", encoding="utf-8")
            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            self.assertTrue(out.startswith("exists:"))
            self.assertEqual(target.read_text(encoding="utf-8"), "edited by a human\n")

    def test_temporaries_refuse_a_planted_symlink_instead_of_following_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(root / "t" / "s.jsonl", self.claude_records(cwd))
            auto = vault / "projects" / "alpha" / "journal" / "auto"
            target = auto / "2026-03-01-claude-abcdef12.md"
            victim = root / "victim.txt"
            victim.write_text("precious\n", encoding="utf-8")
            planted = f".{target.name}.{os.getpid()}.{'01' * 6}.tmp"
            with mock.patch.object(MODULE.os, "urandom", return_value=b"\x01" * 6):
                auto.mkdir(parents=True)
                (auto / planted).symlink_to(victim)
                with self.assertRaises(OSError):
                    self.run_digest(config, "--session", str(session), "--write")
                self.assertFalse(target.exists())
                (auto / planted).unlink()
                target.write_text("old\n", encoding="utf-8")
                (auto / planted).symlink_to(victim)
                with self.assertRaises(OSError):
                    MODULE.digest_replace(target, "new\n")
            self.assertEqual(victim.read_text(encoding="utf-8"), "precious\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "old\n")

    def test_temporaries_use_unique_names_and_the_umask_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            probe = Path(temp) / "probe"
            os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
            ordinary_mode = probe.stat().st_mode & 0o777
            probe.unlink()
            target = Path(temp) / "note.md"
            target.write_text("old\n", encoding="utf-8")
            target.chmod(0o640)
            names: list[str] = []
            original = MODULE.write_exclusive_temporary

            def record(path: Path, body: str) -> Path:
                temporary = original(path, body)
                names.append(temporary.name)
                self.assertEqual(temporary.stat().st_mode & 0o777, ordinary_mode)
                return temporary

            with mock.patch.object(MODULE, "write_exclusive_temporary", record):
                MODULE.digest_replace(target, "one\n")
                MODULE.digest_replace(target, "two\n")
            self.assertEqual(len(set(names)), 2)
            self.assertNotIn(f".note.md.{os.getpid()}.tmp", names)
            self.assertEqual(target.read_text(encoding="utf-8"), "two\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertEqual(list(Path(temp).glob(".*")), [])

    def test_write_skips_unknown_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            other = cwd.parent / "stranger"
            other.mkdir()
            session = self.jsonl(root / "o.jsonl", self.claude_records(other))
            before = self.tree(vault)
            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("skipped:"))
            self.assertEqual(self.tree(vault), before)
            self.assertFalse((vault / "projects" / "stranger").exists())

    def test_recent_stays_inside_the_running_sessions_config_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            cwd = cwd.resolve()
            encoded = MODULE.re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
            claude = root / "claude"
            codex = root / "codex"
            other = root / "other-account"
            older = self.jsonl(
                claude / "projects" / encoded / "11111111-aaaa.jsonl",
                self.claude_records(cwd, prompt="OLDER-PROMPT"),
            )
            newer = self.jsonl(
                claude / "projects" / encoded / "22222222-bbbb.jsonl",
                [{**r, "sessionId": "22222222-bbbb"} if isinstance(r, dict) else r
                 for r in self.claude_records(cwd, prompt="NEWER-PROMPT")],
            )
            self.jsonl(
                other / "projects" / encoded / "99999999-zzzz.jsonl",
                self.claude_records(cwd, prompt="OTHER-ACCOUNT"),
            )
            self.jsonl(
                codex / "sessions" / "2026" / "04" / "01" / "rollout-x.jsonl",
                [{"type": "session_meta", "payload": {"id": "33333333-cccc", "cwd": str(cwd)}},
                 {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                     "type": "UserMessage", "content": [{"type": "text", "text": "CODEX-PROMPT"}]}}}],
            )
            self.jsonl(
                codex / "sessions" / "2026" / "04" / "01" / "rollout-y.jsonl",
                [{"type": "session_meta", "payload": {"id": "44444444-dddd", "cwd": "/not/here"}}],
            )
            now = time.time()
            os.utime(older, (now - 300, now - 300))
            os.utime(newer, (now - 100, now - 100))
            codex_file = codex / "sessions" / "2026" / "04" / "01" / "rollout-x.jsonl"
            os.utime(codex_file, (now - 200, now - 200))
            env = {"CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(codex)}
            code, out, _ = self.run_digest(config, "--recent", cwd=cwd, env=env)
            self.assertEqual(code, 0)
            self.assertIn("NEWER-PROMPT", out)
            self.assertNotIn("OLDER-PROMPT", out)
            code, out, _ = self.run_digest(config, "--recent", "3", cwd=cwd, env=env)
            for expected in ("NEWER-PROMPT", "OLDER-PROMPT", "CODEX-PROMPT"):
                self.assertIn(expected, out)
            for absent in ("OTHER-ACCOUNT", "44444444"):
                self.assertNotIn(absent, out)
            code, out, err = self.run_digest(
                config, "--recent", cwd=cwd, env={"CLAUDE_CONFIG_DIR": str(root / "empty"), "CODEX_HOME": str(root / "empty")}
            )
            self.assertEqual((code, out), (1, ""))

    HEAD_CASES = (
        ("make test 2>&1 | tail -5", ["make test", "tail"], 0),
        ("grep -vE 'a|b' x.log > out.log 2>/dev/null", ["grep"], 0),
        ("cmd1 2> err.log; cmd2 &> all.log && cmd3 >> a.log", ["cmd1", "cmd2", "cmd3"], 0),
        ("a |& b", ["a", "b"], 0),
        ("cat < in.txt | wc -l", ["cat", "wc"], 0),
        ("grep x <<< 'foo | bar; baz'", ["grep"], 0),
        ("echo hi >out.txt 2>&1", ["echo"], 0),
        ("2>&1 foo", ["foo"], 0),
        ("(cd /x && git status); echo done", ["git status", "echo"], 0),
        ("echo $(date +%s) tail", ["echo", "date"], 0),
        ("echo `date` tail", ["echo", "date"], 0),
        ("diff <(sort a) <(sort b)", ["diff", "sort", "sort"], 0),
        ("FOO=1 BAR=$(x) git commit -m 'a | b; c'", ["git commit", "x"], 0),
        ("sudo -u root env X=1 nohup timeout 5 ./scripts/run.sh --flag", ["run.sh"], 0),
        ("time xargs -I {} rm {}", ["rm"], 0),
        ("nohup /usr/bin/foo --bar &", ["foo"], 0),
        ("/usr/bin/foo.log arg", [], 1),
        ("./scripts/run.sh", ["run.sh"], 0),
        ("python3 -m pytest -k x", ["python3"], 0),
        ("cat <<EOF\nHEREDOC | leaked\nEOF\nls -la", ["cat", "ls"], 0),
        ("cat <<-'EOF' > f\n\tbody; bad\n\tEOF\npwd", ["cat", "pwd"], 0),
        ("for f in *.log; do cat $f; done", ["cat"], 0),
        ("if grep -q x y; then echo hi; fi", ["grep", "echo"], 0),
        ("git -C dir status && git diff --stat", ["git", "git diff"], 0),
        ("git ./path status", ["git"], 0),
        ("echo \"a | b; c\" | tee out", ["echo", "tee"], 0),
        ("ls # trailing | comment", ["ls"], 0),
        ("$((1+2)) foo", [], 1),
        ("2 bar; -vE x; 9lives", [], 3),
        ("./", [], 1),
    )

    def test_command_heads_are_argv0_plus_at_most_one_subcommand(self) -> None:
        for command, heads, unparsed in self.HEAD_CASES:
            with self.subTest(command=command):
                self.assertEqual(MODULE.digest_command_heads(command), (heads, unparsed))
        self.assertEqual(MODULE.digest_command_heads(["rg", "needle", "f"]), (["rg"], 0))
        self.assertEqual(
            MODULE.digest_command_heads(["/bin/zsh", "-lc", "git status --short | head 2>&1"]),
            (["git status", "head"], 0),
        )
        self.assertEqual(MODULE.digest_command_heads(None), ([], 0))

    def test_every_emitted_head_matches_the_validated_pattern(self) -> None:
        pattern = MODULE.re.compile(r"[A-Za-z_][A-Za-z0-9_+-]*(?:\.(?:sh|py|js|ts|rb|mjs|cjs|pl))?")
        for command, _, _ in self.HEAD_CASES:
            for head in MODULE.digest_command_heads(command)[0]:
                self.assertRegex(head.split(" ")[0], pattern)
                self.assertTrue(len(head.split(" ")) <= 2)

    def test_unparsed_segments_are_counted_and_never_shown(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            records = self.session_records(cwd, "aaaaaaaa-1", commands=["2 LEAK-ONE; ok.log LEAK-TWO; real"])
            session = self.jsonl(root / "u.jsonl", records)
            _, out, _ = self.run_digest(config, "--session", str(session))
            self.assertIn("- Unparsed command segments: 2", out)
            self.assertIn("`real`: 1", out)
            for leaked in ("LEAK-ONE", "LEAK-TWO", "`2`", "ok.log"):
                self.assertNotIn(leaked, out)

    def session_records(
        self, cwd: Path, sid: str, users: int = 2, tool: bool = True, commands: list | None = None
    ) -> list:
        base = {"cwd": str(cwd), "sessionId": sid, "isSidechain": False}
        records: list = []
        for number in range(users):
            records.append({**base, "type": "user", "timestamp": f"2026-03-01T10:0{number}:00.000Z",
                            "message": {"role": "user", "content": f"Prompt {number}"}})
        if tool:
            blocks = [{"type": "tool_use", "name": "Bash", "input": {"command": c}} for c in commands or ["ls -la"]]
            records.append({**base, "type": "assistant", "timestamp": "2026-03-01T10:09:00.000Z",
                            "message": {"role": "assistant", "content": blocks}})
        return records

    def test_slash_command_wrappers_never_become_the_first_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            base = {"cwd": str(cwd), "sessionId": "abcdef12-3456", "isSidechain": False}

            def user(text: str, stamp: str) -> dict:
                return {**base, "type": "user", "timestamp": stamp,
                        "message": {"role": "user", "content": text}}

            records = [
                user("<command-name>/clear</command-name>\n<command-message>clear</command-message>\n<command-args></command-args>", "2026-03-01T10:00:00.000Z"),
                user("<local-command-stdout></local-command-stdout>", "2026-03-01T10:00:01.000Z"),
                user("<local-command-caveat>Caveat: WRAP-CAVEAT</local-command-caveat>", "2026-03-01T10:00:02.000Z"),
                user([{"type": "text", "text": "<command-name>/model</command-name><command-args>WRAP-ARG</command-args>"}], "2026-03-01T10:00:03.000Z"),
                user("<command-name>/foo</command-name> Real request WRAP-REAL <local-command-stdout>WRAP-OUT</local-command-stdout>", "2026-03-01T10:00:04.000Z"),
                user("Second request", "2026-03-01T10:00:05.000Z"),
            ]
            session = self.jsonl(root / "w.jsonl", records)
            _, out, _ = self.run_digest(config, "--session", str(session))
            self.assertIn("- Turns: 2", out)
            self.assertIn("> Real request WRAP-REAL", out)
            for leaked in ("command-name", "command-args", "WRAP-CAVEAT", "WRAP-ARG", "WRAP-OUT", "/clear", "/model"):
                self.assertNotIn(leaked, out)
            only = self.jsonl(root / "o.jsonl", records[:4])
            _, out, _ = self.run_digest(config, "--session", str(only))
            self.assertIn("- Turns: 0", out)
            self.assertNotIn("## First prompt", out)

    def config_with(self, config: Path, **values: object) -> None:
        payload = json.loads(config.read_text(encoding="utf-8"))
        payload.update(values)
        config.write_text(json.dumps(payload), encoding="utf-8")

    def run_session_start(self, config: Path, hook: dict, spawner: mock.Mock | None = None):
        out = io.StringIO()
        spawn = spawner or mock.Mock()
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(hook))),
            mock.patch.object(MODULE.Path, "home", return_value=config.parent / "home"),
            mock.patch.object(MODULE, "spawn_pending_digest", spawn),
            contextlib.redirect_stdout(out),
        ):
            code = MODULE.session_start()
        return code, out.getvalue(), spawn

    def test_session_start_spawns_the_catch_up_only_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            hook = {"cwd": str(cwd), "session_id": "sess-1", "transcript_path": "/x/y.jsonl"}
            _, baseline, spawn = self.run_session_start(config, hook)
            spawn.assert_not_called()
            self.config_with(config, auto_digest=False)
            _, out, spawn = self.run_session_start(config, hook)
            spawn.assert_not_called()
            self.assertEqual(out, baseline)
            self.config_with(config, auto_digest=True)
            code, out, spawn = self.run_session_start(config, hook)
            self.assertEqual(code, 0)
            spawn.assert_called_once_with(str(cwd), "sess-1")
            self.assertEqual(out, baseline)
            code, out, spawn = self.run_session_start(config, {"cwd": str(cwd), "session_id": 7})
            spawn.assert_called_once_with(str(cwd), None)
            failing = mock.Mock(side_effect=OSError("no fork"))
            code, out, _ = self.run_session_start(config, hook, failing)
            self.assertEqual(code, 0)
            self.assertEqual(out, baseline)
            failing.assert_called_once()

    def test_spawn_arguments_are_detached_and_validated(self) -> None:
        with mock.patch.object(MODULE, "spawn_detached") as detached:
            MODULE.spawn_pending_digest("/work/-odd dir", "abc-123")
            detached.assert_called_once_with(
                ["digest", "--pending", "--cwd=/work/-odd dir", "--exclude-session=abc-123"]
            )
            detached.reset_mock()
            MODULE.spawn_pending_digest("/work", "bad id;rm")
            detached.assert_called_once_with(["digest", "--pending", "--cwd=/work"])
        with mock.patch.object(MODULE.subprocess, "Popen") as popen:
            MODULE.spawn_pending_digest("/work", "abc")
        arguments, options = popen.call_args
        self.assertEqual(arguments[0][1:], [str(MODULE.Path(MODULE.__file__).resolve()), "digest", "--pending", "--cwd=/work", "--exclude-session=abc"])
        self.assertEqual(options["stdin"], MODULE.subprocess.DEVNULL)
        self.assertEqual(options["stdout"], MODULE.subprocess.DEVNULL)
        self.assertEqual(options["stderr"], MODULE.subprocess.DEVNULL)
        self.assertIs(options["start_new_session"], True)

    def test_auto_digest_is_a_validated_boolean_shown_by_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}):
                self.assertIs(MODULE.load_config()[0]["auto_digest"], False)
                self.config_with(config, auto_digest="yes")
                with self.assertRaises(MODULE.ConfigurationError):
                    MODULE.load_config()
                self.config_with(config, auto_digest=True)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    MODULE.doctor(True)
                self.assertIs(json.loads(out.getvalue())["auto_digest"], True)

    def pending_world(self, root: Path):
        vault, config, cwd = self.make_world(root)
        claude = root / "claude"
        codex = root / "codex"
        return vault, config, cwd, claude, codex, {"CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(codex)}

    def add_session(self, claude: Path, cwd: Path, sid: str, age: float, **options) -> Path:
        encoded = MODULE.re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        path = self.jsonl(
            claude / "projects" / encoded / f"{sid}.jsonl", self.session_records(cwd, sid, **options)
        )
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def run_pending(self, config: Path, cwd: Path, env: dict, exclude: str | None = None):
        argv = ["--pending", f"--cwd={cwd}"]
        if exclude:
            argv.append(f"--exclude-session={exclude}")
        return self.run_digest(config, *argv, env=env)

    def written(self, vault: Path) -> set[str]:
        auto = vault / "projects" / "alpha" / "journal" / "auto"
        return {p.name for p in auto.glob("*.md")} if auto.is_dir() else set()

    def test_pending_selects_by_window_limit_and_current_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            hour = 3600.0
            self.add_session(claude, cwd, "cccccccc-current", 2 * hour)
            self.add_session(claude, cwd, "dddddddd-active", 600)
            self.add_session(claude, cwd, "eeeeeeee-ancient", 15 * 86400)
            for number in range(5):
                self.add_session(claude, cwd, f"0000000{number}-ok", (number + 1) * hour)
            self.add_session(claude, root / "other", "ffffffff-elsewhere", 3 * hour)
            before = self.tree(vault)
            code, out, err = self.run_pending(config, cwd, env, exclude="cccccccc-current")
            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(
                self.written(vault),
                {f"2026-03-01-claude-0000000{n}.md" for n in range(3)},
            )
            after = self.tree(vault)
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertEqual(
                set(after) - set(before),
                {f"projects/alpha/journal/auto/2026-03-01-claude-0000000{n}.md" for n in range(3)},
            )
            code, _, _ = self.run_pending(config, cwd, env, exclude="cccccccc-current")
            self.assertEqual(len(self.written(vault)), 5)
            code, _, _ = self.run_pending(config, cwd, env, exclude="cccccccc-current")
            self.assertEqual(len(self.written(vault)), 5)
            self.assertNotIn("2026-03-01-claude-cccccccc.md", self.written(vault))

    def test_pending_skips_existing_digests_without_opening_the_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            done = self.add_session(claude, cwd, "11111111-done", 3600)
            self.add_session(claude, cwd, "22222222-new", 7200)
            auto = vault / "projects" / "alpha" / "journal" / "auto"
            auto.mkdir(parents=True)
            existing = auto / "2025-01-01-claude-11111111.md"
            existing.write_text("hand edited\n", encoding="utf-8")
            opened: list[str] = []
            real = MODULE.digest_transcript

            def spy(path, deadline=None):
                opened.append(Path(path).stem)
                return real(path, deadline)

            with mock.patch.object(MODULE, "digest_transcript", spy):
                self.run_pending(config, cwd, env)
            self.assertEqual(opened, ["22222222-new"])
            self.assertEqual(existing.read_text(encoding="utf-8"), "hand edited\n")
            self.assertEqual(len(self.written(vault)), 2)

    def test_pending_records_trivial_sessions_and_does_not_reparse_them(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            one_turn = self.add_session(claude, cwd, "33333333-short", 3600, users=1)
            no_tools = self.add_session(claude, cwd, "44444444-chat", 3700, tool=False)
            before = self.tree(vault)
            opened: list[str] = []
            real = MODULE.digest_transcript

            def spy(path, deadline=None):
                opened.append(Path(path).stem)
                return real(path, deadline)

            with mock.patch.object(MODULE, "digest_transcript", spy):
                self.run_pending(config, cwd, env)
                self.assertEqual(len(opened), 2)
                self.assertEqual(self.tree(vault), before)
                state = json.loads((config.parent / "config.digest-state.json").read_text(encoding="utf-8"))
                self.assertEqual(set(state["skipped"]), {"claude-33333333", "claude-44444444"})
                self.run_pending(config, cwd, env)
                self.assertEqual(len(opened), 2)
                stamp = time.time() - 3000
                os.utime(one_turn, (stamp, stamp))
                self.run_pending(config, cwd, env)
                self.assertEqual(opened[2:], ["33333333-short"])
            self.assertEqual(list(config.parent.glob(".*.tmp")), [])
            self.assertEqual(self.tree(vault), before)

    def test_digest_state_is_pruned_bounded_and_tolerates_garbage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.digest-state.json"
            now = 2_000_000_000.0
            day = 86400.0
            path.write_text(json.dumps({"version": 1, "skipped": {
                "claude-old00000": now - 15 * day,
                "claude-fresh000": now - day,
                "claude-bool0000": True,
                "x" * 200: now,
            }}), encoding="utf-8")
            self.assertEqual(MODULE.digest_state_load(path, now), {"claude-fresh000": now - day})
            with mock.patch.object(MODULE, "DIGEST_STATE_MAX_ENTRIES", 2):
                MODULE.digest_state_save(path, {f"claude-{n:08d}": now - n for n in range(5)})
                saved = json.loads(path.read_text(encoding="utf-8"))["skipped"]
                self.assertEqual(set(saved), {"claude-00000000", "claude-00000001"})
                self.assertEqual(len(MODULE.digest_state_load(path, now)), 2)
            self.assertEqual(list(path.parent.glob(".*")), [])
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(MODULE.digest_state_load(path, now), {})
            path.write_text("x" * (MODULE.DIGEST_STATE_MAX_BYTES + 1), encoding="utf-8")
            self.assertEqual(MODULE.digest_state_load(path, now), {})
            self.assertEqual(MODULE.digest_state_load(path.with_name("missing.json"), now), {})

    def test_pending_yields_to_a_run_holding_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            self.add_session(claude, cwd, "55555555-held", 3600)
            lock = config.parent / "config.digest.lock"
            with MODULE.process_lock(lock, 0.0, "held"):
                code, out, err = self.run_pending(config, cwd, env)
                self.assertEqual((code, out, err), (0, "", ""))
                self.assertEqual(self.written(vault), set())
            self.run_pending(config, cwd, env)
            self.assertEqual(len(self.written(vault)), 1)

    def test_pending_stops_cleanly_when_the_wall_clock_budget_is_spent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            for number in range(3):
                self.add_session(claude, cwd, f"6666666{number}-late", (number + 1) * 3600)
            clock = [0.0]
            real = MODULE.digest_transcript

            def slow(path, deadline=None):
                result = real(path, deadline)
                clock[0] = 100.0
                return result

            with (
                mock.patch.object(MODULE, "digest_now", lambda: clock[0]),
                mock.patch.object(MODULE, "digest_transcript", slow),
            ):
                code, _, _ = self.run_pending(config, cwd, env)
            self.assertEqual(code, 0)
            self.assertEqual(self.written(vault), {"2026-03-01-claude-66666660.md"})
            with mock.patch.object(MODULE, "DIGEST_PENDING_BUDGET_SECONDS", -1.0):
                self.run_pending(config, cwd, env)
            self.assertEqual(len(self.written(vault)), 1)

    def test_a_parse_that_outlives_the_deadline_writes_and_records_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(root / "s.jsonl", self.session_records(cwd, "77777777-x"))
            with mock.patch.object(MODULE, "digest_now", lambda: 5.0):
                with self.assertRaises(TimeoutError):
                    MODULE.digest_transcript(session, deadline=1.0)
                self.assertIsNotNone(MODULE.digest_transcript(session, deadline=10.0))

    def test_pending_reads_only_codex_sessions_recorded_for_the_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)

            def rollout(name: str, sid: str, where: Path, age: float) -> None:
                def item(body: dict) -> dict:
                    return {"type": "event_msg", "timestamp": "2026-04-01T09:00:00.000Z",
                            "payload": {"type": "item_completed", "item": body}}

                message = lambda text: item({"type": "UserMessage", "content": [{"type": "text", "text": text}]})
                path = self.jsonl(
                    codex / "sessions" / "2026" / "04" / "01" / f"rollout-{name}.jsonl",
                    [{"type": "session_meta", "timestamp": "2026-04-01T08:59:00.000Z",
                      "payload": {"id": sid, "cwd": str(where)}},
                     message("one"), message("two"),
                     item({"type": "CommandExecution", "command": ["ls"], "exit_code": 0})],
                )
                stamp = time.time() - age
                os.utime(path, (stamp, stamp))

            rollout("a", "aaaa1111-codex", cwd, 3600)
            rollout("b", "bbbb2222-codex", cwd, 4000)
            rollout("c", "cccc3333-codex", root / "elsewhere", 4200)
            rollout("d", "dddd4444-codex", cwd, 100)
            self.run_pending(config, cwd, env, exclude="bbbb2222-codex")
            self.assertEqual(self.written(vault), {"2026-04-01-codex-aaaa1111.md"})
            self.run_pending(config, cwd, {"CLAUDE_CONFIG_DIR": str(root / "none"), "CODEX_HOME": str(root / "none")})
            self.assertEqual(len(self.written(vault)), 1)

    def test_pending_does_nothing_outside_a_vault_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            stranger = cwd.parent / "stranger"
            stranger.mkdir()
            self.add_session(claude, stranger, "88888888-x", 3600)
            before = self.tree(vault)
            self.run_pending(config, stranger, env)
            self.assertEqual(self.tree(vault), before)
            self.assertFalse((config.parent / "config.digest-state.json").exists())

    def auto_digest_files(self, vault: Path, names: list[str]) -> None:
        auto = vault / "projects" / "alpha" / "journal" / "auto"
        auto.mkdir(parents=True, exist_ok=True)
        for name in names:
            (auto / name).write_text("---\ntype: session-digest\ncreated: 2026-11-20\n---\n", encoding="utf-8")

    def start_context(self, config: Path, cwd: Path) -> str:
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
            mock.patch.object(MODULE.Path, "home", return_value=config.parent / "home"),
        ):
            loaded, _ = MODULE.load_config()
            return MODULE.bounded_context(loaded, str(cwd))

    def test_session_start_reports_digests_newer_than_the_latest_journal_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            journal = vault / "projects" / "alpha" / "journal"
            line = "- projects/alpha/journal/auto: {} session digest{} newer than the latest journal entry"
            self.assertNotIn("journal/auto", self.start_context(config, cwd))
            self.auto_digest_files(vault, ["2026-11-20-claude-aaaaaaaa.md"])
            self.assertIn(line.format(1, ""), self.start_context(config, cwd))
            (journal / "2026-11-21.md").write_text("human\n", encoding="utf-8")
            self.assertNotIn("journal/auto", self.start_context(config, cwd))
            self.auto_digest_files(
                vault, ["2026-11-22-claude-bbbbbbbb.md", "2026-11-23-codex-cccccccc.md", "notes.md", ".hidden.md"]
            )
            self.assertIn(line.format(2, "s"), self.start_context(config, cwd))
            elsewhere = cwd.parent / "elsewhere"
            elsewhere.mkdir()
            self.assertNotIn("journal/auto", self.start_context(config, elsewhere))

    def test_digest_status_line_stays_within_the_context_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            self.auto_digest_files(
                vault, [f"2026-11-20-claude-{n:08d}.md" for n in range(MODULE.DIGEST_STATUS_SCAN_LIMIT + 50)]
            )
            context = self.start_context(config, cwd)
            self.assertEqual(context.count("journal/auto"), 1)
            self.assertIn(f"{MODULE.DIGEST_STATUS_SCAN_LIMIT} session digests newer", context)
            self.assertLessEqual(len(context), 7500)
            self.assertLessEqual(MODULE.estimated_tokens(context), 420)
            self.assertTrue(context.endswith("</obsidian-memory-context>"))
            self.assertNotIn("[…context truncated", context)

    def native_config(self, config: Path) -> dict:
        self.config_with(config, recall_provider="native")
        with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}):
            return MODULE.load_config()[0]

    def written_digest(self, root: Path, vault: Path, config: Path, cwd: Path) -> str:
        session = self.jsonl(root / "t" / "s.jsonl", self.claude_records(cwd, prompt="Build the widget"))
        self.run_digest(config, "--session", str(session), "--write")
        return "projects/alpha/journal/auto/2026-03-01-claude-abcdef12.md"

    def test_recall_excludes_digests_unless_asked_for_native_and_qmd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            digest_path = self.written_digest(root, vault, config, cwd)
            (vault / "projects" / "alpha" / "notes.md").write_text(
                "---\ntype: concept\nstatus: active\n---\nwidget design notes\n", encoding="utf-8"
            )
            loaded = self.native_config(config)

            def paths(**options) -> list[str]:
                payload = MODULE.recall_payload(loaded, "widget", "fast", 5, provider="native", **options)
                return [hit["path"] for hit in payload["results"]]

            self.assertEqual(paths(), ["projects/alpha/notes.md"])
            self.assertEqual(set(paths(include_digests=True)), {"projects/alpha/notes.md", digest_path})

            candidates = [
                {"file": "qmd://obsidian-projects/alpha/journal/auto/2026-03-01-claude-abcdef12.md", "snippet": "widget"},
                {"file": "qmd://obsidian-projects/alpha/notes.md", "snippet": "widget"},
            ]
            with (
                mock.patch.object(MODULE, "select_recall_provider", return_value=("qmd", "")),
                mock.patch.object(MODULE, "qmd_recall_candidates", return_value=candidates),
            ):
                default = MODULE.recall_payload(loaded, "widget", "fast", 5, provider="qmd")
                included = MODULE.recall_payload(loaded, "widget", "fast", 5, provider="qmd", include_digests=True)
            self.assertEqual([h["path"] for h in default["results"]], ["projects/alpha/notes.md"])
            self.assertEqual(
                {h["path"] for h in included["results"]}, {"projects/alpha/notes.md", digest_path}
            )

    def test_recall_cli_flag_reaches_recall_and_evaluate_ignores_digests(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            digest_path = self.written_digest(root, vault, config, cwd)
            self.native_config(config)
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
                mock.patch.object(sys, "argv", ["obsidian_memory.py", "recall", "widget", "--include-digests"]),
                mock.patch.object(MODULE, "recall", return_value=0) as recall,
            ):
                MODULE.main()
            self.assertIs(recall.call_args.kwargs["include_digests"], True)
            fixture = root / "suite.json"
            fixture.write_text(json.dumps({"schema_version": 1, "cases": [{
                "id": "digest-hidden", "query": "widget", "mode": "fast", "provider": "native",
                "expected_paths": [], "any_of_paths": [], "forbidden_paths": [digest_path],
                "allow_degraded": False, "expect_empty": True,
            }]}), encoding="utf-8")
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
                contextlib.redirect_stdout(out),
            ):
                code = MODULE.evaluate_recall(fixture, True)
            self.assertEqual(code, 0, out.getvalue())
            self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_a_written_digest_passes_lint_and_cannot_create_unresolved_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            odd = cwd.parent / "x[[Gone]]y" / "alpha"
            odd.mkdir(parents=True)
            records = self.claude_records(odd, prompt="See [[Missing Note]] and [[Other|alias]]", reply="Ran [[Nope]]")
            records.append({"cwd": str(odd), "sessionId": "abcdef12-3456-7890", "isSidechain": False, "type": "assistant",
                            "message": {"role": "assistant", "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": str(odd / "[[Gone]].py")}},
                                {"type": "tool_use", "name": "Bash", "input": {"command": "echo [[Gone]]"}}]}})
            session = self.jsonl(root / "t" / "s.jsonl", records)
            self.run_digest(config, "--session", str(session), "--write")
            target = vault / "projects" / "alpha" / "journal" / "auto" / "2026-03-01-claude-abcdef12.md"
            text = target.read_text(encoding="utf-8")
            self.assertNotIn("[[", text)
            self.assertIn("type: session-digest", text)
            self.assertNotIn("status:", text)
            findings = MODULE.lint_vault({"vault": vault})["findings"]
            self.assertEqual(
                [f for f in findings if f["path"] == target.relative_to(vault).as_posix()], []
            )


    def test_project_paths_drive_session_start_and_digest_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            vault, config, cwd = self.make_world(root)
            (vault / "projects" / "alpha" / "hot.md").write_text(
                "# Hot\n\nMAPPED-CAPSULE\n", encoding="utf-8"
            )
            stranger = cwd.parent / "stranger"
            stranger.mkdir()
            _, out, _ = self.run_session_start(config, {"cwd": str(stranger)})
            self.assertNotIn("MAPPED-CAPSULE", out)
            self.config_with(config, project_paths={str(stranger): "alpha"})
            _, out, _ = self.run_session_start(config, {"cwd": str(stranger / "sub")})
            self.assertIn("MAPPED-CAPSULE", out)
            claude = root / "claude"
            env = {"CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(root / "codex")}
            self.add_session(claude, stranger, "77777777-mapped", 3600)
            self.run_pending(config, stranger, env)
            self.assertEqual(self.written(vault), {"2026-03-01-claude-77777777.md"})

    def test_session_start_fails_open_on_unexpected_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            self.config_with(config, auto_digest=True)
            spawn = mock.Mock()
            with mock.patch.object(MODULE, "bounded_context", side_effect=RuntimeError("boom")):
                code, out, _ = self.run_session_start(config, {"cwd": str(cwd)}, spawn)
            self.assertEqual((code, out), (0, ""))
            spawn.assert_not_called()

    def test_write_regenerates_only_a_stale_digest_of_the_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            records = self.claude_records(cwd)
            session = self.jsonl(root / "t" / "s.jsonl", records)
            target = vault / "projects" / "alpha" / "journal" / "auto" / "2026-03-01-claude-abcdef12.md"
            self.run_digest(config, "--session", str(session), "--write")
            first = target.read_text(encoding="utf-8")
            self.assertNotIn("resumed.py", first)

            records.append({"cwd": str(cwd), "sessionId": "abcdef12-3456-7890", "isSidechain": False,
                            "type": "assistant", "timestamp": "2026-03-01T11:00:00.000Z",
                            "message": {"role": "assistant", "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": str(cwd / "resumed.py")}}]}})
            self.jsonl(session, records)
            stamp = target.stat().st_mtime
            os.utime(session, (stamp - 100, stamp - 100))
            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            self.assertTrue(out.startswith("exists:"), out)
            self.assertEqual(target.read_text(encoding="utf-8"), first)

            os.utime(session, (stamp + 100, stamp + 100))
            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("updated: "), out)
            self.assertTrue(out.endswith(f"/{target.name}\n"), out)
            self.assertIn("resumed.py", target.read_text(encoding="utf-8"))
            self.assertEqual(list(target.parent.glob(".*")), [])
            self.assertEqual(len(list(target.parent.iterdir())), 1)

    def test_write_keeps_stale_targets_that_are_not_digests_of_the_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            session = self.jsonl(root / "t" / "s.jsonl", self.claude_records(cwd))
            auto = vault / "projects" / "alpha" / "journal" / "auto"
            target = auto / "2026-03-01-claude-abcdef12.md"
            outside = root / "outside.md"
            outside.write_text("---\ntype: session-digest\nsession: abcdef12\n---\nOUTSIDE\n", encoding="utf-8")
            auto.mkdir(parents=True)
            cases = {
                "hand-written": "---\ntype: journal\nsession: abcdef12\n---\nmine\n",
                "other-session": "---\ntype: session-digest\nsession: 99999999\n---\nother\n",
                "no-frontmatter": "mine\n",
            }
            for name, text in cases.items():
                target.write_text(text, encoding="utf-8")
                os.utime(target, (1_000_000, 1_000_000))
                code, out, _ = self.run_digest(config, "--session", str(session), "--write")
                self.assertTrue(out.startswith("exists:"), name)
                self.assertEqual(target.read_text(encoding="utf-8"), text, name)
            target.unlink()
            target.symlink_to(outside)
            code, out, _ = self.run_digest(config, "--session", str(session), "--write")
            self.assertTrue(out.startswith("exists:"))
            self.assertTrue(target.is_symlink())
            self.assertIn("OUTSIDE", outside.read_text(encoding="utf-8"))

    def test_pending_regenerates_a_resumed_session_and_remembers_foreign_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd, claude, codex, env = self.pending_world(root)
            transcript = self.add_session(claude, cwd, "11111111-done", 7200)
            auto = vault / "projects" / "alpha" / "journal" / "auto"
            self.run_pending(config, cwd, env)
            digest = auto / "2026-03-01-claude-11111111.md"
            self.assertTrue(digest.is_file())
            first = digest.read_text(encoding="utf-8")
            opened: list[str] = []
            real = MODULE.digest_transcript

            def spy(path, deadline=None):
                opened.append(Path(path).stem)
                return real(path, deadline)

            with mock.patch.object(MODULE, "digest_transcript", spy):
                self.run_pending(config, cwd, env)
                self.assertEqual(opened, [])
                self.jsonl(transcript, self.session_records(cwd, "11111111-done", users=4))
                later = digest.stat().st_mtime + 3
                os.utime(transcript, (later, later))
                MODULE_TIME = mock.patch.object(MODULE.time, "time", return_value=later + 7200)
                with MODULE_TIME:
                    self.run_pending(config, cwd, env)
            self.assertEqual(opened, ["11111111-done"])
            self.assertNotEqual(digest.read_text(encoding="utf-8"), first)
            self.assertIn("- Turns: 4", digest.read_text(encoding="utf-8"))

            foreign = self.add_session(claude, cwd, "22222222-mine", 7200)
            kept = auto / "2026-03-01-claude-22222222.md"
            kept.write_text("hand written\n", encoding="utf-8")
            os.utime(kept, (1_000_000, 1_000_000))
            with mock.patch.object(MODULE, "digest_transcript", spy):
                self.run_pending(config, cwd, env)
                self.run_pending(config, cwd, env)
            self.assertEqual(kept.read_text(encoding="utf-8"), "hand written\n")
            self.assertEqual(opened.count("22222222-mine"), 1)

    def test_digest_recent_honours_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            cwd = cwd.resolve()
            encoded = MODULE.re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
            claude = root / "claude"
            self.jsonl(
                claude / "projects" / encoded / "11111111-aaaa.jsonl",
                self.claude_records(cwd, prompt="CWD-PROMPT"),
            )
            env = {"CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(root / "codex")}
            code, out, _ = self.run_digest(config, "--recent", f"--cwd={cwd}", cwd=root, env=env)
            self.assertEqual(code, 0)
            self.assertIn("CWD-PROMPT", out)
            code, out, _ = self.run_digest(config, "--recent", cwd=root, env=env)
            self.assertEqual((code, out), (1, ""))


class TasksAndCaptureTests(unittest.TestCase):
    def make_world(self, root: Path) -> tuple[Path, Path, Path]:
        vault = root / "vault"
        (vault / "wiki").mkdir(parents=True)
        (vault / "projects" / "alpha" / "tasks").mkdir(parents=True)
        (vault / "projects" / "beta" / "tasks").mkdir(parents=True)
        (vault / "inbox").mkdir()
        (vault / "wiki" / "tasks.md").write_text(
            "- [ ] Global task\n- [x] Closed task\n", encoding="utf-8"
        )
        (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
            "# Todo\n- [ ] Alpha one\n- [x] Alpha done\n  - [ ] Alpha nested\n", encoding="utf-8"
        )
        (vault / "projects" / "beta" / "tasks" / "TODO.md").write_text(
            "- [ ] Beta one\n", encoding="utf-8"
        )
        config = root / "config.json"
        config.write_text(json.dumps({"vault": str(vault), "auto_commit": False}), encoding="utf-8")
        cwd = root / "home" / "code" / "alpha"
        cwd.mkdir(parents=True)
        return vault, config, cwd

    def run_cli(self, config: Path, *argv: str, stdin: str = "", cwd: Path | None = None):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
            mock.patch.object(sys, "argv", ["obsidian_memory.py", *argv]),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            mock.patch.object(MODULE.Path, "home", return_value=config.parent / "home"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            previous = Path.cwd()
            if cwd is not None:
                os.chdir(cwd)
            try:
                code = MODULE.main()
            finally:
                os.chdir(previous)
        return code, out.getvalue(), err.getvalue()

    def tree(self, root: Path) -> dict[str, bytes]:
        return {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()
        }

    def capture(self, config: Path, *argv: str, stdin: str = "", cwd: Path | None = None) -> dict:
        code, out, err = self.run_cli(config, "capture", *argv, "--json", stdin=stdin, cwd=cwd)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_tasks_lists_the_session_project_then_global_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            before = self.tree(vault)
            code, out, err = self.run_cli(config, "tasks", "--json", cwd=cwd)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(
                json.loads(out),
                {
                    "project": "alpha",
                    "tasks": [
                        {"path": "projects/alpha/tasks/TODO.md", "line": 2, "text": "Alpha one"},
                        {"path": "projects/alpha/tasks/TODO.md", "line": 4, "text": "Alpha nested"},
                        {"path": "wiki/tasks.md", "line": 1, "text": "Global task"},
                    ],
                    "truncated": False,
                },
            )
            code, out, _ = self.run_cli(config, "tasks", f"--cwd={root}", "--json")
            self.assertEqual(
                json.loads(out),
                {"project": None, "tasks": [
                    {"path": "wiki/tasks.md", "line": 1, "text": "Global task"}], "truncated": False},
            )
            code, out, _ = self.run_cli(config, "tasks", cwd=cwd)
            self.assertEqual(
                out.splitlines(),
                [
                    "projects/alpha/tasks/TODO.md:2 Alpha one",
                    "projects/alpha/tasks/TODO.md:4 Alpha nested",
                    "wiki/tasks.md:1 Global task",
                ],
            )
            self.assertEqual(self.tree(vault), before)

    def test_tasks_project_flag_is_validated_and_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            code, out, _ = self.run_cli(config, "tasks", "--project=beta", "--json", cwd=cwd)
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(out),
                {"project": "beta", "tasks": [
                    {"path": "projects/beta/tasks/TODO.md", "line": 1, "text": "Beta one"}],
                 "truncated": False},
            )
            for name in ("missing", "../wiki", ".git", "_TEMPLATE"):
                code, out, err = self.run_cli(config, "tasks", f"--project={name}", "--json")
                self.assertEqual((code, out), (2, ""), name)
                self.assertIn("--project", err)

    def test_tasks_limit_is_clamped_and_reports_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
                "".join(f"- [ ] Task {n}\n" for n in range(150)), encoding="utf-8"
            )

            def listing(*argv: str) -> dict:
                code, out, _ = self.run_cli(config, "tasks", "--project=alpha", "--json", *argv)
                self.assertEqual(code, 0)
                return json.loads(out)

            self.assertEqual(len(listing()["tasks"]), 20)
            self.assertTrue(listing()["truncated"])
            self.assertEqual(len(listing("--limit=0")["tasks"]), 1)
            self.assertEqual(len(listing("--limit=-5")["tasks"]), 1)
            self.assertEqual(len(listing("--limit=5000")["tasks"]), 100)
            self.assertTrue(listing("--limit=5000")["truncated"])
            exact = listing("--limit=100")
            self.assertEqual(exact["tasks"][-1]["text"], "Task 99")
            (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
                "- [ ] a\n- [ ] b\n", encoding="utf-8"
            )
            self.assertFalse(listing("--limit=2")["truncated"])
            self.assertTrue(listing("--limit=1")["truncated"])

    def test_tasks_text_is_stripped_of_controls_and_clipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
                "- [ ] bell\x07 and\x1b[31m red\x7f <b>keep</b>\n- [ ] " + "x" * 400 + "\n",
                encoding="utf-8",
            )
            code, out, _ = self.run_cli(config, "tasks", "--project=alpha", "--json")
            tasks = json.loads(out)["tasks"]
            self.assertEqual(tasks[0]["text"], "bell and[31m red <b>keep</b>")
            self.assertEqual(len(tasks[1]["text"]), 300)

    def test_tasks_skips_a_task_file_that_resolves_outside_the_vault(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            outside = root / "outside.md"
            outside.write_text("- [ ] OUTSIDE\n", encoding="utf-8")
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            todo.unlink()
            todo.symlink_to(outside)
            code, out, _ = self.run_cli(config, "tasks", "--project=alpha", "--json")
            self.assertEqual(json.loads(out)["tasks"], [])
            self.assertNotIn("OUTSIDE", out)

    def test_capture_inbox_writes_once_with_unreviewed_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            before = self.tree(vault)
            result = self.capture(
                config, "--kind=inbox", "--title=Fix the Café Widget!", stdin="line one\r\nline\x07 two\n\n",
                cwd=cwd,
            )
            today = dt.date.today().isoformat()
            relative = f"inbox/{today}-fix-the-cafe-widget.md"
            self.assertEqual(result, {"status": "written", "path": relative})
            note = vault / relative
            self.assertEqual(
                note.read_text(encoding="utf-8"),
                "---\ntype: inbox\norigin: agent\nverified: false\n"
                f"created: {today}\nupdated: {today}\ntags: [inbox]\nproject: \"alpha\"\n---\n\n"
                "# Fix the Café Widget!\n\nline one\nline two\n",
            )
            self.assertEqual(
                set(self.tree(vault)) - set(before), {relative}
            )
            self.assertEqual(list(note.parent.glob(".*")), [])
            findings = MODULE.lint_vault({"vault": vault})["findings"]
            self.assertEqual([f for f in findings if f["path"] == relative], [])

            note.write_text("edited\n", encoding="utf-8")
            again = self.capture(config, "--kind=inbox", "--title=Fix the Café Widget!", stdin="other")
            self.assertEqual(again, {"status": "exists", "path": relative})
            self.assertEqual(note.read_text(encoding="utf-8"), "edited\n")

    def test_capture_inbox_text_output_and_no_project_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            code, out, err = self.run_cli(config, "capture", "--kind=inbox", "--title=Plain", cwd=root)
            today = dt.date.today().isoformat()
            self.assertEqual((code, out, err), (0, f"written: inbox/{today}-plain.md\n", ""))
            note = (vault / "inbox" / f"{today}-plain.md").read_text(encoding="utf-8")
            self.assertNotIn("project:", note)
            self.assertTrue(note.endswith("# Plain\n"))
            code, out, _ = self.run_cli(config, "capture", "--kind=inbox", "--title=Plain", cwd=root)
            self.assertEqual((code, out), (0, f"exists: inbox/{today}-plain.md\n"))

    def test_captured_inbox_notes_stay_out_of_recall(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            result = self.capture(config, "--kind=inbox", "--title=Zebracorn idea", stdin="zebracorn details")
            self.assertEqual(result["status"], "written")
            (vault / "wiki" / "known.md").write_text(
                "---\ntype: concept\nstatus: active\ncreated: 2026-01-01\n---\nzebracorn reference\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}):
                loaded, _ = MODULE.load_config()
            loaded["recall_provider"] = "native"
            payload = MODULE.recall_payload(loaded, "zebracorn", "fast", 10, provider="native")
            self.assertEqual([hit["path"] for hit in payload["results"]], ["wiki/known.md"])

    def test_mcp_capture_refuses_oversize_input_instead_of_truncating(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)

            def call(**arguments: str) -> dict:
                with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}):
                    return MODULE.mcp_call_tool(
                        {"name": "memory_capture", "arguments": {"kind": "inbox", "cwd": str(cwd), **arguments}}
                    )

            long_title = call(title="t" * (MODULE.CAPTURE_TITLE_MAX_CHARS + 1))
            long_body = call(title="ok", body="b" * (MODULE.CAPTURE_BODY_MAX_CHARS + 1))
            self.assertIs(long_title["isError"], True)
            self.assertIn("title must be", long_title["content"][0]["text"])
            self.assertIs(long_body["isError"], True)
            self.assertIn("body must be at most", long_body["content"][0]["text"])
            self.assertEqual(self.tree(vault / "inbox"), {})
            accepted = call(title="ok", body="b" * MODULE.CAPTURE_BODY_MAX_CHARS)
            self.assertEqual(accepted["structuredContent"]["status"], "written")
            written = (vault / accepted["structuredContent"]["path"]).read_text(encoding="utf-8")
            self.assertIn("b" * MODULE.CAPTURE_BODY_MAX_CHARS, written)

    def test_capture_inbox_title_bounds_and_slug(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            for argv in (["--title="], ["--title=   "], ["--title=one\ntwo"], ["--title=" + "t" * 201]):
                code, out, err = self.run_cli(config, "capture", "--kind=inbox", "--json", *argv)
                self.assertEqual((code, out), (2, ""), argv)
                self.assertIn("title must be", err)
            code, out, err = self.run_cli(
                config, "capture", "--kind=inbox", "--json", "--title=ok", stdin="b" * 20_001
            )
            self.assertEqual((code, out), (2, ""))
            # A CRLF body whose first 20,001 characters clean up to <= 20,000 must
            # still be refused, not silently cut at the stdin read bound.
            code, out, err = self.run_cli(
                config, "capture", "--kind=inbox", "--json", "--title=crlf", stdin="a\r\n" * 15_000
            )
            self.assertEqual((code, out), (2, ""))
            self.assertIn("body must be at most", err)
            self.assertEqual(self.capture(config, "--kind=inbox", "--title=!!! ???")["reason"], "invalid-title")
            self.assertEqual(self.capture(config, "--kind=inbox", "--title=日本語")["reason"], "invalid-title")
            self.assertEqual(self.tree(vault / "inbox"), {})
            long = self.capture(config, "--kind=inbox", "--title=" + "word " * 40, stdin="b" * 20_000)
            name = Path(long["path"]).stem
            self.assertEqual(long["status"], "written")
            self.assertLessEqual(len(name.split("-", 3)[3]), 60)
            self.assertFalse(name.endswith("-"))
            self.assertTrue(
                all(c.islower() and c.isascii() or c.isdigit() or c == "-" for c in name)
            )

    def test_capture_task_appends_preserving_existing_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            original = b"- [ ] caf\xc3\xa9\r\n\xff\xfe raw\n\n- [x] done\n\n"
            todo.write_bytes(original)
            todo.chmod(0o640)
            before = self.tree(vault)
            result = self.capture(config, "--kind=task", "--title=New   thing", cwd=cwd)
            self.assertEqual(result, {"status": "written", "path": "projects/alpha/tasks/TODO.md"})
            self.assertEqual(todo.read_bytes(), original + b"- [ ] New   thing\n")
            self.assertEqual(todo.stat().st_mode & 0o777, 0o640)
            self.assertEqual(
                {k for k, v in self.tree(vault).items() if before.get(k) != v},
                {"projects/alpha/tasks/TODO.md"},
            )
            self.assertEqual(list(todo.parent.glob(".*")), [])

            todo.write_bytes(b"- [ ] no newline")
            self.capture(config, "--kind=task", "--title=Second", cwd=cwd)
            self.assertEqual(todo.read_bytes(), b"- [ ] no newline\n- [ ] Second\n")
            todo.write_bytes(b"")
            self.capture(config, "--kind=task", "--title=First", cwd=cwd)
            self.assertEqual(todo.read_bytes(), b"- [ ] First\n")

    def test_capture_task_detects_open_duplicates_after_normalising(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            before = todo.read_bytes()
            for title in ("alpha ONE", "  Alpha   one "):
                result = self.capture(config, "--kind=task", f"--title={title}", cwd=cwd)
                self.assertEqual(result, {"status": "exists", "path": "projects/alpha/tasks/TODO.md"})
            self.assertEqual(todo.read_bytes(), before)
            written = self.capture(config, "--kind=task", "--title=Alpha done", cwd=cwd)
            self.assertEqual(written["status"], "written")
            code, out, _ = self.run_cli(config, "capture", "--kind=task", "--title=alpha one", cwd=cwd)
            self.assertEqual(out, "exists: projects/alpha/tasks/TODO.md\n")

    def test_capture_task_targets_and_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            result = self.capture(config, "--kind=task", "--title=Global thing", cwd=root)
            self.assertEqual(result, {"status": "written", "path": "wiki/tasks.md"})
            self.assertTrue((vault / "wiki" / "tasks.md").read_text(encoding="utf-8").endswith("- [ ] Global thing\n"))
            result = self.capture(config, "--kind=task", "--title=Beta thing", "--project=beta", cwd=cwd)
            self.assertEqual(result["path"], "projects/beta/tasks/TODO.md")
            (vault / "projects" / "beta" / "tasks" / "TODO.md").unlink()
            before = self.tree(vault)
            self.assertEqual(
                self.capture(config, "--kind=task", "--title=x", "--project=beta"),
                {"status": "refused", "reason": "target-missing"},
            )
            self.assertEqual(
                self.capture(config, "--kind=task", "--title=x", stdin="some body", cwd=cwd),
                {"status": "refused", "reason": "task-body-unsupported"},
            )
            code, out, err = self.run_cli(config, "capture", "--kind=task", "--title=x", "--project=nope", "--json")
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(self.tree(vault), before)
            code, out, err = self.run_cli(config, "capture", "--kind=task", "--title=x")
            self.assertEqual(code, 0)
            code, out, err = self.run_cli(config.parent / "absent.json", "capture", "--kind=task", "--title=x")
            self.assertEqual((code, out), (1, ""))

    def test_capture_inbox_refuses_a_planted_temporary_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            victim = root / "victim.txt"
            victim.write_text("precious\n", encoding="utf-8")
            today = dt.date.today().isoformat()
            name = f"{today}-planted.md"
            (vault / "inbox" / f".{name}.{os.getpid()}.tmp").symlink_to(victim)
            (vault / "inbox" / f".{name}.{os.getpid()}.{'02' * 6}.tmp").symlink_to(victim)
            with mock.patch.object(MODULE.os, "urandom", return_value=b"\x02" * 6):
                code, out, err = self.run_cli(config, "capture", "--kind=inbox", "--title=planted")
            self.assertEqual((code, out), (1, ""))
            self.assertIn("File exists", err)
            self.assertEqual(victim.read_text(encoding="utf-8"), "precious\n")
            self.assertFalse((vault / "inbox" / name).exists())

    def raced_captures(self, config: Path, cwd: Path, titles: list[str]) -> list[dict]:
        entered = threading.Barrier(len(titles))
        flushed = threading.Barrier(len(titles))
        read, write = MODULE.capture_task_read, MODULE.capture_task_write

        def meet(barrier: threading.Barrier) -> None:
            try:
                barrier.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass

        def slow_read(path: Path):
            result = read(path)
            meet(entered)
            return result

        def slow_write(path: Path, payload: bytes) -> None:
            meet(flushed)
            write(path, payload)

        outcomes: list[dict] = []
        with (
            mock.patch.object(MODULE, "capture_task_read", slow_read),
            mock.patch.object(MODULE, "capture_task_write", slow_write),
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
        ):
            loaded, config_file = MODULE.load_config()
            lock_path = config_file.with_name(f"{config_file.stem}.capture.lock")

            def run(title: str) -> None:
                outcomes.append(
                    MODULE.capture_payload(loaded, "task", title, "", "alpha", str(cwd), lock_path)
                )

            threads = [threading.Thread(target=run, args=(title,)) for title in titles]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        return outcomes

    def test_racing_captures_of_the_same_task_land_exactly_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            before = todo.read_bytes()
            outcomes = self.raced_captures(config, cwd, ["Race me", "race   ME"])
            self.assertEqual(sorted(o["status"] for o in outcomes), ["exists", "written"])
            added = todo.read_bytes()[len(before):]
            self.assertEqual(len(added.splitlines()), 1)
            self.assertEqual(MODULE.capture_task_key(added.decode().removeprefix("- [ ] ")), "race me")

    def test_racing_captures_of_different_tasks_both_land(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            before = todo.read_bytes()
            outcomes = self.raced_captures(config, cwd, ["Race one", "Race two"])
            self.assertEqual([o["status"] for o in outcomes], ["written", "written"])
            tail = todo.read_bytes()[len(before):]
            self.assertEqual(sorted(tail.splitlines()), [b"- [ ] Race one", b"- [ ] Race two"])
            self.assertTrue(todo.read_bytes().startswith(before))

    def test_capture_task_rechecks_after_an_edit_between_read_and_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            original = todo.read_bytes()
            read = MODULE.capture_task_read
            edits = [b"- [ ] Typed in Obsidian\n"]

            def edit_after_read(path: Path):
                result = read(path)
                if edits:
                    with path.open("ab") as handle:
                        handle.write(edits.pop())
                return result

            with mock.patch.object(MODULE, "capture_task_read", edit_after_read):
                result = self.capture(config, "--kind=task", "--title=typed in obsidian", cwd=cwd)
            self.assertEqual(result["status"], "exists")
            self.assertEqual(todo.read_bytes(), original + b"- [ ] Typed in Obsidian\n")

    def test_capture_task_gives_up_when_the_file_never_settles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            read = MODULE.capture_task_read
            counter = [0]

            def churn(path: Path):
                result = read(path)
                counter[0] += 1
                with path.open("ab") as handle:
                    handle.write(f"- [x] churn {counter[0]}\n".encode())
                return result

            with mock.patch.object(MODULE, "capture_task_read", churn):
                result = self.capture(config, "--kind=task", "--title=Never lands", cwd=cwd)
            self.assertEqual(result, {"status": "refused", "reason": "target-busy"})
            self.assertNotIn(b"Never lands", todo.read_bytes())
            self.assertEqual(counter[0], MODULE.CAPTURE_APPEND_ATTEMPTS)

    def test_capture_task_preserves_an_edit_landing_just_before_the_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            original = todo.read_bytes()
            write = MODULE.capture_task_write

            def edit_then_write(path: Path, payload: bytes) -> None:
                with path.open("ab") as handle:
                    handle.write(b"- [ ] Human line\n")
                write(path, payload)

            with mock.patch.object(MODULE, "capture_task_write", edit_then_write):
                result = self.capture(config, "--kind=task", "--title=Robot line", cwd=cwd)
            self.assertEqual(result["status"], "written")
            self.assertEqual(
                todo.read_bytes(), original + b"- [ ] Human line\n- [ ] Robot line\n"
            )

    def test_capture_task_refuses_a_target_swapped_for_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            elsewhere = vault / "wiki" / "tasks.md"
            before = elsewhere.read_bytes()
            read = MODULE.capture_task_read
            swapped = [False]

            def swap_after_read(path: Path):
                result = read(path)
                if not swapped[0]:
                    swapped[0] = True
                    stash = path.with_name("TODO.moved")
                    path.rename(stash)
                    path.symlink_to(elsewhere)
                return result

            with mock.patch.object(MODULE, "capture_task_read", swap_after_read):
                code, out, err = self.run_cli(
                    config, "capture", "--kind=task", "--title=Sneaky", "--json", cwd=cwd
                )
            self.assertEqual((code, out), (1, ""))
            self.assertIn("symbolic links", err)
            self.assertEqual(elsewhere.read_bytes(), before)
            link = todo.parent / "link.md"
            link.symlink_to(elsewhere)
            with self.assertRaises(OSError):
                MODULE.capture_task_write(link, b"- [ ] direct\n")
            self.assertEqual(elsewhere.read_bytes(), before)

    def test_capture_refuses_high_confidence_credentials_without_echoing_them(self) -> None:
        secrets = {
            "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "aws-access-key": "AKIA" + "ABCDEFGHIJKLMNOP",
            "github-token": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
            "slack-token": "xoxb-1234567890-abcdefghij",
            "api-key": "sk-ant-abcdefghijklmnop1234",
            "gitlab-token": "glpat-" + "abcdefghij0123456789",
            "jwt": "eyJhbGciOiJI.eyJzdWIiOiIx.sigsigsig",
            "bearer-token": "Authorization: Bearer abcdefghijklmnopqrstuvwx",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            before = self.tree(vault)
            for category, secret in secrets.items():
                for kind, title, body in (
                    ("inbox", "plain title", f"note {secret} end"),
                    ("inbox", f"title {secret}", ""),
                    ("task", f"task {secret}", ""),
                ):
                    code, out, err = self.run_cli(
                        config, "capture", f"--kind={kind}", f"--title={title}", "--json", stdin=body, cwd=cwd
                    )
                    self.assertEqual(code, 0, (category, kind))
                    self.assertEqual(
                        json.loads(out), {"status": "refused", "reason": f"secret-{category}"}
                    )
                    self.assertNotIn(secret, out + err)
            code, out, _ = self.run_cli(config, "capture", "--kind=inbox", "--title=a", stdin=secrets["aws-access-key"])
            self.assertEqual(out, "refused: secret-aws-access-key\n")
            self.assertEqual(self.tree(vault), before)

    def test_capture_accepts_ordinary_text_the_digest_would_withhold(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            body = "set max_tokens=250 and password=changeme\nBearer tokens are opaque\nexport PATH=/bin\n"
            result = self.capture(config, "--kind=inbox", "--title=Tuning notes", stdin=body)
            self.assertEqual(result["status"], "written")
            self.assertIn("max_tokens=250", (vault / result["path"]).read_text(encoding="utf-8"))
            self.assertEqual(
                self.capture(config, "--kind=task", "--title=Rotate token handling", cwd=cwd)["status"],
                "written",
            )

    def test_capture_refuses_targets_that_resolve_outside_the_vault(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            outside = root / "outside"
            outside.mkdir()
            (vault / "inbox").rmdir()
            (vault / "inbox").symlink_to(outside)
            self.assertEqual(
                self.capture(config, "--kind=inbox", "--title=Escape"),
                {"status": "refused", "reason": "unsafe-path"},
            )
            self.assertEqual(list(outside.iterdir()), [])
            target = root / "outside.md"
            target.write_text("- [ ] OUT\n", encoding="utf-8")
            todo = vault / "projects" / "alpha" / "tasks" / "TODO.md"
            todo.unlink()
            todo.symlink_to(target)
            self.assertEqual(
                self.capture(config, "--kind=task", "--title=Escape", cwd=cwd),
                {"status": "refused", "reason": "unsafe-path"},
            )
            self.assertEqual(target.read_text(encoding="utf-8"), "- [ ] OUT\n")
            hidden = vault / ".private"
            hidden.mkdir()
            (vault / "wiki" / "tasks.md").unlink()
            (vault / "wiki" / "tasks.md").symlink_to(hidden / "tasks.md")
            (hidden / "tasks.md").write_text("- [ ] H\n", encoding="utf-8")
            self.assertEqual(
                self.capture(config, "--kind=task", "--title=Escape", cwd=root)["reason"],
                "unsafe-path",
            )
            self.assertEqual((hidden / "tasks.md").read_text(encoding="utf-8"), "- [ ] H\n")

    def test_status_reports_the_auto_digest_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            for value in (False, True):
                payload = json.loads(config.read_text(encoding="utf-8"))
                payload["auto_digest"] = value
                config.write_text(json.dumps(payload), encoding="utf-8")
                code, out, err = self.run_cli(config, "status", "--json", f"--cwd={cwd}")
                self.assertEqual((code, err), (0, ""))
                self.assertIs(json.loads(out)["auto_digest"], value)


class AntigravityIntegrationTests(unittest.TestCase):
    def make_world(self, root: Path) -> tuple[Path, Path, Path]:
        vault = root / "vault"
        (vault / "wiki").mkdir(parents=True)
        (vault / "projects" / "alpha" / "tasks").mkdir(parents=True)
        (vault / "projects" / "alpha" / "journal").mkdir(parents=True)
        (vault / "daily").mkdir()
        (vault / "inbox").mkdir()
        (vault / "wiki" / "hot.md").write_text("Global capsule line\n", encoding="utf-8")
        (vault / "projects" / "alpha" / "hot.md").write_text(
            "Alpha resume capsule\n", encoding="utf-8"
        )
        (vault / "wiki" / "tasks.md").write_text("- [ ] Global open\n", encoding="utf-8")
        (vault / "projects" / "alpha" / "tasks" / "TODO.md").write_text(
            "- [ ] Alpha open\n", encoding="utf-8"
        )
        (vault / "projects" / "alpha" / "decision.md").write_text(
            "---\ntype: decision\nstatus: accepted\ndate: 2026-12-01\n---\n# Quartz migration\nWe adopted quartz routing for alpha.\n",
            encoding="utf-8",
        )
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "vault": str(vault),
                    "auto_commit": False,
                    "recall_provider": "native",
                }
            ),
            encoding="utf-8",
        )
        cwd = root / "home" / "code" / "alpha"
        cwd.mkdir(parents=True)
        return vault, config, cwd

    def run_cli(self, config: Path, *argv: str, stdin: str = "", cwd: Path | None = None):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_CONFIG": str(config)}),
            mock.patch.object(sys, "argv", ["obsidian_memory.py", *argv]),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            mock.patch.object(MODULE.Path, "home", return_value=config.parent / "home"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            previous = Path.cwd()
            if cwd is not None:
                os.chdir(cwd)
            try:
                code = MODULE.main()
            finally:
                os.chdir(previous)
        return code, out.getvalue(), err.getvalue()

    def test_agy_session_start_emits_protojson_and_resolves_workspace_and_conversation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            payload = json.loads(config.read_text(encoding="utf-8"))
            payload["auto_digest"] = True
            config.write_text(json.dumps(payload), encoding="utf-8")
            plugin_dir = root / "home" / ".gemini" / "config" / "plugins" / "alpha"
            plugin_dir.mkdir(parents=True)

            with mock.patch.object(MODULE, "spawn_pending_digest") as spawn_digest:
                code, out, err = self.run_cli(
                    config,
                    "session-start",
                    "--agent=agy",
                    stdin=json.dumps(
                        {
                            "workspacePaths": [str(cwd)],
                            "conversationId": "conv-1234-5678",
                        }
                    ),
                    cwd=plugin_dir,
                )
            self.assertEqual((code, err), (0, ""))
            parsed = json.loads(out)
            injected = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Alpha resume capsule", injected)
            self.assertIn("<obsidian-memory-context>", injected)
            spawn_digest.assert_called_once_with(str(cwd), "conv-1234-5678")

            with mock.patch.object(MODULE, "spawn_pending_digest") as spawn_digest:
                code, out, err = self.run_cli(
                    config,
                    "session-start",
                    "--agent=agy",
                    stdin="{}",
                    cwd=plugin_dir,
                )
            self.assertEqual((code, err), (0, ""))
            global_injected = json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Global capsule line", global_injected)
            self.assertNotIn("Alpha resume capsule", global_injected)
            spawn_digest.assert_not_called()

            code, out, err = self.run_cli(
                root / "missing-config.json",
                "session-start",
                "--agent=agy",
                stdin="{}",
            )
            self.assertEqual((code, err, json.loads(out)), (0, "", {}))

    def test_agy_stop_hook_emits_stop_decision_and_reason_without_system_message(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _vault, config, _cwd = self.make_world(root)
            code, out, err = self.run_cli(config, "stop", "--agent=agy", stdin="{}")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), {"decision": "stop"})

            payload = json.loads(config.read_text(encoding="utf-8"))
            payload["auto_commit"] = True
            config.write_text(json.dumps(payload), encoding="utf-8")
            status_path = MODULE.stop_status_path(config)
            MODULE.write_stop_status(
                status_path,
                {
                    "run_id": "prev-1",
                    "ok": False,
                    "detail": "index locked",
                    "reported": False,
                    "streak": 1,
                },
            )
            fake_worker = mock.Mock()
            with mock.patch.object(MODULE, "spawn_stop_commit", return_value=fake_worker):
                code, out, err = self.run_cli(config, "stop", "--agent=agy", stdin="{}")
            self.assertEqual((code, err), (0, ""))
            result = json.loads(out)
            self.assertEqual(result["decision"], "stop")
            self.assertIn("index locked", result["reason"])
            self.assertNotIn("systemMessage", result)

    def test_mcp_stdio_server_handles_protocol_and_memory_tools_end_to_end(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, cwd = self.make_world(root)
            plugin_cwd = root / "home" / ".gemini" / "config" / "plugins" / "alpha"
            plugin_cwd.mkdir(parents=True)
            env = {**os.environ, "OBSIDIAN_MEMORY_CONFIG": str(config)}
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPT), "mcp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=plugin_cwd,
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            try:
                def send(obj: dict) -> dict:
                    proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    self.assertTrue(line, "MCP server closed stdout unexpectedly")
                    return json.loads(line.decode("utf-8"))

                init = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    }
                )
                self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
                self.assertIn("tools", init["result"]["capabilities"])

                proc.stdin.write(
                    b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                )
                proc.stdin.flush()

                ping = send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                self.assertEqual(ping["result"], {})

                listed = send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                names = [tool["name"] for tool in listed["result"]["tools"]]
                self.assertEqual(names, ["memory_recall", "memory_tasks", "memory_capture"])

                recalled = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_recall",
                            "arguments": {"query": "quartz routing", "cwd": str(cwd)},
                        },
                    }
                )["result"]
                self.assertNotIn("isError", recalled)
                self.assertEqual(
                    recalled["structuredContent"]["results"][0]["path"],
                    "projects/alpha/decision.md",
                )

                global_tasks = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "memory_tasks", "arguments": {}},
                    }
                )["result"]["structuredContent"]
                self.assertIsNone(global_tasks["project"])
                self.assertEqual(
                    [t["path"] for t in global_tasks["tasks"]], ["wiki/tasks.md"]
                )

                project_tasks = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_tasks",
                            "arguments": {"cwd": str(cwd)},
                        },
                    }
                )["result"]["structuredContent"]
                self.assertEqual(project_tasks["project"], "alpha")
                self.assertEqual(project_tasks["tasks"][0]["text"], "Alpha open")

                captured = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_capture",
                            "arguments": {
                                "kind": "task",
                                "title": "Wire Antigravity verification",
                                "cwd": str(cwd),
                            },
                        },
                    }
                )["result"]["structuredContent"]
                self.assertEqual(
                    captured,
                    {"status": "written", "path": "projects/alpha/tasks/TODO.md"},
                )
                self.assertIn(
                    "Wire Antigravity verification",
                    (vault / "projects" / "alpha" / "tasks" / "TODO.md").read_text(
                        encoding="utf-8"
                    ),
                )

                secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2"
                refused = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_capture",
                            "arguments": {
                                "kind": "inbox",
                                "title": "Token check",
                                "body": f"never store {secret}",
                            },
                        },
                    }
                )
                self.assertEqual(
                    refused["result"]["structuredContent"],
                    {"status": "refused", "reason": "secret-github-token"},
                )
                self.assertNotIn(secret, json.dumps(refused))

                bad_arg = send(
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_capture",
                            "arguments": {
                                "kind": "task",
                                "title": "Invalid body",
                                "body": "not allowed",
                            },
                        },
                    }
                )["result"]
                self.assertIs(bad_arg["isError"], True)

                unknown_method = send(
                    {"jsonrpc": "2.0", "id": 10, "method": "resources/list"}
                )
                self.assertEqual(unknown_method["error"]["code"], -32601)

                proc.stdin.write(b"{broken\n")
                proc.stdin.flush()
                parse_err = json.loads(proc.stdout.readline().decode("utf-8"))
                self.assertEqual(parse_err["error"]["code"], -32700)

                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=5), 0)
                self.assertEqual(proc.stderr.read(), b"")
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    with contextlib.suppress(OSError):
                        stream.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_mcp_and_agy_boundaries_hold_across_randomized_inputs(self) -> None:
        import random
        import string

        seed = int.from_bytes(os.urandom(8), "big")
        rng = random.Random(seed)
        alphabet = string.printable + "אבגד🚀\x00\x07\x1b"
        for case in range(80):
            raw = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                MODULE.session_start_output(raw, "agy")
            parsed_start = json.loads(out.getvalue())
            if raw:
                self.assertEqual(
                    parsed_start["injectSteps"][0]["systemMessage"]["systemMessage"],
                    raw,
                    f"seed={seed} case={case}",
                )
            else:
                self.assertEqual(parsed_start, {}, f"seed={seed} case={case}")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                MODULE.stop_output("agy", raw or None)
            parsed_stop = json.loads(out.getvalue())
            self.assertEqual(parsed_stop["decision"], "stop", f"seed={seed}")
            self.assertNotIn("systemMessage", parsed_stop, f"seed={seed}")

            req = {
                "jsonrpc": "2.0",
                "id": case,
                "method": "tools/call",
                "params": {
                    "name": rng.choice(["memory_recall", "memory_tasks", "memory_capture", raw]),
                    "arguments": {raw[:12] or "unknown_key": raw},
                },
            }
            with mock.patch.dict(
                os.environ, {"OBSIDIAN_MEMORY_CONFIG": "/nonexistent/config.json"}
            ):
                resp = MODULE.mcp_handle_request(req)
            self.assertIsNotNone(resp, f"seed={seed}")
            assert resp is not None
            self.assertEqual(resp["id"], case, f"seed={seed}")
            self.assertTrue(
                resp.get("result", {}).get("isError") is True or "error" in resp,
                f"seed={seed} resp={resp}",
            )

    def test_agy_digest_parses_transcript_subagents_and_pending_catchup(self) -> None:
        import sqlite3
        from urllib.parse import quote

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault, config, _ = self.make_world(root)
            workspace = root / "home" / "Work Space" / "alpha"
            workspace.mkdir(parents=True)
            agy_home = root / "agy-home"
            agy_home.mkdir()
            db_path = agy_home / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id text PRIMARY KEY, "
                    "workspace_uris text NOT NULL, "
                    "parent_conversation_id text NOT NULL DEFAULT '')"
                )
                uri = "file://" + quote(str(workspace))
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, '')",
                    ("aaaa1111-2222-3333-4444-555555555555", json.dumps([uri])),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    (
                        "bbbb9999-2222-3333-4444-555555555555",
                        json.dumps([uri]),
                        "aaaa1111-2222-3333-4444-555555555555",
                    ),
                )
                conn.commit()

            parent_log = (
                agy_home
                / "brain"
                / "aaaa1111-2222-3333-4444-555555555555"
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            child_log = (
                agy_home
                / "brain"
                / "bbbb9999-2222-3333-4444-555555555555"
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            parent_log.parent.mkdir(parents=True)
            child_log.parent.mkdir(parents=True)
            parent_lines = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:00:00Z",
                    "content": "<USER_REQUEST>\n wire obsidian into agy \n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T10:01:00Z",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {"CommandLine": json.dumps("git status --short")},
                        },
                        {
                            "name": "edit_file",
                            "args": {"Path": json.dumps(str(workspace / "app.py"))},
                        },
                        {
                            "name": "invoke_subagent",
                            "args": {"TypeName": json.dumps("research")},
                        },
                    ],
                },
                {
                    "step_index": 2,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:02:00Z",
                    "content": "<USER_REQUEST>\nverify everything passes\n</USER_REQUEST>",
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T10:03:00Z",
                    "content": "All checks passed cleanly.",
                },
            ]
            child_lines = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:01:30Z",
                    "content": "subagent prompt",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T10:01:45Z",
                    "tool_calls": [
                        {
                            "name": "read_file",
                            "args": {"Path": json.dumps(str(workspace / "notes.md"))},
                        }
                    ],
                },
            ]
            parent_log.write_text(
                "\n".join(json.dumps(row) for row in parent_lines) + "\n",
                encoding="utf-8",
            )
            child_log.write_text(
                "\n".join(json.dumps(row) for row in child_lines) + "\n",
                encoding="utf-8",
            )
            past = time.time() - 3600
            os.utime(parent_log, (past, past))
            os.utime(child_log, (past, past))

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CLI_HOME": str(agy_home)}):
                recent = MODULE.digest_recent_paths(workspace, 5)
                self.assertEqual(recent, [parent_log])

                code, out, err = self.run_cli(
                    config, "digest", f"--cwd={workspace}", "--recent=1"
                )
                self.assertEqual((code, err), (0, ""))
                self.assertIn("agent: agy", out)
                self.assertIn('project: "alpha"', out)
                self.assertIn("session: aaaa1111", out)
                self.assertIn("- Turns: 2", out)
                self.assertIn("- `git status`: 1", out)
                self.assertIn("- research: 1", out)
                self.assertIn("- `app.py`", out)
                self.assertIn("- `notes.md`", out)
                self.assertIn("> wire obsidian into agy", out)
                self.assertIn("> All checks passed cleanly.", out)

                code, out, err = self.run_cli(
                    config, "digest", "--pending", f"--cwd={workspace}"
                )
                self.assertEqual((code, err), (0, ""))

            written = (
                vault
                / "projects"
                / "alpha"
                / "journal"
                / "auto"
                / "2026-12-11-agy-aaaa1111.md"
            )
            self.assertTrue(written.is_file())
            self.assertFalse(
                (
                    vault
                    / "projects"
                    / "alpha"
                    / "journal"
                    / "auto"
                    / "2026-12-11-agy-bbbb9999.md"
                ).exists()
            )


if __name__ == "__main__":
    unittest.main()
