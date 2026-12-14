"""scripts/validate-repo.py: the mechanical half of the per-artifact checklist.
The repo itself must pass, and a fixture tree with one violation per rule
must report each one by name."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, load_script

vr = load_script(REPO / "scripts" / "validate-repo.py")

GOOD_SKILL = """---
name: {name}
description: Produce a thing from an input. Use when a test needs a valid skill.
---

# {name}

Do the thing.
"""

GOOD_AGENT = """---
name: {name}
description: Reviews things. Use when a test needs a valid agent.
tools: Read, Grep, Glob
model: sonnet
---

You are a test agent.

A skill name like spgr-read-artifact refers to the procedure at `.claude/skills/<name>/SKILL.md`. Read it first.

## Workflow
1. Do the step.
"""


def run_validator(root):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = vr.main(["validate-repo.py", str(root)])
    return code, out.getvalue()


class ValidateRepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "runtime" / "skills").mkdir(parents=True)
        (self.root / "runtime" / "agents").mkdir(parents=True)
        (self.root / "runtime" / "references").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def skill(self, name, text=None):
        d = self.root / "runtime" / "skills" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(text if text is not None else GOOD_SKILL.format(name=name))
        return d

    def agent(self, name, text=None):
        p = self.root / "runtime" / "agents" / f"{name}.md"
        p.write_text(text if text is not None else GOOD_AGENT.format(name=name))
        return p

    def test_the_real_repo_is_clean(self):
        code, out = run_validator(REPO)
        self.assertEqual(code, 0, out)

    def test_clean_fixture_passes(self):
        self.skill("spgr-a")
        self.agent("spgr-agent-a")
        code, out = run_validator(self.root)
        self.assertEqual(code, 0, out)
        self.assertIn("clean", out)

    def test_extra_frontmatter_key_fails(self):
        self.skill("spgr-a", GOOD_SKILL.format(name="spgr-a").replace("---\n\n#", "tools: Read\n---\n\n#"))
        code, out = run_validator(self.root)
        self.assertEqual(code, 1)
        self.assertIn("skill-frontmatter", out)
        self.assertIn("keys must be name, description, and optionally disable-model-invocation", out)

    def hidden(self, name, body="Do the thing."):
        text = GOOD_SKILL.format(name=name).replace("---\n\n#", "disable-model-invocation: true\n---\n\n#")
        return self.skill(name, text.replace("Do the thing.", body))

    def test_hidden_flag_is_allowed_and_must_be_true(self):
        self.hidden("spgr-a")
        self.agent("spgr-agent-a", GOOD_AGENT.format(name="spgr-agent-a") + "2. Run spgr-a.\n")
        code, out = run_validator(self.root)
        self.assertEqual(code, 0, out)
        self.skill("spgr-b", GOOD_SKILL.format(name="spgr-b").replace("---\n\n#", "disable-model-invocation: false\n---\n\n#"))
        self.assertIn("must be true when present", run_validator(self.root)[1])

    def test_catalog_over_the_count_cap_fails(self):
        for i in range(vr.CATALOG_COUNT_CAP + 1):
            self.skill(f"spgr-s{i}", GOOD_SKILL.format(name=f"spgr-s{i}").replace(
                "Produce a thing from an input.", f"Produce artifact number {i} of kind k{i}."))
        code, out = run_validator(self.root)
        self.assertEqual(code, 1)
        self.assertIn("skill-catalog", out)
        self.assertIn("load into every session", out)

    def test_catalog_over_the_character_cap_fails(self):
        filler = "Use when " + "word " * 60
        for i in range(vr.CATALOG_CHARS_CAP // 300 + 2):
            self.skill(f"spgr-c{i}", GOOD_SKILL.format(name=f"spgr-c{i}").replace(
                "Use when a test needs a valid skill.", f"{filler.strip()} v{i}."))
        out = run_validator(self.root)[1]
        self.assertIn("catalog descriptions total", out)

    def test_hidden_skill_nothing_names_is_unreachable(self):
        self.hidden("spgr-orphan")
        out = run_validator(self.root)[1]
        self.assertIn("skill-reachability", out)
        self.assertIn("spgr-orphan", out)

    def test_hidden_skill_named_by_a_reachable_skill_is_reachable(self):
        self.hidden("spgr-leaf")
        self.hidden("spgr-mid", body="Then run spgr-leaf.")
        self.skill("spgr-entry", GOOD_SKILL.format(name="spgr-entry").replace("Do the thing.", "Run spgr-mid."))
        self.assertNotIn("skill-reachability", run_validator(self.root)[1])

    def test_plugin_skills_take_the_shape_rules_but_not_the_catalog(self):
        plugin = self.root / "plugin" / "skills" / "spgr-install-x"
        plugin.mkdir(parents=True)
        (plugin / "SKILL.md").write_text(GOOD_SKILL.format(name="spgr-install-x").replace("---\n\n#", "tools: Bash\n---\n\n#"))
        out = run_validator(self.root)[1]
        self.assertIn("plugin/skills/spgr-install-x", out)
        self.assertNotIn("skill-reachability", out)
        (plugin / "SKILL.md").write_text(GOOD_SKILL.format(name="spgr-install-x"))
        self.assertEqual(run_validator(self.root)[0], 0)

    def test_longer_skill_name_does_not_reach_its_prefix(self):
        self.hidden("spgr-load")
        self.hidden("spgr-load-plan")
        self.agent("spgr-agent-a", GOOD_AGENT.format(name="spgr-agent-a") + "2. Run spgr-load-plan.\n")
        out = run_validator(self.root)[1]
        self.assertIn("runtime/skills/spgr-load:", out)
        self.assertNotIn("runtime/skills/spgr-load-plan:", out)

    def test_name_mismatch_fails(self):
        self.skill("spgr-a", GOOD_SKILL.format(name="spgr-b"))
        self.assertIn("does not match the directory", run_validator(self.root)[1])

    def test_long_description_fails(self):
        long = GOOD_SKILL.format(name="spgr-a").replace("Use when a test needs a valid skill.",
                                                         "Use when " + "x" * 360)
        self.skill("spgr-a", long)
        self.assertIn("skill-description", run_validator(self.root)[1])

    def test_long_body_fails(self):
        self.skill("spgr-a", GOOD_SKILL.format(name="spgr-a") + "line\n" * 500)
        self.assertIn("skill-body", run_validator(self.root)[1])

    def test_near_identical_descriptions_fail_routing(self):
        same = GOOD_SKILL.replace("Produce a thing from an input. Use when a test needs a valid skill.",
                                  "Produce a tenant isolation audit report across database, cache, and session layers. Use when the multi-tenancy agent must confirm isolation before a release.")
        self.skill("spgr-a", same.format(name="spgr-a"))
        self.skill("spgr-b", same.format(name="spgr-b"))
        code, out = run_validator(self.root)
        self.assertEqual(code, 1)
        self.assertIn("skill-routing", out)
        self.assertIn("overlaps spgr-b", out)

    def test_distinct_descriptions_pass_routing(self):
        self.skill("spgr-a")
        self.skill("spgr-b", GOOD_SKILL.format(name="spgr-b").replace("Produce a thing from an input. Use when a test needs a valid skill.",
                                                                      "Render a sequence diagram from an API flow. Use when the architect documents a call sequence."))
        self.assertNotIn("skill-routing", run_validator(self.root)[1])

    def test_auxiliary_file_fails(self):
        d = self.skill("spgr-a")
        (d / "README.md").write_text("no")
        self.assertIn("skill-extras", run_validator(self.root)[1])

    def test_nested_reference_dir_fails(self):
        d = self.skill("spgr-a")
        (d / "references" / "deeper").mkdir(parents=True)
        self.assertIn("one level deep", run_validator(self.root)[1])

    def test_long_reference_without_contents_fails(self):
        d = self.skill("spgr-a")
        (d / "references").mkdir()
        (d / "references" / "big.md").write_text("# Big\n" + "text\n" * 120)
        self.assertIn("without a Contents section", run_validator(self.root)[1])
        (d / "references" / "big.md").write_text("# Big\n\n## Contents\n- a\n" + "text\n" * 120)
        self.assertEqual(run_validator(self.root)[0], 0)

    def test_agent_missing_model_fails(self):
        self.agent("spgr-agent-a", GOOD_AGENT.format(name="spgr-agent-a").replace("model: sonnet\n", ""))
        out = run_validator(self.root)[1]
        self.assertIn("agent-frontmatter", out)
        self.assertIn("missing model", out)

    def test_agent_bad_model_fails(self):
        self.agent("spgr-agent-a", GOOD_AGENT.format(name="spgr-agent-a").replace("model: sonnet", "model: gpt"))
        self.assertIn("agent-model", run_validator(self.root)[1])

    def test_agent_without_skill_path_sentence_fails(self):
        text = GOOD_AGENT.format(name="spgr-agent-a").replace("`.claude/skills/<name>/SKILL.md`", "somewhere")
        self.agent("spgr-agent-a", text)
        self.assertIn("agent-skill-path", run_validator(self.root)[1])

    def test_em_dash_anywhere_fails(self):
        self.skill("spgr-a", GOOD_SKILL.format(name="spgr-a") + "\nA line — with a dash.\n")
        out = run_validator(self.root)[1]
        self.assertIn("voice", out)
        self.assertIn("em-dash at line", out)

    def test_home_directory_path_fails_and_a_placeholder_owner_passes(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "ok.sh").write_text("cp /Users/someone/notes.txt . && ls ~/.springer /home/<name>/x\n")
        self.assertNotIn("privacy", run_validator(self.root)[1])
        (scripts / "leak.sh").write_text("echo hi\ncd /Users/" + "jdoe/Repos/vault\n")
        out = run_validator(self.root)[1]
        self.assertIn("privacy (1)", out)
        self.assertIn("scripts/leak.sh: home-directory path at line 2", out)

    def test_shared_reference_needs_contents_when_long(self):
        (self.root / "runtime" / "references" / "big.md").write_text("# Big\n" + "t\n" * 120)
        self.assertIn("references (1)", run_validator(self.root)[1])


if __name__ == "__main__":
    unittest.main()
