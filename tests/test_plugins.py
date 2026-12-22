#!/usr/bin/env python3
"""Tests for the workspace plugin catalog and installer.

Pure/offline: no agent CLI is invoked. The one thing here that touches a real
user file — Codex hook-trust migration — is exercised against a temp config.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

if sys.version_info < (3, 11):
    current = str(Path(sys.executable).resolve())
    for name in ("python3.14", "python3.13", "python3.12", "python3.11"):
        candidate = shutil.which(name)
        if candidate and str(Path(candidate).resolve()) != current:
            # Run the test file directly; this avoids losing `-m unittest` in sys.argv[0].
            os.execv(candidate, [candidate, str(Path(__file__).resolve())])
    raise SystemExit("tests require Python 3.11+ (tomllib)")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import plugins as pl  # noqa: E402

tomllib = pl.tomllib


def catalog(**overrides) -> dict:
    base = {
        "marketplace": {"name": "ai-workspace", "owner": {"name": "Owner"}, "description": "d"},
        "plugins": [
            {
                "name": "demo",
                "source": "./project/plugins/demo",
                "version": "1.0.0",
                "description": "A demo plugin used by the tests.",
                "keywords": ["demo"],
                "category": "Productivity",
                "codex": {"shortDescription": "short", "capabilities": ["Read"]},
            }
        ],
    }
    base.update(overrides)
    return base


class CatalogValidation(unittest.TestCase):
    def load(self, payload: dict, tmp: Path) -> dict:
        (tmp / "plugins.json").write_text(json.dumps(payload), encoding="utf-8")
        with mock.patch.object(pl, "CATALOG", tmp / "plugins.json"):
            return pl.load_catalog()

    def test_accepts_a_well_formed_catalog(self) -> None:
        with TemporaryDirectory() as tmp:
            loaded = self.load(catalog(), Path(tmp))
            self.assertEqual(loaded["marketplace"]["name"], "ai-workspace")

    def test_rejects_a_missing_marketplace_name(self) -> None:
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "marketplace.name"):
                self.load(catalog(marketplace={"owner": {"name": "x"}}), Path(tmp))

    def test_accepts_claude_core_delivery(self) -> None:
        payload = catalog()
        payload["plugins"][0]["claude_delivery"] = "claude-core"
        with TemporaryDirectory() as tmp:
            loaded = self.load(payload, Path(tmp))
            self.assertTrue(pl.delivered_by_claude_core(loaded["plugins"][0]))
            self.assertFalse(pl.claude_marketplace_needed(loaded))

    def test_accepts_a_codex_only_plugin_skipped_for_claude(self) -> None:
        payload = catalog()
        payload["plugins"][0]["claude_delivery"] = "none"
        with TemporaryDirectory() as tmp:
            loaded = self.load(payload, Path(tmp))
            self.assertFalse(pl.delivered_by_claude_core(loaded["plugins"][0]))
            self.assertFalse(pl.delivered_by_claude_marketplace(loaded["plugins"][0]))
            self.assertFalse(pl.claude_marketplace_needed(loaded))

    def test_rejects_an_unknown_claude_delivery(self) -> None:
        payload = catalog()
        payload["plugins"][0]["claude_delivery"] = "symlink-farm"
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "claude_delivery"):
                self.load(payload, Path(tmp))

    def test_codex_delivery_only_accepts_none(self) -> None:
        payload = catalog()
        with TemporaryDirectory() as tmp:
            payload["plugins"][0]["codex_delivery"] = "none"
            loaded = self.load(payload, Path(tmp))
            self.assertFalse(pl.delivered_to_codex(loaded["plugins"][0]))
            payload["plugins"][0]["codex_delivery"] = "typo"
            with self.assertRaisesRegex(pl.Problem, "codex_delivery"):
                self.load(payload, Path(tmp))

    def test_rejects_duplicate_plugin_names(self) -> None:
        payload = catalog()
        payload["plugins"] = payload["plugins"] + [dict(payload["plugins"][0])]
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "duplicate"):
                self.load(payload, Path(tmp))

    def test_rejects_a_non_relative_source(self) -> None:
        payload = catalog()
        payload["plugins"][0]["source"] = "/absolute/path"
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "repo-relative"):
                self.load(payload, Path(tmp))

    def test_rejects_a_plugin_with_no_description(self) -> None:
        payload = catalog()
        del payload["plugins"][0]["description"]
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "description is required"):
                self.load(payload, Path(tmp))

    def test_rejects_a_plugin_with_no_catalog_version(self) -> None:
        payload = catalog()
        del payload["plugins"][0]["version"]
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "version is required"):
                self.load(payload, Path(tmp))

    def test_rejects_an_empty_plugin_list(self) -> None:
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(pl.Problem, "non-empty"):
                self.load(catalog(plugins=[]), Path(tmp))


class TestCounts(unittest.TestCase):
    def test_the_last_runner_summary_wins(self) -> None:
        self.assertEqual(pl.count_tests("ok   dispatch keeps consent\nRan 29 tests in 7.3s\nOK\n"), 29)
        bun = "✓ a\n✓ b\n\n 1078 pass\n 0 fail\nRan 1078 tests across 40 files. [3.20s]\n"
        self.assertEqual(pl.count_tests(bun), 1078)

    def test_check_scripts_without_a_runner_summary_count_nothing(self) -> None:
        self.assertEqual(pl.count_tests("ok   resume omits -C\nall codex-pair checks passed\n"), 0)

    def test_check_prints_a_ledger_parseable_aggregate(self) -> None:
        outputs = {
            "test_plugins.py": "Ran 53 tests in 2.4s\nOK\n",
            "manage.py": "Ran 196 tests in 90.0s\nOK\n",
            "check.sh": "ok   something\nall codex-pair checks passed\n",
        }

        def fake_run(command, cwd=None, capture_output=False, text=False, check=False, env=None):
            key = next((k for k in outputs if any(k in str(part) for part in command)), "")
            return mock.Mock(returncode=0, stdout="", stderr=outputs.get(key, ""))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_plugins.py").write_text("", encoding="utf-8")
            for name in ("claude-core", "codex-pair"):
                (root / name).mkdir()
            checks = (
                ("claude-core", ["python3", "scripts/manage.py", "check"]),
                ("codex-pair", ["bash", "scripts/check.sh"]),
            )
            output = io.StringIO()
            with (
                mock.patch.object(pl, "ROOT", root),
                mock.patch.object(pl, "CLAUDE_MARKETPLACE", root / "a.json"),
                mock.patch.object(pl, "CODEX_MARKETPLACE", root / "b.json"),
                mock.patch.object(pl, "PROJECT_CHECKS", checks),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl, "check_plugin", return_value=[]),
                mock.patch.object(pl.subprocess, "run", side_effect=fake_run),
                redirect_stdout(output),
            ):
                pl.write_json(root / "a.json", pl.render_marketplace(catalog()), False)
                pl.write_json(root / "b.json", pl.render_marketplace(catalog()), False)
                rc = pl.cmd_check(argparse.Namespace(fast=False))
            self.assertEqual(rc, 0, output.getvalue())
            self.assertRegex(output.getvalue(), r"\nRan 249 tests in \d+\.\d+s\n\nOK\n")


class Rendering(unittest.TestCase):
    def test_both_agents_get_the_same_marketplace(self) -> None:
        rendered = pl.render_marketplace(catalog())
        self.assertEqual(rendered["name"], "ai-workspace")
        self.assertEqual(rendered["plugins"][0]["source"], "./project/plugins/demo")
        self.assertIn("GENERATED", rendered["$comment"])

    def test_rendering_is_deterministic(self) -> None:
        self.assertEqual(pl.render_marketplace(catalog()), pl.render_marketplace(catalog()))

    def test_claude_delivery_is_not_rendered(self) -> None:
        payload = catalog()
        payload["plugins"][0]["claude_delivery"] = "claude-core"
        rendered = pl.render_marketplace(payload)
        self.assertNotIn("claude_delivery", json.dumps(rendered))
        for manifest in pl.render_plugin_manifests(payload, payload["plugins"][0]).values():
            self.assertNotIn("claude_delivery", json.dumps(manifest))

    def test_codex_manifest_adds_skills_and_interface(self) -> None:
        entry = catalog()["plugins"][0]
        manifests = pl.render_plugin_manifests(catalog(), entry)
        codex = next(payload for path, payload in manifests.items() if ".codex-plugin" in str(path))
        claude = next(payload for path, payload in manifests.items() if ".claude-plugin" in str(path))
        self.assertEqual(codex["skills"], "./skills/")
        self.assertEqual(codex["interface"]["shortDescription"], "short")
        self.assertNotIn("interface", claude)
        self.assertEqual(codex["name"], claude["name"])
        self.assertEqual(codex["version"], claude["version"])

    def test_claude_only_plugin_is_absent_from_codex_manifests(self) -> None:
        payload = catalog()
        payload["plugins"][0]["codex_delivery"] = "none"
        self.assertEqual(pl.render_marketplace(payload, "codex")["plugins"], [])
        self.assertEqual(len(pl.render_marketplace(payload)["plugins"]), 1)
        manifests = pl.render_plugin_manifests(payload, payload["plugins"][0])
        self.assertEqual(len(manifests), 1)
        self.assertTrue(all(".claude-plugin" in str(path) for path in manifests))
        self.assertNotIn("codex_delivery", json.dumps(list(manifests.values())))

    def test_catalog_check_accepts_different_agent_marketplaces(self) -> None:
        payload = catalog()
        payload["plugins"][0]["codex_delivery"] = "none"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude, codex = root / "claude.json", root / "codex.json"
            pl.write_json(claude, pl.render_marketplace(payload, "claude"), False)
            pl.write_json(codex, pl.render_marketplace(payload, "codex"), False)
            with (
                mock.patch.object(pl, "ROOT", root),
                mock.patch.object(pl, "CLAUDE_MARKETPLACE", claude),
                mock.patch.object(pl, "CODEX_MARKETPLACE", codex),
                mock.patch.object(pl, "load_catalog", return_value=payload),
                mock.patch.object(pl, "check_plugin", return_value=[]),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(pl.cmd_check(argparse.Namespace(fast=True)), 0)

    def test_the_marketplace_version_follows_the_catalog(self) -> None:
        entry = catalog()["plugins"][0]
        entry["version"] = "9.9.9"
        self.assertEqual(pl.plugin_version(entry), "9.9.9")

    def test_codex_discovers_existing_mcp_companion(self) -> None:
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            entry = catalog()["plugins"][0]
            with mock.patch.object(pl, "plugin_dir", return_value=directory):
                before = pl.render_plugin_manifests(catalog(), entry)
                self.assertTrue(all("mcpServers" not in p for p in before.values()))
                (directory / ".mcp.json").write_text('{"mcpServers": {}}')
                after = pl.render_plugin_manifests(catalog(), entry)
                self.assertEqual(after[directory / ".codex-plugin/plugin.json"]["mcpServers"], "./.mcp.json")
                self.assertNotIn("mcpServers", after[directory / ".claude-plugin/plugin.json"])

    def test_claude_loads_an_existing_function_hooks_module(self) -> None:
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            entry = catalog()["plugins"][0]
            with mock.patch.object(pl, "plugin_dir", return_value=directory):
                before = pl.render_plugin_manifests(catalog(), entry)
                self.assertTrue(all("hooks" not in p for p in before.values()))
                (directory / "hooks").mkdir()
                (directory / "hooks" / "mod.json").write_text('{"modules": ["./register.tsx"]}')
                (directory / "types").mkdir()
                (directory / "types" / "index.d.ts").write_text("export {}\n")
                after = pl.render_plugin_manifests(catalog(), entry)
                claude = after[directory / ".claude-plugin/plugin.json"]
                self.assertEqual((claude["hooks"], claude["types"]), ("./hooks/mod.json", "./types/index.d.ts"))
                self.assertTrue({"hooks", "types"}.isdisjoint(after[directory / ".codex-plugin/plugin.json"]))

    def test_codex_loads_an_existing_codex_hooks_file(self) -> None:
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            entry = catalog()["plugins"][0]
            with mock.patch.object(pl, "plugin_dir", return_value=directory):
                before = pl.render_plugin_manifests(catalog(), entry)
                self.assertTrue(all("hooks" not in p for p in before.values()))
                (directory / "codex").mkdir()
                (directory / "codex" / "hooks.json").write_text('{"hooks": {}}')
                after = pl.render_plugin_manifests(catalog(), entry)
                self.assertEqual(after[directory / ".codex-plugin/plugin.json"]["hooks"], "./codex/hooks.json")
                self.assertNotIn("hooks", after[directory / ".claude-plugin/plugin.json"])

    def test_the_live_obsidian_memory_manifests_split_hooks_by_agent(self) -> None:
        directory = ROOT / "wiki" / "plugins" / "obsidian-memory"
        codex = json.loads((directory / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        claude = json.loads((directory / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual((codex["hooks"], claude["hooks"]), ("./codex/hooks.json", "./hooks/mod.json"))
        self.assertFalse((directory / "hooks" / "hooks.json").exists())

    def test_claude_block_extends_only_the_claude_manifest(self) -> None:
        entry = {**catalog()["plugins"][0], "claude": {"userConfig": {"pane": {"type": "boolean", "default": True}}}}
        manifests = pl.render_plugin_manifests(catalog(), entry)
        codex = next(payload for path, payload in manifests.items() if ".codex-plugin" in str(path))
        claude = next(payload for path, payload in manifests.items() if ".claude-plugin" in str(path))
        self.assertEqual(claude["userConfig"], entry["claude"]["userConfig"])
        self.assertNotIn("userConfig", codex)
        self.assertNotIn("claude", pl.render_marketplace(catalog())["plugins"][0])

    def test_plugin_ids_are_marketplace_scoped(self) -> None:
        self.assertEqual(pl.plugin_id(catalog(), catalog()["plugins"][0]), "demo@ai-workspace")


class DriftDetection(unittest.TestCase):
    def test_write_json_reports_change_and_is_idempotent(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "out.json"
            self.assertTrue(pl.write_json(path, {"a": 1}, check_only=False))
            self.assertFalse(pl.write_json(path, {"a": 1}, check_only=False))
            self.assertTrue(pl.write_json(path, {"a": 2}, check_only=True))
            self.assertEqual(json.loads(path.read_text())["a"], 1, "check mode must not write")

    def test_the_live_repo_has_no_drift(self) -> None:
        """The committed manifests must equal what the catalog renders."""
        live = pl.load_catalog()
        for path, agent in ((pl.CLAUDE_MARKETPLACE, "claude"), (pl.CODEX_MARKETPLACE, "codex")):
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                pl.render_marketplace(live, agent),
                f"{path} is stale — run scripts/plugins.py sync",
            )
        for entry in live["plugins"]:
            for path, payload in pl.render_plugin_manifests(live, entry).items():
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload, str(path))


class PluginValidation(unittest.TestCase):
    def build(self, tmp: Path, *, description: str = "x" * 90, skill_name: str = "demo") -> dict:
        entry = catalog()["plugins"][0]
        directory = tmp / "project" / "plugins" / "demo"
        (directory / ".claude-plugin").mkdir(parents=True)
        (directory / ".codex-plugin").mkdir(parents=True)
        for manifest in (".claude-plugin", ".codex-plugin"):
            (directory / manifest / "plugin.json").write_text(json.dumps({"name": "demo"}))
        skill = directory / "skills" / skill_name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: {description}\n---\n\nbody\n", encoding="utf-8"
        )
        return entry

    def test_a_well_formed_plugin_passes(self) -> None:
        with TemporaryDirectory() as tmp:
            entry = self.build(Path(tmp))
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                self.assertEqual(pl.check_plugin(entry), [])

    def test_a_thin_description_is_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            entry = self.build(Path(tmp), description="too short")
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                self.assertTrue(any("too thin" in problem for problem in pl.check_plugin(entry)))

    def test_a_frontmatter_name_mismatch_is_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            entry = catalog()["plugins"][0]
            directory = Path(tmp) / "project" / "plugins" / "demo"
            (directory / ".claude-plugin").mkdir(parents=True)
            (directory / ".codex-plugin").mkdir(parents=True)
            for manifest in (".claude-plugin", ".codex-plugin"):
                (directory / manifest / "plugin.json").write_text(json.dumps({"name": "demo"}))
            skill = directory / "skills" / "actual"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"---\nname: other\ndescription: {'x' * 90}\n---\nbody\n")
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                self.assertTrue(any("must match" in problem for problem in pl.check_plugin(entry)))

    def test_a_missing_skills_directory_is_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            entry = catalog()["plugins"][0]
            directory = Path(tmp) / "project" / "plugins" / "demo"
            (directory / ".claude-plugin").mkdir(parents=True)
            (directory / ".codex-plugin").mkdir(parents=True)
            for manifest in (".claude-plugin", ".codex-plugin"):
                (directory / manifest / "plugin.json").write_text(json.dumps({"name": "demo"}))
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                self.assertTrue(any("no skills/" in problem for problem in pl.check_plugin(entry)))

    def test_claude_mod_beside_an_auto_discovered_hooks_file_is_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            entry = self.build(Path(tmp))
            hooks = Path(tmp) / "project" / "plugins" / "demo" / "hooks"
            hooks.mkdir()
            (hooks / "mod.json").write_text('{"modules": ["./register.ts"]}')
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                self.assertEqual(pl.check_plugin(entry), [])
                (hooks / "hooks.json").write_text('{"hooks": {}}')
                problems = pl.check_plugin(entry)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("hooks/mod.json and hooks/hooks.json both exist", problems[0])
            self.assertIn("codex/hooks.json", problems[0])

    def test_a_missing_directory_is_reported_once(self) -> None:
        with TemporaryDirectory() as tmp:
            with mock.patch.object(pl, "ROOT", Path(tmp)):
                problems = pl.check_plugin(catalog()["plugins"][0])
            self.assertEqual(len(problems), 1)
            self.assertIn("missing directory", problems[0])


class HookTrustMigration(unittest.TestCase):
    CONFIG = """model = "gpt-5.6-sol"

[hooks.state]

[hooks.state."obsidian-memory@old:codex/hooks.json:session_start:0:0"]
trusted_hash = "sha256:aaa"

[hooks.state."obsidian-memory@old:codex/hooks.json:stop:0:0"]
trusted_hash = "sha256:bbb"
"""

    def test_hashes_carry_across_a_rename(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(self.CONFIG, encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config):
                self.assertTrue(pl.migrate_codex_hook_trust("obsidian-memory@old", "obsidian-memory@new"))
            state = tomllib.loads(config.read_text())["hooks"]["state"]
            self.assertEqual(
                state["obsidian-memory@new:codex/hooks.json:session_start:0:0"]["trusted_hash"],
                "sha256:aaa",
            )
            self.assertIn("obsidian-memory@old:codex/hooks.json:stop:0:0", state, "old keys stay")

    def test_migration_is_idempotent(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(self.CONFIG, encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config):
                pl.migrate_codex_hook_trust("obsidian-memory@old", "obsidian-memory@new")
                first = config.read_text()
                self.assertFalse(pl.migrate_codex_hook_trust("obsidian-memory@old", "obsidian-memory@new"))
            self.assertEqual(config.read_text(), first)

    def test_nothing_to_carry_leaves_the_file_untouched(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('model = "x"\n', encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config):
                self.assertFalse(pl.migrate_codex_hook_trust("a@old", "a@new"))
            self.assertEqual(config.read_text(), 'model = "x"\n')

    def test_a_missing_config_is_not_an_error(self) -> None:
        with TemporaryDirectory() as tmp:
            with mock.patch.object(pl, "CODEX_CONFIG", Path(tmp) / "absent.toml"):
                self.assertFalse(pl.migrate_codex_hook_trust("a@old", "a@new"))

    def test_invalid_toml_is_refused_rather_than_rewritten(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text("this is [not valid", encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config):
                with self.assertRaisesRegex(pl.Problem, "not valid TOML"):
                    pl.migrate_codex_hook_trust("a@old", "a@new")
            self.assertEqual(config.read_text(), "this is [not valid")


class HookFileRelocation(unittest.TestCase):
    PID = "obsidian-memory@ai-workspace"
    CONFIG = f"""model = "gpt-5.6-sol"

[hooks.state."{PID}:hooks/hooks.json:session_start:0:0"]
trusted_hash = "sha256:aaa"
trusted_content_hash = "sha256:content"

[hooks.state."{PID}:hooks/hooks.json:stop:0:0"]
trusted_hash = "sha256:bbb"
trusted_content_hash = "sha256:content"

[hooks.state."other@ai-workspace:hooks/hooks.json:stop:0:0"]
trusted_hash = "sha256:zzz"
"""

    def relocate(self, text: str) -> tuple[bool, dict]:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(text, encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config), redirect_stdout(io.StringIO()):
                carried = pl.relocate_codex_hook_trust(self.PID)
            return carried, tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]

    def test_trusted_hashes_move_to_the_codex_hooks_keys_without_the_content_hash(self) -> None:
        carried, state = self.relocate(self.CONFIG)
        self.assertTrue(carried)
        self.assertEqual(state[f"{self.PID}:codex/hooks.json:session_start:0:0"], {"trusted_hash": "sha256:aaa"})
        self.assertEqual(state[f"{self.PID}:codex/hooks.json:stop:0:0"], {"trusted_hash": "sha256:bbb"})
        self.assertIn(f"{self.PID}:hooks/hooks.json:stop:0:0", state, "old keys stay")

    def test_other_plugins_keep_their_keys(self) -> None:
        _, state = self.relocate(self.CONFIG)
        self.assertNotIn("other@ai-workspace:codex/hooks.json:stop:0:0", state)

    def test_an_existing_new_key_is_never_overwritten_and_nothing_is_rewritten(self) -> None:
        done = self.CONFIG + (
            f'\n[hooks.state."{self.PID}:codex/hooks.json:session_start:0:0"]\ntrusted_hash = "sha256:kept"\n'
            f'\n[hooks.state."{self.PID}:codex/hooks.json:stop:0:0"]\ntrusted_hash = "sha256:kept"\n'
        )
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(done, encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config):
                self.assertFalse(pl.relocate_codex_hook_trust(self.PID))
            self.assertEqual(config.read_text(encoding="utf-8"), done)
            self.assertEqual(list(Path(tmp).glob("*.bak-*")), [])

    def test_relocation_backs_up_the_config_first(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(self.CONFIG, encoding="utf-8")
            with mock.patch.object(pl, "CODEX_CONFIG", config), redirect_stdout(io.StringIO()):
                pl.relocate_codex_hook_trust(self.PID)
            (backup,) = Path(tmp).glob("*.bak-*")
            self.assertEqual(backup.read_text(encoding="utf-8"), self.CONFIG)

    def test_install_relocates_trust_for_a_plugin_declaring_codex_hooks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "demo"
            (directory / "codex").mkdir(parents=True)
            (directory / "codex" / "hooks.json").write_text('{"hooks": {}}')
            config = root / "config.toml"
            config.write_text(self.CONFIG.replace(self.PID, "demo@ai-workspace"), encoding="utf-8")
            with (
                mock.patch.object(pl, "CODEX_CONFIG", config),
                mock.patch.object(pl, "plugin_dir", return_value=directory),
                mock.patch.object(pl, "MEMORY_CONFIG", root / "missing.json"),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                mock.patch.object(pl, "cmd_status", return_value=0),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(pl.cmd_install(argparse.Namespace(scope="user", force=False)), 0)
            state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
            self.assertIn("demo@ai-workspace:codex/hooks.json:stop:0:0", state)

    def test_install_leaves_trust_alone_for_a_plugin_without_codex_hooks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            config.write_text(self.CONFIG.replace(self.PID, "demo@ai-workspace"), encoding="utf-8")
            with (
                mock.patch.object(pl, "CODEX_CONFIG", config),
                mock.patch.object(pl, "plugin_dir", return_value=root / "demo"),
                mock.patch.object(pl, "MEMORY_CONFIG", root / "missing.json"),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                mock.patch.object(pl, "cmd_status", return_value=0),
                redirect_stdout(io.StringIO()),
            ):
                pl.cmd_install(argparse.Namespace(scope="user", force=False))
            self.assertNotIn("codex/hooks.json", config.read_text(encoding="utf-8"))


class CodexHooksQuery(unittest.TestCase):
    def fake_codex(self, directory: Path, body: str) -> None:
        script = directory / "codex"
        script.write_text(f"#!{sys.executable}\nimport json, sys, time\n{body}\n", encoding="utf-8")
        script.chmod(0o755)

    def query(self, body: str, timeout: float = 5.0):
        with TemporaryDirectory() as tmp:
            self.fake_codex(Path(tmp), body)
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                return pl.codex_hooks_list(timeout)

    ANSWER = (
        "for line in sys.stdin:\n"
        "    message = json.loads(line)\n"
        "    if message.get('id') == 1:\n"
        "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
        "    if message.get('id') == 2:\n"
        "        hooks = [{'key': 'k', 'pluginId': 'p', 'trustStatus': 'trusted'}]\n"
        "        print(json.dumps({'id': 2, 'result': {'data': [{'hooks': hooks}]}}), flush=True)\n"
        "        time.sleep(30)\n"
    )

    def test_the_hooks_list_answer_is_flattened_even_if_the_server_keeps_running(self) -> None:
        self.assertEqual(
            self.query(self.ANSWER),
            [{"key": "k", "pluginId": "p", "trustStatus": "trusted"}],
        )

    def test_a_server_that_never_answers_times_out_as_unknown(self) -> None:
        self.assertIsNone(self.query("time.sleep(30)", timeout=0.5))

    def test_a_server_that_exits_without_answering_is_unknown(self) -> None:
        self.assertIsNone(self.query("sys.exit(1)"))

    def test_a_missing_binary_is_unknown(self) -> None:
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            self.assertIsNone(pl.codex_hooks_list(1.0))


class StatusParsing(unittest.TestCase):
    """`status` must judge each plugin from its own line, never the whole output."""

    LISTING = (
        "Marketplace `ai-workspace`\n"
        "/bounded/marketplace.json\n\n"
        f"{'PLUGIN':<36}{'STATUS':<20}{'VERSION':<10}PATH\n"
        f"{'obsidian-memory@ai-workspace':<36}{'installed, enabled':<20}"
        f"{'0.1.0':<10}/bounded/plugin\n"
    )

    SOURCE_LISTING = (
        "Marketplace `ai-workspace`\n"
        "/bounded/marketplace.json\n\n"
        f"{'PLUGIN':<36}{'STATUS':<20}{'VERSION':<10}SOURCE\n"
        f"{'obsidian-memory@ai-workspace':<36}{'installed, enabled':<20}"
        f"{'0.1.0':<10}/bounded/plugin\n"
    )

    def test_reads_a_source_column_as_well_as_path(self) -> None:
        states = pl.codex_plugin_states(self.SOURCE_LISTING, "ai-workspace")
        self.assertEqual(
            states.get("obsidian-memory@ai-workspace"),
            {
                "installed": True,
                "enabled": True,
                "version": "0.1.0",
                "path": "/bounded/plugin",
            },
        )

    def state_for(self, pid: str, listing: str) -> str:
        state = "-"
        for line in listing.splitlines():
            if line.startswith(pid):
                state = "installed" if "installed" in line else "not installed"
                if "enabled" in line:
                    state += ", enabled"
        return state

    def test_a_listed_plugin_reads_installed(self) -> None:
        self.assertEqual(
            self.state_for("obsidian-memory@ai-workspace", self.LISTING), "installed, enabled"
        )

    def test_an_absent_plugin_reads_dash_even_when_another_is_installed(self) -> None:
        self.assertEqual(self.state_for("absent-plugin@ai-workspace", self.LISTING), "-")

    def test_the_real_status_command_agrees(self) -> None:
        """Guards the production parser against whole-output substring matches."""
        states = pl.codex_plugin_states(self.LISTING, "ai-workspace")
        self.assertTrue(states["obsidian-memory@ai-workspace"]["installed"])
        self.assertTrue(states["obsidian-memory@ai-workspace"]["enabled"])
        self.assertNotIn("absent-plugin@ai-workspace", states)


class MarketplaceReconnection(unittest.TestCase):
    """Force install must source local plugins from the executing checkout."""

    OLD_ROOT = "/tmp/old-checkout"
    CODEX_OTHER_ROOT = "/tmp/codex-curated"
    CLAUDE_OTHER_ROOT = "/tmp/claude-official"

    def exercise_install(self, *, force: bool, payload: dict | None = None):
        state = {
            "codex_root": self.OLD_ROOT,
            "claude_root": self.OLD_ROOT,
        }
        codex_commands = []
        claude_commands = []

        def completed(stdout=""):
            return mock.Mock(returncode=0, stdout=stdout, stderr="")

        def run(command, allow_failure=False, quiet=False, env=None, input=None):
            if command[0] == "codex":
                codex_commands.append(list(command))
            elif command[0] == "claude":
                claude_commands.append(list(command))

            if command == ["codex", "plugin", "marketplace", "list"]:
                rows = [
                    "MARKETPLACE     ROOT",
                    f"openai-curated  {self.CODEX_OTHER_ROOT}",
                ]
                if state["codex_root"]:
                    rows.append(f"ai-workspace    {state['codex_root']}")
                return completed("\n".join(rows) + "\n")
            if command[:4] == ["codex", "plugin", "marketplace", "remove"]:
                state["codex_root"] = ""
            elif command[:4] == ["codex", "plugin", "marketplace", "add"]:
                if state["codex_root"]:
                    raise AssertionError("Codex marketplace add requires prior removal")
                state["codex_root"] = command[4]
            elif command == ["claude", "plugin", "marketplace", "list", "--json"]:
                entries = [
                    {
                        "name": "claude-plugins-official",
                        "source": "github",
                        "installLocation": self.CLAUDE_OTHER_ROOT,
                    }
                ]
                if state["claude_root"]:
                    entries.append(
                        {
                            "name": "ai-workspace",
                            "source": "directory",
                            "installLocation": state["claude_root"],
                        }
                    )
                return completed(json.dumps(entries))
            elif command[:4] == ["claude", "plugin", "marketplace", "remove"]:
                state["claude_root"] = ""
            elif command[:4] == ["claude", "plugin", "marketplace", "add"]:
                if state["claude_root"]:
                    raise AssertionError("Claude marketplace add requires prior removal")
                state["claude_root"] = command[4]
            return completed()

        args = argparse.Namespace(scope="user", force=force)
        with TemporaryDirectory() as tmp:
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", Path(tmp) / "missing.json"),
                mock.patch.object(pl, "load_catalog", return_value=payload or catalog()),
                mock.patch.object(pl.shutil, "which", return_value="/usr/bin/tool"),
                mock.patch.object(pl, "run", side_effect=run),
                mock.patch.object(pl, "cmd_status", return_value=0),
            ):
                self.assertEqual(pl.cmd_install(args), 0)

        return state, codex_commands, claude_commands

    def test_install_sends_a_skipped_plugin_to_codex_only(self) -> None:
        payload = catalog()
        skipped = dict(payload["plugins"][0], name="codexonly", source="./project/plugins/codexonly")
        skipped["claude_delivery"] = "none"
        payload["plugins"].append(skipped)
        _, codex_commands, claude_commands = self.exercise_install(force=False, payload=payload)
        self.assertIn(["codex", "plugin", "add", "codexonly@ai-workspace", "--json"], codex_commands)
        self.assertIn(["claude", "plugin", "install", "demo@ai-workspace", "--scope", "user"], claude_commands)
        self.assertFalse(any("codexonly@ai-workspace" in command for command in claude_commands), claude_commands)

    def test_install_removes_a_claude_only_plugin_from_codex(self) -> None:
        payload = catalog()
        payload["plugins"][0]["codex_delivery"] = "none"
        _, codex_commands, claude_commands = self.exercise_install(force=False, payload=payload)
        self.assertIn(["codex", "plugin", "remove", "demo@ai-workspace"], codex_commands)
        self.assertNotIn(["codex", "plugin", "add", "demo@ai-workspace", "--json"], codex_commands)
        self.assertIn(["claude", "plugin", "install", "demo@ai-workspace", "--scope", "user"], claude_commands)

    def test_force_install_orders_codex_reconnection_before_plugin_refresh(self) -> None:
        state, commands, _ = self.exercise_install(force=True)

        self.assertEqual(state["codex_root"], str(pl.ROOT))
        self.assertEqual(
            commands,
            [
                ["codex", "plugin", "marketplace", "list"],
                ["codex", "plugin", "marketplace", "list"],
                ["codex", "plugin", "marketplace", "remove", "ai-workspace"],
                ["codex", "plugin", "marketplace", "list"],
                ["codex", "plugin", "marketplace", "add", str(pl.ROOT), "--json"],
                ["codex", "plugin", "remove", "demo@ai-workspace"],
                ["codex", "plugin", "add", "demo@ai-workspace", "--json"],
            ],
        )

    def test_force_install_orders_claude_reconnection_before_plugin_refresh(self) -> None:
        state, _, commands = self.exercise_install(force=True)

        self.assertEqual(state["claude_root"], str(pl.ROOT))
        self.assertEqual(
            commands,
            [
                ["claude", "plugin", "marketplace", "list", "--json"],
                [
                    "claude",
                    "plugin",
                    "marketplace",
                    "remove",
                    "ai-workspace",
                    "--scope",
                    "user",
                ],
                ["claude", "plugin", "marketplace", "list", "--json"],
                [
                    "claude",
                    "plugin",
                    "marketplace",
                    "add",
                    str(pl.ROOT),
                    "--scope",
                    "user",
                ],
                [
                    "claude",
                    "plugin",
                    "uninstall",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                    "--yes",
                    "--keep-data",
                ],
                [
                    "claude",
                    "plugin",
                    "install",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                ],
                [
                    "claude",
                    "plugin",
                    "update",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                ],
                [
                    "claude",
                    "plugin",
                    "enable",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                ],
            ],
        )

    def test_non_force_install_preserves_stale_roots_and_update_flow(self) -> None:
        state, codex_commands, claude_commands = self.exercise_install(force=False)

        self.assertEqual(
            state,
            {"codex_root": self.OLD_ROOT, "claude_root": self.OLD_ROOT},
        )
        self.assertEqual(
            codex_commands,
            [
                ["codex", "plugin", "marketplace", "list"],
                ["codex", "plugin", "marketplace", "list"],
                ["codex", "plugin", "add", "demo@ai-workspace", "--json"],
            ],
        )
        self.assertEqual(
            claude_commands,
            [
                ["claude", "plugin", "marketplace", "list", "--json"],
                ["claude", "plugin", "marketplace", "update", "ai-workspace"],
                [
                    "claude",
                    "plugin",
                    "install",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                ],
                [
                    "claude",
                    "plugin",
                    "update",
                    "demo@ai-workspace",
                    "--scope",
                    "user",
                ],
            ],
        )


NO_HOOKS = object()


class WorkspaceProductPostcondition(unittest.TestCase):
    """Status is the fresh two-product authority after every install attempt."""

    def exercise(
        self,
        *,
        install: bool = False,
        failure: str | None = None,
        delivery: str | None = None,
        duplicate_link: bool = False,
        hooks_listing=NO_HOOKS,
        **overrides,
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            source = workspace / "project" / "plugins" / "demo"
            home = root / "home"
            codex_live = home / ".codex" / "plugins" / "cache" / "ai-workspace" / "demo" / "1.0.0"
            claude_live = root / "claude-live" / "demo"
            for directory in (source, codex_live, claude_live):
                directory.mkdir(parents=True)
            payload = catalog()
            if delivery is not None:
                skipped = delivery.startswith("skipped")
                payload["plugins"][0]["claude_delivery"] = "none" if skipped else "claude-core"
                (source / "skills" / "demo").mkdir(parents=True)
                links = home / ".claude" / "skills"
                links.mkdir(parents=True)
                if delivery in ("linked", "skipped-linked"):
                    (links / "demo").symlink_to(source / "skills" / "demo")
                elif delivery == "stale":
                    (root / "elsewhere").mkdir()
                    (links / "demo").symlink_to(root / "elsewhere")
            if duplicate_link:
                (source / "skills" / "demo").mkdir(parents=True)
                (home / ".claude" / "skills").mkdir(parents=True)
                (home / ".claude" / "skills" / "demo").symlink_to(source / "skills" / "demo")
            if hooks_listing is not NO_HOOKS:
                for directory in (source, codex_live, claude_live):
                    (directory / "codex").mkdir()
                    (directory / "codex" / "hooks.json").write_text(
                        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command"}, {"type": "command"}]}]}}),
                        encoding="utf-8",
                    )
            source.joinpath("plugin.txt").write_text("SOURCE-BYTES\n", encoding="utf-8")
            codex_live.joinpath("plugin.txt").write_text("SOURCE-BYTES\n", encoding="utf-8")
            claude_live.joinpath("plugin.txt").write_text("SOURCE-BYTES\n", encoding="utf-8")
            state = {
                "codex_cli": True,
                "claude_cli": True,
                "codex_root": str(workspace),
                "claude_root": str(workspace),
                "codex_installed": True,
                "claude_installed": True,
                "codex_enabled": True,
                "claude_enabled": True,
                "codex_live": str(codex_live),
                "claude_live": str(claude_live),
                **overrides,
            }
            if not state.pop("codex_bytes", True):
                codex_live.joinpath("plugin.txt").write_text(
                    "PRIVATE-CODEX-LIVE-BODY\n", encoding="utf-8"
                )
            if not state.pop("claude_bytes", True):
                claude_live.joinpath("plugin.txt").write_text(
                    "PRIVATE-CLAUDE-LIVE-BODY\n", encoding="utf-8"
                )

            def completed(stdout="", returncode=0):
                return mock.Mock(returncode=returncode, stdout=stdout, stderr="")

            def codex_marketplaces() -> str:
                rows = ["MARKETPLACE     ROOT", "openai-curated  /bounded/curated"]
                if state["codex_root"]:
                    rows.append(f"ai-workspace    {state['codex_root']}")
                return "\n".join(rows) + "\n"

            def codex_plugins() -> str:
                lines = [
                    "Marketplace `ai-workspace`",
                    f"{workspace}/.agents/plugins/marketplace.json",
                    "",
                    f"{'PLUGIN':<28}{'STATUS':<20}{'VERSION':<10}PATH",
                ]
                if state["codex_installed"]:
                    status = (
                        "installed, enabled"
                        if state["codex_enabled"]
                        else "installed"
                    )
                    lines.append(
                        f"{'demo@ai-workspace':<28}{status:<20}{'1.0.0':<10}"
                        f"{source}"
                    )
                return "\n".join(lines) + "\n"

            def claude_marketplaces() -> str:
                entries = []
                if state["claude_root"]:
                    entries.append(
                        {
                            "name": "ai-workspace",
                            "source": "directory",
                            "path": state["claude_root"],
                            "installLocation": state["claude_root"],
                        }
                    )
                return json.dumps(entries)

            def claude_plugins() -> str:
                entries = []
                if state["claude_installed"]:
                    entries.append(
                        {
                            "id": "demo@ai-workspace",
                            "version": "1.0.0",
                            "scope": "user",
                            "enabled": state["claude_enabled"],
                            "installPath": state["claude_live"],
                            "installedAt": "2026-08-27T00:00:00.000Z",
                            "lastUpdated": "2026-08-27T00:00:00.000Z",
                        }
                    )
                return json.dumps(entries)

            def write_legacy_claude_state() -> None:
                plugin_root = home / ".claude" / "plugins"
                plugin_root.mkdir(parents=True, exist_ok=True)
                records = {}
                if state["claude_installed"]:
                    records["demo@ai-workspace"] = [
                        {
                            "scope": "user",
                            "version": "1.0.0",
                            "installPath": state["claude_live"],
                        }
                    ]
                (plugin_root / "installed_plugins.json").write_text(
                    json.dumps({"plugins": records}), encoding="utf-8"
                )
                (home / ".claude" / "settings.json").write_text(
                    json.dumps(
                        {
                            "enabledPlugins": {
                                "demo@ai-workspace": state["claude_enabled"]
                            }
                        }
                    ),
                    encoding="utf-8",
                )

            def run(command, allow_failure=False, quiet=False, env=None, input=None):
                _ = allow_failure, quiet, env, input
                if command == ["codex", "plugin", "marketplace", "list"]:
                    return completed(codex_marketplaces())
                if command == ["codex", "plugin", "list"]:
                    return completed(codex_plugins())
                if command == ["claude", "plugin", "marketplace", "list", "--json"]:
                    return completed(claude_marketplaces())
                if command == ["claude", "plugin", "list", "--json"]:
                    return completed(claude_plugins())

                operation = None
                if command[:4] == ["codex", "plugin", "marketplace", "remove"]:
                    operation = "remove"
                    if failure != operation:
                        state["codex_root"] = ""
                elif command[:4] == ["codex", "plugin", "marketplace", "add"]:
                    if state["codex_root"]:
                        return completed(returncode=1)
                    state["codex_root"] = command[4]
                elif command[:3] == ["codex", "plugin", "remove"]:
                    state["codex_installed"] = False
                    state["codex_enabled"] = False
                elif command[:3] == ["codex", "plugin", "add"]:
                    operation = "add"
                    if failure != operation:
                        state["codex_installed"] = True
                        state["codex_enabled"] = True
                elif command[:4] == ["claude", "plugin", "marketplace", "remove"]:
                    state["claude_root"] = ""
                elif command[:4] == ["claude", "plugin", "marketplace", "add"]:
                    state["claude_root"] = command[4]
                elif command[:3] == ["claude", "plugin", "uninstall"]:
                    state["claude_installed"] = False
                    state["claude_enabled"] = False
                elif command[:3] == ["claude", "plugin", "install"]:
                    operation = "install"
                    if failure != operation:
                        state["claude_installed"] = True
                        state["claude_enabled"] = True
                elif command[:3] == ["claude", "plugin", "enable"]:
                    if state["claude_installed"]:
                        state["claude_enabled"] = True
                write_legacy_claude_state()
                return completed(returncode=1 if operation == failure else 0)

            write_legacy_claude_state()

            def which(name):
                return f"/usr/bin/{name}" if state.get(f"{name}_cli") else None

            output = io.StringIO()
            args = argparse.Namespace(scope="user", force=True if install else False)
            with (
                mock.patch.object(pl, "ROOT", workspace),
                mock.patch.object(pl, "MEMORY_CONFIG", root / "missing-config.json"),
                mock.patch.object(pl, "load_catalog", return_value=payload),
                mock.patch.object(pl.shutil, "which", side_effect=which),
                mock.patch.object(pl, "run", side_effect=run),
                mock.patch.object(
                    pl,
                    "codex_hooks_list",
                    side_effect=AssertionError("queried") if hooks_listing is NO_HOOKS else None,
                    return_value=None if hooks_listing is NO_HOOKS else hooks_listing,
                ),
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.object(
                    pl,
                    "memory_guidance_status",
                    return_value={"configured": False, "ok": True},
                ),
                redirect_stdout(output),
            ):
                rc = pl.cmd_install(args) if install else pl.cmd_status(args)
            return rc, output.getvalue(), workspace, codex_live, claude_live

    def test_status_requires_complete_current_byte_equal_state_for_both_products(
        self,
    ) -> None:
        healthy_rc, healthy_output, workspace, codex_live, claude_live = self.exercise()
        self.assertEqual(healthy_rc, 0)
        cases = (
            ("codex CLI", {"codex_cli": False}),
            ("claude CLI", {"claude_cli": False}),
            ("codex marketplace", {"codex_root": ""}),
            ("claude marketplace", {"claude_root": ""}),
            ("codex stale root", {"codex_root": "/bounded/old"}),
            ("claude stale root", {"claude_root": "/bounded/old"}),
            ("codex plugin", {"codex_installed": False}),
            ("claude plugin", {"claude_installed": False}),
            ("codex disabled", {"codex_enabled": False}),
            ("claude disabled", {"claude_enabled": False}),
            ("codex bytes", {"codex_bytes": False}),
            ("claude bytes", {"claude_bytes": False}),
        )
        outputs = [healthy_output]
        for label, overrides in cases:
            with self.subTest(label=label):
                rc, output, *_ = self.exercise(**overrides)
                self.assertEqual(rc, 1)
                outputs.append(output)
        encoded = "".join(outputs)
        for secret in (
            str(workspace),
            str(codex_live),
            str(claude_live),
            "PRIVATE-CODEX-LIVE-BODY",
            "PRIVATE-CLAUDE-LIVE-BODY",
        ):
            self.assertNotIn(secret, encoded)

    def test_claude_core_delivery_needs_no_claude_marketplace(self) -> None:
        rc, output, *_ = self.exercise(delivery="linked", claude_root="", claude_installed=False)
        self.assertEqual(rc, 0, output)
        self.assertIn("marketplace not needed", output)
        self.assertRegex(output, r"demo\s+1\.0\.0\s+ok\s+claude-core")

    def test_claude_core_delivery_reports_unlinked_and_stale_skills(self) -> None:
        for label, delivery in (("unlinked", "none"), ("stale", "stale")):
            with self.subTest(label=label):
                rc, output, *_ = self.exercise(delivery=delivery, claude_root="")
                self.assertEqual(rc, 1, output)
                self.assertIn("UNLINKED", output)

    def test_skipped_delivery_keeps_the_plugin_out_of_claude(self) -> None:
        rc, output, *_ = self.exercise(delivery="skipped", claude_root="", claude_installed=False)
        self.assertEqual(rc, 0, output)
        self.assertIn("marketplace not needed", output)
        self.assertRegex(output, r"demo\s+1\.0\.0\s+ok\s+skipped")

    def test_skipped_delivery_reports_a_leftover_claude_link(self) -> None:
        rc, output, *_ = self.exercise(delivery="skipped-linked", claude_root="", claude_installed=False)
        self.assertEqual(rc, 1, output)
        self.assertRegex(output, r"demo\s+1\.0\.0\s+ok\s+LINKED")

    def test_install_never_sends_a_skipped_plugin_to_claude(self) -> None:
        rc, output, *_ = self.exercise(install=True, delivery="skipped", claude_root="", claude_installed=False)
        self.assertEqual(rc, 0, output)
        self.assertIn("delivered by claude-core or skipped — no marketplace needed", output)
        self.assertRegex(output, r"demo\s+1\.0\.0\s+ok\s+skipped")

    def test_install_skips_claude_for_claude_core_delivered_plugins(self) -> None:
        rc, output, *_ = self.exercise(install=True, delivery="linked", claude_root="")
        self.assertEqual(rc, 0, output)
        self.assertIn("delivered by claude-core", output)

    def test_a_marketplace_plugin_whose_skill_is_also_linked_is_a_duplicate(self) -> None:
        rc, output, *_ = self.exercise(duplicate_link=True)
        self.assertEqual(rc, 1, output)
        self.assertRegex(output, r"demo\s+1\.0\.0\s+ok\s+DUPLICATE")
        self.assertIn("duplicate delivery:", output)
        self.assertIn("demo@ai-workspace", output)

    def test_a_marketplace_plugin_without_a_linked_skill_is_not_a_duplicate(self) -> None:
        rc, output, *_ = self.exercise()
        self.assertEqual(rc, 0, output)
        self.assertNotIn("duplicate delivery", output)

    def hook(self, status: str, key: str = "demo@ai-workspace:codex/hooks.json:stop:0:0") -> dict:
        return {"pluginId": "demo@ai-workspace", "key": key, "trustStatus": status}

    def test_trusted_and_managed_codex_hooks_keep_status_healthy(self) -> None:
        rc, output, *_ = self.exercise(hooks_listing=[self.hook("trusted"), self.hook("managed", "k2")])
        self.assertEqual(rc, 0, output)
        self.assertIn("codex hooks: demo@ai-workspace 2 trusted", output)

    def test_an_untrusted_or_modified_codex_hook_fails_status_and_is_named(self) -> None:
        for trust in ("untrusted", "modified"):
            with self.subTest(trust=trust):
                rc, output, *_ = self.exercise(hooks_listing=[self.hook("trusted"), self.hook(trust, "demo@ai-workspace:codex/hooks.json:stop:0:1")])
                self.assertEqual(rc, 1, output)
                self.assertIn(f"demo@ai-workspace:codex/hooks.json:stop:0:1 {trust}", output)

    def test_codex_hooks_that_are_not_loaded_fail_status(self) -> None:
        for listing in ([], [self.hook("trusted")]):
            with self.subTest(loaded=len(listing)):
                rc, output, *_ = self.exercise(hooks_listing=listing)
                self.assertEqual(rc, 1, output)
                self.assertIn(f"{len(listing)} of 2 loaded", output)

    def test_hooks_of_other_plugins_are_ignored(self) -> None:
        stranger = {"pluginId": "other@ai-workspace", "key": "k", "trustStatus": "untrusted"}
        rc, output, *_ = self.exercise(hooks_listing=[self.hook("trusted"), self.hook("trusted", "k2"), stranger])
        self.assertEqual(rc, 0, output)

    def test_an_unavailable_hooks_query_is_reported_unknown_without_failing(self) -> None:
        rc, output, *_ = self.exercise(hooks_listing=None)
        self.assertEqual(rc, 0, output)
        self.assertIn("codex hooks: unknown", output)

    def test_status_skips_the_hooks_query_for_plugins_without_codex_hooks(self) -> None:
        rc, output, *_ = self.exercise()
        self.assertEqual(rc, 0, output)
        self.assertNotIn("codex hooks", output)

    def test_force_install_uses_real_final_status_after_tolerated_failures(self) -> None:
        cases = (
            ("remove", {"codex_root": "/bounded/old"}),
            ("add", {}),
            ("install", {}),
        )
        for failure, overrides in cases:
            with self.subTest(failure=failure):
                rc, output, workspace, codex_live, claude_live = self.exercise(
                    install=True,
                    failure=failure,
                    **overrides,
                )
                self.assertEqual(rc, 1)
                for secret in (str(workspace), str(codex_live), str(claude_live)):
                    self.assertNotIn(secret, output)


class WorkspaceGuidanceParity(unittest.TestCase):
    def args(self) -> argparse.Namespace:
        return argparse.Namespace(scope="user", force=False)

    def test_install_repairs_memory_guidance_when_configured(self) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"vault": "/private/vault"}\n', encoding="utf-8")
            completed = mock.Mock(returncode=0, stdout="", stderr="")
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", config),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                mock.patch.object(pl, "cmd_status", return_value=0),
                mock.patch.object(pl, "run", return_value=completed) as run,
            ):
                self.assertEqual(pl.cmd_install(self.args()), 0)
            run.assert_called_once_with(
                [
                    sys.executable,
                    str(pl.MEMORY_INSTALLER),
                    "--reuse-config",
                    "--skip-product-install",
                    "--skip-upstream-skill-link",
                    "--keep-legacy-hooks",
                ]
            )

    def test_install_skips_memory_guidance_repair_without_config(self) -> None:
        with TemporaryDirectory() as tmp:
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", Path(tmp) / "missing.json"),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                mock.patch.object(pl, "cmd_status", return_value=0),
                mock.patch.object(pl, "run") as run,
            ):
                self.assertEqual(pl.cmd_install(self.args()), 0)
            run.assert_not_called()

    def test_status_fails_when_configured_guidance_is_unhealthy(self) -> None:
        output = io.StringIO()
        with (
            mock.patch.object(pl, "load_catalog", return_value=catalog()),
            mock.patch.object(pl.shutil, "which", return_value=None),
            mock.patch.object(
                pl,
                "memory_guidance_status",
                return_value={
                    "configured": True,
                    "ok": False,
                    "claude": "stale",
                    "codex": "malformed",
                },
            ),
            redirect_stdout(output),
        ):
            self.assertEqual(pl.cmd_status(self.args()), 1)
        self.assertIn("guidance:", output.getvalue())
        self.assertIn("Claude stale", output.getvalue())
        self.assertIn("Codex malformed", output.getvalue())

    def test_status_reports_not_configured_but_fails_when_required_clis_are_missing(
        self,
    ) -> None:
        output = io.StringIO()
        with TemporaryDirectory() as tmp:
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", Path(tmp) / "missing.json"),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                redirect_stdout(output),
            ):
                self.assertEqual(pl.cmd_status(self.args()), 1)
        self.assertIn("guidance: not configured", output.getvalue())
        self.assertEqual(output.getvalue().count("CLI MISSING"), 4)

    def test_status_fails_closed_on_malformed_project_status_json(self) -> None:
        output = io.StringIO()
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"vault": "/private/vault"}\n', encoding="utf-8")
            completed = mock.Mock(returncode=0, stdout="not-json", stderr="")
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", config),
                mock.patch.object(pl, "load_catalog", return_value=catalog()),
                mock.patch.object(pl.shutil, "which", return_value=None),
                mock.patch.object(pl, "run", return_value=completed),
                redirect_stdout(output),
            ):
                self.assertEqual(pl.cmd_status(self.args()), 1)
        self.assertIn("guidance: invalid status", output.getvalue())

    def test_status_rejects_semantically_inconsistent_project_payloads(self) -> None:
        cases = (
            (
                {
                    "configured": True,
                    "ok": True,
                    "claude": "stale",
                    "codex": "current",
                },
                0,
            ),
            (
                {
                    "configured": True,
                    "ok": False,
                    "claude": "current",
                    "codex": "current",
                },
                1,
            ),
            (
                {
                    "configured": True,
                    "ok": True,
                    "claude": "current",
                    "codex": "malformed",
                },
                0,
            ),
            (
                {
                    "configured": False,
                    "ok": True,
                    "claude": "not-configured",
                    "codex": "not-configured",
                },
                0,
            ),
        )
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"vault": "/private/vault"}\n', encoding="utf-8")
            for payload, returncode in cases:
                with self.subTest(payload=payload):
                    with (
                        mock.patch.object(pl, "MEMORY_CONFIG", config),
                        mock.patch.object(
                            pl,
                            "run",
                            return_value=mock.Mock(
                                returncode=returncode,
                                stdout=json.dumps(payload),
                                stderr="",
                            ),
                        ),
                    ):
                        self.assertEqual(
                            pl.memory_guidance_status(),
                            {"configured": True, "ok": False, "error": "invalid-status"},
                        )

    def test_status_normalizes_valid_project_payload(self) -> None:
        payload = {
            "configured": True,
            "ok": False,
            "claude": "stale",
            "codex": "current",
            "vault": "/private/secret-vault",
            "policy": "private policy body",
        }
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"vault": "/private/vault"}\n', encoding="utf-8")
            with (
                mock.patch.object(pl, "MEMORY_CONFIG", config),
                mock.patch.object(
                    pl,
                    "run",
                    return_value=mock.Mock(
                        returncode=1,
                        stdout=json.dumps(payload),
                        stderr="",
                    ),
                ),
            ):
                self.assertEqual(
                    pl.memory_guidance_status(),
                    {
                        "configured": True,
                        "ok": False,
                        "claude": "stale",
                        "codex": "current",
                    },
                )


class WikiRelease(unittest.TestCase):
    """The wiki release flow must target the workspace marketplace, not wiki/."""

    def source(self) -> str:
        return (ROOT / "wiki" / "scripts" / "update.py").read_text(encoding="utf-8")

    def test_claude_validate_points_at_the_workspace(self) -> None:
        self.assertIn('run(["claude", "plugin", "validate", str(WORKSPACE)])', self.source())

    def test_a_version_bump_re_renders_the_manifests(self) -> None:
        self.assertIn('str(WORKSPACE_INSTALLER), "sync"', self.source())

    def test_reinstall_goes_through_the_workspace_installer(self) -> None:
        self.assertIn('str(WORKSPACE_INSTALLER), "install"', self.source())

    def test_the_marketplace_name_matches_the_catalog(self) -> None:
        live = pl.marketplace_name(pl.load_catalog())
        for script in ("install.py", "update.py"):
            text = (ROOT / "wiki" / "scripts" / script).read_text(encoding="utf-8")
            self.assertIn(f'MARKETPLACE = "{live}"', text, script)


class LiveCatalog(unittest.TestCase):
    def test_chatgpt_consult_is_catalogued_and_runs_its_package_gate(self) -> None:
        live = pl.load_catalog()
        entry = next(item for item in live["plugins"] if item["name"] == "chatgpt-consult")
        self.assertEqual(entry["source"], "./chatgpt-consult/plugins/chatgpt-consult")
        self.assertIn(("chatgpt-consult", ["bun", "run", "check"]), pl.PROJECT_CHECKS)

    def test_every_catalogued_plugin_exists_and_validates(self) -> None:
        live = pl.load_catalog()
        self.assertGreaterEqual(len(live["plugins"]), 2)
        for entry in live["plugins"]:
            self.assertEqual(pl.check_plugin(entry), [], entry["name"])

    def test_renames_point_at_this_marketplace(self) -> None:
        live = pl.load_catalog()
        for old, new in (live.get("renames") or {}).items():
            self.assertEqual(new, pl.marketplace_name(live), f"{old} renames to something else")


class ClaudeProfiles(unittest.TestCase):
    """The default Claude profile plus the extra ones a plugin declares under claude.profiles."""

    def with_profiles(self, profiles) -> dict:
        payload = catalog()
        payload["plugins"][0]["claude"] = {"profiles": profiles}
        return payload

    def load(self, payload: dict) -> dict:
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "plugins.json").write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(pl, "CATALOG", Path(tmp) / "plugins.json"):
                return pl.load_catalog()

    def test_profiles_are_validated(self) -> None:
        self.assertIn(Path("/p"), pl.claude_profiles(self.load(self.with_profiles({"/p": {"activation": "manual"}}))))
        for bad in ([], {"": {}}, {"/p": []}, {"/p": {"activation": 1}}):
            with self.subTest(bad=bad), self.assertRaisesRegex(pl.Problem, "claude.profiles"):
                self.load(self.with_profiles(bad))
        delivered = self.with_profiles({"/p": {}})
        delivered["plugins"][0]["claude_delivery"] = "claude-core"
        with self.assertRaisesRegex(pl.Problem, "claude.profiles"):
            self.load(delivered)

    def test_profiles_never_reach_a_generated_manifest(self) -> None:
        entry = self.with_profiles({"/p": {"activation": "manual"}})["plugins"][0]
        entry["claude"]["userConfig"] = {"activation": {"type": "string"}}
        for payload in pl.render_plugin_manifests(catalog(), entry).values():
            self.assertNotIn("profiles", payload)
        claude = next(p for path, p in pl.render_plugin_manifests(catalog(), entry).items() if ".claude-plugin" in str(path))
        self.assertIn("activation", claude["userConfig"])

    def test_the_catalog_declares_activation_and_the_personal_profile(self) -> None:
        live = pl.load_catalog()
        entry = next(e for e in live["plugins"] if e["name"] == "obsidian-memory")
        self.assertEqual(entry["claude"]["userConfig"]["activation"]["options"], ["always", "manual"])
        self.assertEqual(entry["claude"]["profiles"], {"~/.claude-personal": {"activation": "manual"}})
        self.assertEqual(list(pl.claude_profiles(live)), [Path("~/.claude-personal").expanduser()])

    def test_claude_runs_with_the_profile_environment(self) -> None:
        with (
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/leaked"}),
            mock.patch.object(pl, "run") as run,
        ):
            pl.claude_run(None, ["claude", "x"])
            pl.claude_run(Path("/p"), ["claude", "y"], input="{}")
        self.assertNotIn("CLAUDE_CONFIG_DIR", run.call_args_list[0].kwargs["env"])
        self.assertEqual(run.call_args_list[1].kwargs["env"]["CLAUDE_CONFIG_DIR"], "/p")
        self.assertEqual(run.call_args_list[1].kwargs["input"], "{}")

    def exercise(self, *, profile_exists: bool, command: str, configure_rc: int = 0, stored: str = "manual"):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / ".claude-personal"
            if profile_exists:
                profile.mkdir()
            payload = self.with_profiles({str(profile): {"activation": "manual"}})
            commands = []

            def run(argv, allow_failure=False, quiet=False, env=None, input=None):
                commands.append((list(argv), env.get("CLAUDE_CONFIG_DIR") if env else "no-env", input))
                if argv[2:] == ["configure", "demo@ai-workspace", "--json"]:
                    shown = {"inputs": {"activation": stored}, "configured": ["activation"]}
                    return mock.Mock(returncode=0, stdout=json.dumps(shown), stderr="")
                if argv[2] == "configure":
                    return mock.Mock(returncode=configure_rc, stdout="", stderr="Failed to save configuration")
                return mock.Mock(returncode=0, stdout="[]", stderr="")

            output = io.StringIO()
            with (
                mock.patch.object(pl, "load_catalog", return_value=payload),
                mock.patch.object(pl.shutil, "which", return_value="/usr/bin/tool"),
                mock.patch.object(pl, "run", side_effect=run),
                mock.patch.object(Path, "home", return_value=Path(tmp) / "home"),
                redirect_stdout(output),
            ):
                if command == "install":
                    self.healthy = pl.install_claude(payload, argparse.Namespace(scope="user", force=False))
                else:
                    pl.cmd_uninstall(argparse.Namespace(scope="user"))
            return str(profile), commands, output.getvalue()

    def test_install_reaches_the_default_profile_then_the_declared_one_and_sets_its_options(self) -> None:
        profile, commands, _ = self.exercise(profile_exists=True, command="install")
        installs = [env for argv, env, _ in commands if argv[:3] == ["claude", "plugin", "install"]]
        self.assertEqual(installs, [None, profile])
        configure = [(argv, env, stdin) for argv, env, stdin in commands if argv[3:] == ["demo@ai-workspace", "--values-stdin"]]
        self.assertEqual(
            configure,
            [(["claude", "plugin", "configure", "demo@ai-workspace", "--values-stdin"], profile, '{"activation": "manual"}')],
        )

    def test_the_declared_profile_stores_its_options_with_the_install_and_confirms_them_last(self) -> None:
        profile, commands, _ = self.exercise(profile_exists=True, command="install")
        self.assertTrue(self.healthy)
        steps = [argv[2] for argv, env, _ in commands if env == profile]
        install = next(argv for argv, env, _ in commands if env == profile and argv[2] == "install")
        self.assertIn("--config=activation=manual", install)
        self.assertNotIn("--config=activation=manual", next(a for a, e, _ in commands if e is None and a[2] == "install"))
        self.assertLess(steps.index("install"), steps.index("configure"))
        self.assertEqual(steps[-2:], ["configure", "configure"])  # store, then read back
        self.assertNotIn("disable", steps)

    def test_options_that_cannot_be_stored_or_read_back_disable_the_plugin_and_fail_install(self) -> None:
        for kwargs in ({"configure_rc": 1}, {"stored": "always"}):
            with self.subTest(kwargs=kwargs):
                profile, commands, output = self.exercise(profile_exists=True, command="install", **kwargs)
                self.assertFalse(self.healthy)
                disables = [argv for argv, env, _ in commands if env == profile and argv[2] == "disable"]
                self.assertEqual(disables, [["claude", "plugin", "disable", "demo@ai-workspace", "--scope", "user"]])
                self.assertIn("options not stored", output)
                if "configure_rc" in kwargs:
                    self.assertIn("Failed to save configuration", output)

    def test_an_interrupted_profile_install_disables_the_plugin_again(self) -> None:
        with TemporaryDirectory() as tmp:
            profile = Path(tmp)
            payload = self.with_profiles({str(profile): {"activation": "manual"}})
            seen = []

            def run(argv, allow_failure=False, quiet=False, env=None, input=None):
                seen.append(argv[2])
                if argv[2] == "install" and env.get("CLAUDE_CONFIG_DIR"):
                    raise KeyboardInterrupt
                return mock.Mock(returncode=0, stdout="[]", stderr="")

            with (
                mock.patch.object(pl.shutil, "which", return_value="/usr/bin/tool"),
                mock.patch.object(pl, "run", side_effect=run),
                redirect_stdout(io.StringIO()),
                self.assertRaises(KeyboardInterrupt),
            ):
                pl.install_claude(payload, argparse.Namespace(scope="user", force=False))
        self.assertEqual(seen[-2:], ["install", "disable"])

    def test_cmd_install_returns_nonzero_when_a_profile_cannot_store_its_options(self) -> None:
        payload = catalog()
        with (
            mock.patch.object(pl, "load_catalog", return_value=payload),
            mock.patch.object(pl, "install_claude", return_value=False),
            mock.patch.object(pl, "cmd_status", return_value=0),
            mock.patch.object(pl.shutil, "which", return_value=None),
            mock.patch.object(pl, "MEMORY_CONFIG", Path("/nonexistent/config.json")),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(pl.cmd_install(argparse.Namespace(scope="user", force=False)), 1)

    def test_a_missing_profile_directory_is_skipped_with_one_line(self) -> None:
        for command in ("install", "uninstall"):
            with self.subTest(command=command):
                profile, commands, output = self.exercise(profile_exists=False, command=command)
                self.assertEqual(output.count(f"claude profile {profile}: directory missing, skipped"), 1)
                self.assertNotIn(profile, [env for _, env, _ in commands])

    def test_uninstall_removes_the_plugin_from_the_declared_profile(self) -> None:
        profile, commands, _ = self.exercise(profile_exists=True, command="uninstall")
        uninstalls = [env for argv, env, _ in commands if argv[:3] == ["claude", "plugin", "uninstall"]]
        self.assertEqual(uninstalls, [None, profile])

    def test_status_fails_when_the_stored_option_differs_or_the_copy_is_disabled(self) -> None:
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            profile.mkdir()
            source = Path(tmp) / "src"
            source.mkdir()
            (source / "a.txt").write_text("x", encoding="utf-8")
            payload = self.with_profiles({str(profile): {"activation": "manual"}})
            payload["plugins"][0]["source"] = "./src"
            declared = pl.claude_profiles(payload)[profile]
            for stored, enabled, label in (
                ("manual", True, "ok"),
                ("always", True, "OPTIONS"),
                ("manual", False, "DISABLED"),
            ):
                with self.subTest(label=label):
                    def run(argv, allow_failure=False, quiet=False, env=None, input=None):
                        if argv[2:4] == ["marketplace", "list"]:
                            out = [{"name": "ai-workspace", "installLocation": str(pl.ROOT)}]
                        elif argv[2] == "list":
                            out = [{"id": "demo@ai-workspace", "enabled": enabled, "installPath": str(source)}]
                        else:
                            out = {"inputs": {"activation": stored}, "configured": ["activation"]}
                        return mock.Mock(returncode=0, stdout=json.dumps(out), stderr="")

                    with (
                        mock.patch.object(pl, "run", side_effect=run),
                        mock.patch.object(pl, "plugin_dir", return_value=source),
                    ):
                        lines, healthy = pl.claude_profile_rows(payload, profile, declared)
                    self.assertIs(healthy, label == "ok")
                    self.assertIn(label, lines[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
