"""Checks that every skill is packaged correctly for Claude Code, Codex and Antigravity."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"

# From the "Started by" column in docs/design.md.
USER_ONLY = {"start", "setup", "ideate", "ralph", "factory"}


def load(path):
    return json.loads((ROOT / path).read_text())


def frontmatter(path):
    match = re.match(r"---\n(.*?)\n---\n", path.read_text(), re.S)
    if not match:
        return {}
    pairs = (line.split(":", 1) for line in match.group(1).splitlines() if ":" in line)
    return {k.strip(): v.strip().strip('"') for k, v in pairs}


def skill_dirs():
    return sorted(p for p in SKILLS.iterdir() if p.is_dir())


class Manifests(unittest.TestCase):
    def test_manifests_describe_the_same_plugin(self):
        claude, codex = load(".claude-plugin/plugin.json"), load(".codex-plugin/plugin.json")
        agy = load(".antigravity-plugin/plugin.json")
        for field in ("name", "version", "description"):
            self.assertEqual(claude[field], codex[field], field)
            self.assertEqual(claude[field], agy[field], field)

    def test_manifests_use_the_shared_skills_folder(self):
        # Claude Code discovers skills/ when the manifest names no other folder.
        self.assertIn(load(".claude-plugin/plugin.json").get("skills", "./skills/"), ("./skills/", "./skills"))
        self.assertEqual(load(".codex-plugin/plugin.json")["skills"], "./skills/")
        self.assertEqual(load(".antigravity-plugin/plugin.json")["skills"], "./skills/")

    @unittest.skipUnless(shutil.which("agy"), "agy CLI not installed")
    def test_agy_loads_every_skill(self):
        result = subprocess.run(
            ["agy", "plugin", "validate", ".", "--strict", "--json"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["manifest"], ".antigravity-plugin/plugin.json")
        self.assertEqual(report["components"]["skills"], len(skill_dirs()), result.stdout)

    def test_both_marketplaces_offer_the_plugin(self):
        for path in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
            self.assertEqual([p["name"] for p in load(path)["plugins"]], ["dev"], path)

    def test_claude_worktree_hooks_run_a_script_that_exists(self):
        hooks = load(load(".claude-plugin/plugin.json")["hooks"])["hooks"]
        self.assertEqual(set(hooks), {"WorktreeCreate", "WorktreeRemove"})
        for event in hooks.values():
            path = re.search(r"\$\{CLAUDE_PLUGIN_ROOT\}/([^\"]+)", event[0]["hooks"][0]["command"]).group(1)
            self.assertTrue((ROOT / path).exists(), path)


class Skills(unittest.TestCase):
    def test_there_are_skills(self):
        self.assertTrue(skill_dirs())

    def test_claude_metadata(self):
        for d in skill_dirs():
            with self.subTest(d.name):
                meta = frontmatter(d / "SKILL.md")
                self.assertEqual(meta.get("name"), d.name)
                self.assertTrue(20 < len(meta.get("description", "")) <= 1024)
                flag = meta.get("disable-model-invocation") == "true"
                self.assertEqual(flag, d.name in USER_ONLY)

    def test_codex_metadata(self):
        for d in skill_dirs():
            with self.subTest(d.name):
                text = (d / "agents" / "openai.yaml").read_text()
                self.assertRegex(text, r'(?m)^  display_name: ".+"$')
                self.assertRegex(text, r'(?m)^  short_description: ".+"$')
                blocked = "allow_implicit_invocation: false" in text
                self.assertEqual(blocked, d.name in USER_ONLY)

    def test_relative_links_resolve(self):
        for doc in SKILLS.rglob("*.md"):
            # Files under templates/ are copied into other repos, so their links point there.
            if "templates" in doc.parts:
                continue
            prose = re.sub(r"```.*?```", "", doc.read_text(), flags=re.S)  # examples link nowhere
            for target in re.findall(r"\]\(([^)#]+)[^)]*\)", prose):
                if not re.match(r"[a-z]+:", target):
                    with self.subTest(f"{doc.relative_to(ROOT)} -> {target}"):
                        self.assertTrue((doc.parent / target).exists())

    def test_every_skill_is_credited(self):
        credits = (ROOT / "CREDITS.md").read_text()
        for d in skill_dirs():
            with self.subTest(d.name):
                self.assertIn(f"| `{d.name}` |", credits)

    def test_no_leftover_upstream_names(self):
        old = r"setup-matt-pocock-skills|codebase-design|to-spec|to-tickets|diagnosing-bugs|grill-with-docs|domain-modeling|(?<!agents)/triage\b|/wayfinder"
        for doc in SKILLS.rglob("*.md"):
            with self.subTest(str(doc.relative_to(ROOT))):
                self.assertIsNone(re.search(old, doc.read_text()))


if __name__ == "__main__":
    unittest.main()
