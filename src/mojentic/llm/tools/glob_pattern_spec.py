import pytest

from mojentic.llm.tools.glob_pattern import GlobPattern


def matches(pattern: str, path: str, is_dir: bool = False) -> bool:
    """Follow a path one name at a time, as the walk does."""
    glob = GlobPattern(pattern)
    states = glob.start()
    *folders, name = path.split("/")
    for folder in folders:
        states = glob.step(states, folder, True).next_states
    return glob.step(states, name, is_dir).matched


class DescribeGlobPattern:
    @pytest.mark.parametrize(
        "pattern,path",
        [
            ("*.py", "a.py"),
            ("[ab]?.py", "b1.py"),
            ("[!a].py", "b.py"),
            ("**/*.py", "a.py"),
            ("**/*.py", "x/y/a.py"),
            ("**/x/**/*.py", "x/a.py"),
            ("**/x/**/*.py", "w/x/x/y/a.py"),
            ("*/a.py", "x/a.py"),
            ("*//./a.py", "x/a.py"),
            ("**", "x/a.py"),
            (".*", ".hidden"),
            ("*/.git/*", "x/.git/config"),
            ("a+(b).py*", "a+(b).py"),
        ],
    )
    def should_match(self, pattern, path):
        assert matches(pattern, path)

    @pytest.mark.parametrize(
        "pattern,path",
        [
            ("*.py", "x/a.py"),
            ("*.py", "a.pyc"),
            ("*/a.py", "a.py"),
            ("*/a.py", "x/y/a.py"),
            ("*", ".hidden"),
            ("**/*.py", ".hidden/a.py"),
            ("a.p?|b", "b"),
            ("*/", "a.py"),
            ("*/.", "a.py"),
        ],
    )
    def should_not_match(self, pattern, path):
        assert not matches(pattern, path)

    @pytest.mark.parametrize("pattern", ["*/", "**/", "**", "x*/**"])
    def should_match_directories(self, pattern):
        assert matches(pattern, "x1", is_dir=True)

    @pytest.mark.parametrize(
        "pattern,prefix",
        [
            ("*.py", ""),
            ("x/y/*.py", "x/y/"),
            ("../*.py", "../"),
            ("/*.py", "/"),
            ("/etc/*.py", "/etc/"),
            ("x/a.py", "x/a.py"),
            ("", ""),
        ],
    )
    def should_split_off_the_part_without_wildcards(self, pattern, prefix):
        assert GlobPattern(pattern).prefix == prefix

    def should_know_when_it_has_no_wildcards(self):
        assert GlobPattern("x/a.py").is_literal
        assert not GlobPattern("x/*.py").is_literal

    @pytest.mark.parametrize("pattern", ["*/../x", "**/..", "x/*/../../../y"])
    def should_refuse_a_parent_folder_after_a_wildcard(self, pattern):
        with pytest.raises(ValueError, match=r"'\.\.' after a wildcard"):
            GlobPattern(pattern)

    def should_keep_the_states_small_with_many_recursive_wildcards(self):
        glob = GlobPattern("/".join(["**"] * 50 + ["*.py"]))

        assert len(glob.start()) == 2
