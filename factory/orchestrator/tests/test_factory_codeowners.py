"""Which changed paths a CODEOWNERS file owns, one test per rule of the grammar."""

from factory.orchestrator.codeowners import owned


def test_an_anchored_directory_owns_everything_under_it():
    text = "/kubernetes/apps/ @sometimeskind\n"
    assert owned(text, ("kubernetes/apps/made-up.yaml",)) == ["/kubernetes/apps/"]
    assert owned(text, ("kubernetes/apps/deep/er/made-up.yaml",)) == ["/kubernetes/apps/"]


def test_an_anchored_directory_owns_nothing_beside_it_or_deeper_down():
    text = "/kubernetes/apps/ @sometimeskind\n"
    assert owned(text, ("kubernetes/made-up/app.yaml", "kubernetes/apps-old/a.yaml", "docs/kubernetes/apps/a.md")) == []


def test_a_directory_pattern_does_not_own_a_file_of_that_name():
    assert owned("/talos/ @sometimeskind\n", ("talos",)) == []


def test_an_anchored_file_owns_that_file_only():
    text = "/CLAUDE.md @sometimeskind\n"
    assert owned(text, ("CLAUDE.md",)) == ["/CLAUDE.md"]
    assert owned(text, ("docs/CLAUDE.md", "CLAUDE.md.bak")) == []


def test_a_file_pattern_also_owns_a_directory_of_that_name():
    assert owned("/ucore @sometimeskind\n", ("ucore/made-up.sh",)) == ["/ucore"]


def test_a_star_matches_inside_one_segment():
    text = "/scripts/agent-* @sometimeskind\n"
    assert owned(text, ("scripts/agent-log.sh",)) == ["/scripts/agent-*"]
    assert owned(text, ("scripts/made-up.sh", "scripts/health/agent-check.sh", "docs/scripts/agent-log.sh")) == []


def test_a_star_does_not_cross_a_slash():
    text = "/docs/*.md @sometimeskind\n"
    assert owned(text, ("docs/a-note.md",)) == ["/docs/*.md"]
    assert owned(text, ("docs/pilot/a-note.md",)) == []


def test_a_double_star_crosses_slashes():
    assert owned("/docs/**/README.md @sometimeskind\n", ("docs/pilot/notes/README.md",)) == ["/docs/**/README.md"]


def test_a_question_mark_is_one_character_of_a_segment():
    text = "/talos/node?.yaml @sometimeskind\n"
    assert owned(text, ("talos/node1.yaml",)) == ["/talos/node?.yaml"]
    assert owned(text, ("talos/node12.yaml", "talos/node/.yaml")) == []


def test_an_unanchored_pattern_matches_at_any_depth():
    text = "*.tf @sometimeskind\nDockerfile @sometimeskind\n"
    assert owned(text, ("main.tf", "talos/modules/made-up/main.tf")) == ["*.tf"]
    assert owned(text, ("docker/made-up/Dockerfile",)) == ["Dockerfile"]


def test_an_unanchored_directory_matches_at_any_depth():
    assert owned("secrets/ @sometimeskind\n", ("kubernetes/made-up/secrets/a.yaml",)) == ["secrets/"]


def test_a_pattern_with_a_slash_inside_is_relative_to_the_root():
    text = "kubernetes/apps/ @sometimeskind\n"
    assert owned(text, ("kubernetes/apps/made-up.yaml",)) == ["kubernetes/apps/"]
    assert owned(text, ("docs/kubernetes/apps/made-up.md",)) == []


def test_a_lone_star_owns_everything():
    assert owned("* @sometimeskind\n", ("README.md", "kubernetes/apps/made-up.yaml", ".github/workflows/a.yml")) == ["*"]


def test_the_last_matching_pattern_decides():
    text = "* @someone-else\n/kubernetes/ @sometimeskind\n/kubernetes/apps/ @sometimeskind\n"
    assert owned(text, ("kubernetes/apps/made-up.yaml",)) == ["/kubernetes/apps/"]
    assert owned(text, ("kubernetes/made-up/app.yaml",)) == ["/kubernetes/"]


def test_a_pattern_without_an_owner_takes_the_owners_away():
    text = "/kubernetes/ @sometimeskind\n/kubernetes/made-up/\n"
    assert owned(text, ("kubernetes/made-up/app.yaml",)) == []
    assert owned(text, ("kubernetes/other/app.yaml",)) == ["/kubernetes/"]


def test_an_owner_given_again_later_owns_again():
    text = "/kubernetes/ @sometimeskind\n/kubernetes/made-up/\n/kubernetes/made-up/secret.yaml @sometimeskind\n"
    assert owned(text, ("kubernetes/made-up/secret.yaml",)) == ["/kubernetes/made-up/secret.yaml"]


def test_the_owning_patterns_come_once_each_in_file_order():
    text = "/talos/ @sometimeskind\n/factory/ @sometimeskind\n/docs/ @sometimeskind\n"
    paths = ("factory/b.py", "docs/a-note.md", "factory/a.py", "talos/main.tf", "README.md")
    assert owned(text, paths) == ["/talos/", "/factory/", "/docs/"]


def test_comments_and_blank_lines_are_no_patterns():
    text = "# the owners\n\n/talos/ @sometimeskind  # the nodes\n   \n#/docs/ @sometimeskind\n"
    assert owned(text, ("talos/main.tf", "docs/a-note.md")) == ["/talos/"]


def test_a_regex_character_in_a_pattern_is_literal():
    text = "/a+b.md @sometimeskind\n"
    assert owned(text, ("a+b.md",)) == ["/a+b.md"]
    assert owned(text, ("aab.md", "a+bxmd")) == []


def test_no_codeowners_file_owns_nothing():
    assert owned("", ("kubernetes/apps/made-up.yaml",)) == []


def test_no_changed_path_is_owned_by_nothing():
    assert owned("* @sometimeskind\n", ()) == []
