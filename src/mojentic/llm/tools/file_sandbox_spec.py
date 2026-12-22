"""How the file tools keep every operation inside the sandbox directory."""

import pytest

from mojentic.llm.tools.file_manager import FilesystemGateway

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
def gateway(base):
    return FilesystemGateway(str(base))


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
