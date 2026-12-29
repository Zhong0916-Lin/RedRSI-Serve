"""Checks for the optional read-only CANNBot operator/communication references."""

from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import unittest

from redrsi_serve.cannbot_reference import compact_cannbot_reference_context, resolve_cannbot_catalog, retrieve_cannbot_references


class CannbotReferenceChecks(unittest.TestCase):
    def test_bundled_catalog_has_operator_and_communication_entries(self):
        from redrsi_serve.cannbot_reference import CATALOG_PATH
        catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        entries = catalog["entries"]
        self.assertGreaterEqual(len(entries), 20)
        roles = {role for entry in entries for role in entry.get("roles", [])}
        self.assertTrue({"kernel_attn", "kernel_moe", "kernel_norm", "comm_compile"} <= roles)
        self.assertTrue(all(len(entry.get("sha256", "")) == 64 for entry in entries))
        self.assertEqual(set(catalog["sources"]), {"cannbot-knowledge", "cannbot-skills"})

    def _fixture(self, root: pathlib.Path):
        knowledge_dir = root / "cannbot-knowledge"
        skills_dir = root / "cannbot-skills"
        kpath = knowledge_dir / "knowledge/ops/ascendc/attention.md"
        spath = skills_dir / "ops/tiling/SKILL.md"
        kpath.parent.mkdir(parents=True)
        spath.parent.mkdir(parents=True)
        kpath.write_text(
            "---\ntype: Guide\ntitle: Attention Tiling Notes\n"
            "description: Tiling memory budget and UB reuse.\nstatus: draft\n"
            "platforms: [a3]\n---\n# Attention Tiling Notes\n\n"
            "First paragraph about attention tiling, UB budget and streaming.\n\n"
            "Second paragraph is intentionally hidden from the bounded excerpt.\n",
            encoding="utf-8",
        )
        spath.write_text(
            "---\nname: tiling-skill\ndescription: A tiling design procedure.\n"
            "platforms:\n- a2\n---\n# Tiling Skill\n\n"
            "Skill text about tiling design and memory.\n",
            encoding="utf-8",
        )
        catalog = {
            "schema_version": 1,
            "sources": {"cannbot-knowledge": {"commit": "kb-commit"}, "cannbot-skills": {"commit": "skill-commit"}},
            "entries": [
                {
                    "id": "attention", "repo": "knowledge", "path": "knowledge/ops/ascendc/attention.md",
                    "roles": ["kernel_attn"], "keywords": ["attention", "tiling", "ub"],
                    "sha256": hashlib.sha256(kpath.read_bytes()).hexdigest(),
                },
                {
                    "id": "tiling-skill", "repo": "skills", "path": "ops/tiling/SKILL.md",
                    "roles": ["kernel_attn"], "keywords": ["tiling", "design"],
                    "sha256": hashlib.sha256(spath.read_bytes()).hexdigest(),
                },
            ],
        }
        cpath = root / "catalog.json"
        cpath.write_text(json.dumps(catalog), encoding="utf-8")
        return cpath

    def _snapshot(self, vendor="ascend", name="Ascend 910C"):
        return {
            "accelerator_profile": {"vendor": vendor, "name": name},
            "gpu_name": name,
            "topology_summary": f"8x {name}",
            "hotspots": [{"kernel": "[prefill] FlashAttentionKernel", "share_pct": 30.0}],
            "stage_waterfall": {"primary_bottleneck_stage": "prefill"},
        }

    def test_retrieves_verbatim_excerpt_with_provenance_and_platform_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            catalog = self._fixture(root)
            result = retrieve_cannbot_references(
                self._snapshot(), "kernel_attn", root, catalog_path=catalog,
            )
            self.assertTrue(result["advisory_only"])
            self.assertEqual(result["status"], "enabled")
            self.assertEqual(len(result["entries"]), 1)
            entry = result["entries"][0]
            self.assertEqual(entry["id"], "attention")
            self.assertEqual(entry["title"], "Attention Tiling Notes")
            self.assertIn("First paragraph about attention tiling", entry["excerpt"])
            self.assertLessEqual(len(entry["excerpt"]), 620)
            self.assertEqual(entry["platforms"], ["a3"])
            self.assertEqual(entry["source_commit"], "kb-commit")
            self.assertEqual(entry["file_sha256"], hashlib.sha256(
                (root / "cannbot-knowledge" / entry["path"]).read_bytes()).hexdigest())
            self.assertEqual(entry["source_lines"][0], 10)
            compact = compact_cannbot_reference_context(result)
            self.assertNotIn("sha256", json.dumps(compact))
            self.assertNotIn("commit", json.dumps(compact))
            self.assertEqual(compact["entries"][0]["title"], "Attention Tiling Notes")
            self.assertEqual(compact["entries"][0]["source_lines"], entry["source_lines"])

    def test_disabled_and_non_ascend_do_not_read_reference(self):
        snap = self._snapshot()
        disabled = retrieve_cannbot_references(snap, "kernel_attn", "")
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["entries"], [])
        not_ascend = retrieve_cannbot_references(self._snapshot(vendor="nvidia"), "kernel_attn", "/nonexistent")
        self.assertEqual(not_ascend["status"], "not_applicable")
        unsupported = retrieve_cannbot_references(snap, "schedule", "/nonexistent")
        self.assertEqual(unsupported["status"], "not_applicable")

    def test_changed_source_file_is_rejected_by_catalog_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            catalog = self._fixture(root)
            path = root / "cannbot-knowledge/knowledge/ops/ascendc/attention.md"
            path.write_text(path.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")
            result = retrieve_cannbot_references(self._snapshot(), "kernel_attn", root, catalog_path=catalog)
            self.assertEqual(result["entries"], [])
            self.assertTrue(any("changed since catalog" in x for x in result.get("skipped", [])))


    def test_runtime_resolution_refreshes_commit_and_sha_for_changed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            catalog = self._fixture(root)
            path = root / "cannbot-knowledge/knowledge/ops/ascendc/attention.md"
            old_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            path.write_text(path.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")
            new_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            out = root / "resolved.json"
            resolved = resolve_cannbot_catalog(root, seed_catalog_path=catalog, output_path=out)
            self.assertEqual(resolved["catalog_refresh"]["changed_entries"], ["attention"])
            written = json.loads(out.read_text(encoding="utf-8"))
            entry_data = next(e for e in written["entries"] if e["id"] == "attention")
            self.assertEqual(entry_data["sha256"], new_sha)
            self.assertEqual(entry_data["catalog_sha256"], old_sha)

            result = retrieve_cannbot_references(self._snapshot(), "kernel_attn", root, catalog_path=out)
            self.assertEqual(result["status"], "enabled")
            self.assertEqual(result["entries"][0]["file_sha256"], new_sha)
            self.assertEqual(result["entries"][0]["catalog_sha256"], old_sha)
            self.assertEqual(result["source"]["catalog_refresh"]["changed_entries"], ["attention"])


if __name__ == "__main__":
    unittest.main()
