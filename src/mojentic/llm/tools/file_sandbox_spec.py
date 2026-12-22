"""How the file tools keep every operation inside the sandbox directory."""

import os

import pytest

from mojentic.llm.tools.file_manager import (
    CreateDirectoryTool,
    FilesystemGateway,
    FindFilesContainingTool,
    FindLinesMatchingTool,
)

DIFF = "@@ -1,1 +1,1 @@\n-secret\n+changed"

ESCAPE = "attempts to escape the sandbox"


@pytest.fixture
def base(tmp_path):
    base = tmp_path / "base"
    (base / "sub").mkdir(parents=True)
    (base / "sub" / "inside.txt").write_text("inside\n")
    return base


@pytest.fixture
def outside(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n")
    return outside


@pytest.fixture
def gateway(base, in_process_engine):
    return FilesystemGateway(str(base), start_pattern_engine=in_process_engine)


@pytest.fixture(params=["read", "write", "find_lines_matching", "edit_file_with_diff"])
def use_file(request, gateway):
    """One operation on a file, given its directory and its name."""
    extra = {
        "read": (),
        "write": ("changed",),
        "find_lines_matching": ("secret",),
        "edit_file_with_diff": (DIFF,),
    }[request.param]
    return lambda path, name: getattr(gateway, request.param)(path, name, *extra)


class DescribeFileNames:
    @pytest.mark.parametrize(
        "path,name",
        [
            ("", "../outside/secret.txt"),
            ("sub", "../../outside/secret.txt"),
            (".", "sub/../../outside/secret.txt"),
        ],
    )
    def should_refuse_a_file_name_that_climbs_out(self, use_file, outside, path, name):
        with pytest.raises(ValueError, match=ESCAPE):
            use_file(path, name)

        assert (outside / "secret.txt").read_text() == "secret\n"

    def should_refuse_an_absolute_file_name_outside(self, use_file, outside):
        with pytest.raises(ValueError, match=ESCAPE):
            use_file("sub", str(outside / "secret.txt"))

        assert (outside / "secret.txt").read_text() == "secret\n"

    def should_refuse_a_directory_outside_even_if_the_name_leads_back(self, use_file):
        with pytest.raises(ValueError, match=ESCAPE):
            use_file("..", "base/sub/inside.txt")

    def should_accept_a_file_name_with_a_folder_that_stays_inside(self, gateway, base):
        gateway.write("", "sub/new.txt", "text")

        assert gateway.read("sub", "../sub/new.txt") == "text"
        assert gateway.read("", str(base / "sub" / "new.txt")) == "text"


class DescribeLinksToOutside:
    @pytest.fixture(autouse=True)
    def links(self, base, outside):
        (base / "file_link").symlink_to(outside / "secret.txt")
        (base / "dir_link").symlink_to(outside)
        (base / "relative_link").symlink_to("../outside")
        (base / "dangling_link").symlink_to(outside / "new.txt")
        (base / "chain_link").symlink_to("dir_link")

    @pytest.mark.parametrize(
        "path,name",
        [
            ("", "file_link"),
            ("", "dir_link/secret.txt"),
            ("dir_link", "secret.txt"),
            ("relative_link", "secret.txt"),
            ("chain_link", "secret.txt"),
            ("", "dangling_link"),
            ("dir_link", "new.txt"),
        ],
    )
    def should_refuse_every_file_operation(self, use_file, outside, path, name):
        with pytest.raises(ValueError, match=ESCAPE):
            use_file(path, name)

        assert [file.name for file in outside.iterdir()] == ["secret.txt"]
        assert (outside / "secret.txt").read_text() == "secret\n"

    @pytest.mark.parametrize("operation", ["ls", "list_all_files"])
    def should_refuse_to_list_a_linked_directory(self, gateway, operation):
        with pytest.raises(ValueError, match=ESCAPE):
            getattr(gateway, operation)("dir_link")

    def should_refuse_to_create_a_directory(self, gateway, outside):
        result = CreateDirectoryTool(gateway).run("dir_link/new/child")

        assert result == "Error: Path dir_link/new/child attempts to escape the sandbox"
        assert [file.name for file in outside.iterdir()] == ["secret.txt"]

    def should_show_only_the_name_in_a_plain_listing(self, gateway):
        assert "dir_link" in gateway.ls("")

    def should_skip_them_in_recursive_methods(self, gateway):
        inside = [os.path.join("sub", "inside.txt")]

        assert gateway.list_all_files("") == inside
        assert gateway.find_files_by_glob("", "**/*.txt") == inside
        assert gateway.find_files_by_glob("", "*link*") == []
        assert gateway.find_files_containing("", "") == inside


class DescribeLinksThatStayInside:
    def should_read_and_write_through_them(self, gateway, base):
        (base / "file_link").symlink_to("sub/inside.txt")
        (base / "dir_link").symlink_to(base / "sub")
        (base / "new_link").symlink_to("sub/new.txt")

        gateway.write("", "new_link", "new")

        assert gateway.read("", "file_link") == "inside\n"
        assert gateway.read("dir_link", "inside.txt") == "inside\n"
        assert (base / "sub" / "new.txt").read_text() == "new"

    def should_accept_a_base_path_that_is_a_link(self, tmp_path, base, outside):
        (tmp_path / "base_link").symlink_to(base)
        gateway = FilesystemGateway(str(tmp_path / "base_link"))

        gateway.write("", "new.txt", "new")

        assert gateway.read("sub", "inside.txt") == "inside\n"
        assert sorted(gateway.list_all_files("")) == [
            "new.txt",
            os.path.join("sub", "inside.txt"),
        ]
        with pytest.raises(ValueError, match=ESCAPE):
            gateway.read("", "../outside/secret.txt")

    def should_visit_a_directory_once_and_prefer_its_own_path(self, gateway, base):
        (base / "a_link").symlink_to("sub")
        (base / "sub" / "up").symlink_to("..")
        inside = [os.path.join("sub", "inside.txt")]

        assert gateway.list_all_files("") == inside
        assert gateway.find_files_by_glob("", "**/*.txt") == inside
        assert gateway.find_files_containing("", "inside") == inside

    def should_follow_a_link_to_a_directory_outside_the_searched_one(
        self, gateway, base
    ):
        (base / "other").mkdir()
        (base / "other" / "link").symlink_to("../sub")
        found = [os.path.join("other", "link", "inside.txt")]

        assert gateway.list_all_files("other") == found
        assert gateway.find_files_by_glob("other", "**/*.txt") == found

    def should_skip_missing_targets_and_cycles_in_recursive_methods(
        self, gateway, base
    ):
        (base / "missing").symlink_to("nowhere")
        (base / "one").symlink_to("two")
        (base / "two").symlink_to("one")
        inside = [os.path.join("sub", "inside.txt")]

        assert gateway.list_all_files("") == inside
        assert gateway.find_files_by_glob("", "**/*.txt") == inside
        assert gateway.find_files_by_glob("", "*") == ["sub"]

    def should_report_a_cycle_as_an_os_error(self, gateway, base):
        (base / "loop").symlink_to("loop")

        with pytest.raises(OSError):
            gateway.read("", "loop")


class DescribeGlobs:
    @pytest.mark.parametrize("pattern", ["../*", "../outside/*.txt", "../**", ".."])
    def should_refuse_a_pattern_that_climbs_out(self, gateway, outside, pattern):
        with pytest.raises(ValueError, match=ESCAPE):
            gateway.find_files_by_glob("", pattern)

    def should_refuse_an_absolute_pattern_outside(self, gateway, outside):
        for pattern in [f"{outside}/*", f"{outside}/secret.txt", "/*"]:
            with pytest.raises(ValueError, match=ESCAPE):
                gateway.find_files_by_glob("", pattern)

    def should_refuse_a_parent_folder_after_a_wildcard(self, gateway, outside):
        with pytest.raises(ValueError, match="after a wildcard"):
            gateway.find_files_by_glob("", "*/../../outside/*")

    def should_accept_parent_folders_and_absolute_patterns_inside(self, gateway, base):
        inside = [os.path.join("sub", "inside.txt")]

        assert gateway.find_files_by_glob("sub", "../sub/*.txt") == inside
        assert gateway.find_files_by_glob("", f"{base}/*/*.txt") == inside

    def should_find_files_and_directories_as_the_glob_module_does(self, gateway, base):
        (base / ".hidden").mkdir()
        (base / ".hidden" / "a.txt").write_text("")

        assert gateway.find_files_by_glob("", "*") == ["sub"]
        assert gateway.find_files_by_glob("", "*/") == ["sub"]
        assert gateway.find_files_by_glob("", "sub/inside.txt/") == []
        assert gateway.find_files_by_glob("", "**") == [
            ".",
            "sub",
            os.path.join("sub", "inside.txt"),
        ]
        assert gateway.find_files_by_glob("", ".hidden/*") == [
            os.path.join(".hidden", "a.txt")
        ]
        assert gateway.find_files_by_glob("", "sub/inside.txt") == [
            os.path.join("sub", "inside.txt")
        ]
        assert gateway.find_files_by_glob("", "missing.txt") == []
        assert gateway.find_files_by_glob("missing", "*") == []

    def should_treat_wildcards_in_the_base_path_as_text(self, tmp_path):
        base = tmp_path / "[x]*"
        base.mkdir()
        (base / "a.txt").write_text("")

        assert FilesystemGateway(str(base)).find_files_by_glob("", "*") == ["a.txt"]


class HangingEngine:
    """Compiles a pattern, and then passes every time limit as an endless match does."""

    def __init__(self):
        self.timeouts = []
        self.closed = False

    def ask(self, request, timeout):
        self.timeouts.append(timeout)
        if "texts" in request:
            raise TimeoutError
        return {}

    def close(self):
        self.closed = True


class DescribePatternSearches:
    @pytest.fixture
    def engine(self):
        return HangingEngine()

    @pytest.fixture
    def slow_gateway(self, base, engine):
        return FilesystemGateway(
            str(base), match_timeout=2.5, start_pattern_engine=lambda: engine
        )

    @pytest.mark.parametrize(
        "method,args",
        [
            ("find_files_containing", ("",)),
            ("find_lines_matching", ("sub", "inside.txt")),
        ],
    )
    def should_stop_a_search_at_the_limit_of_the_gateway(
        self, slow_gateway, engine, method, args
    ):
        with pytest.raises(TimeoutError, match=r"longer than 2\.5 seconds"):
            getattr(slow_gateway, method)(*args, "^(a+)+$")

        assert engine.timeouts[0] == 2.5
        assert engine.closed

    @pytest.mark.parametrize(
        "tool_class,path",
        [(FindFilesContainingTool, "."), (FindLinesMatchingTool, "sub/inside.txt")],
    )
    def should_report_the_limit_to_the_model(self, slow_gateway, tool_class, path):
        result = tool_class(slow_gateway).run(path, "^(a+)+$")

        assert result == (
            "Error: Pattern matching took longer than 2.5 seconds and was stopped. "
            "Use a simpler pattern."
        )

    @pytest.mark.parametrize(
        "tool_class,path",
        [(FindFilesContainingTool, "."), (FindLinesMatchingTool, "sub/inside.txt")],
    )
    def should_report_an_invalid_pattern_to_the_model(
        self, base, in_process_engine, tool_class, path
    ):
        gateway = FilesystemGateway(str(base), start_pattern_engine=in_process_engine)

        result = tool_class(gateway).run(path, "a(b")

        assert result.startswith("Error: Invalid regex pattern 'a(b': missing )")

    def should_find_files_across_batches_of_text(self, base, in_process_engine):
        gateway = FilesystemGateway(str(base), start_pattern_engine=in_process_engine)
        for name in "abc":
            (base / f"{name}.txt").write_text("y" * 600_000 + name)

        found = gateway.find_files_containing("", "y[ac]$")

        assert sorted(found) == ["a.txt", "c.txt"]

    def should_refuse_a_limit_that_is_not_positive(self, base):
        with pytest.raises(ValueError, match="time limit"):
            FilesystemGateway(str(base), match_timeout=0)
