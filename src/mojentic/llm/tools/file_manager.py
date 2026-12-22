import os
import re
from collections.abc import Callable, Iterable, Iterator

from mojentic.llm.tools.glob_pattern import GlobPattern
from mojentic.llm.tools.llm_tool import LLMTool
from mojentic.llm.tools.pattern_process import PatternProcess
from mojentic.llm.tools.sandbox_path import (
    SandboxEntry,
    is_within,
    resolve_real_path,
    walk_sandbox,
)
from mojentic.llm.tools.time_limited_matcher import (
    PatternEngine,
    TimeLimitedMatcher,
    check_time_limit,
)

# The amount of text that a content search matches in one step, in characters.
_SEARCH_BATCH_LENGTH = 1_000_000


class FilesystemGateway:
    """
    Access to the files below a base path, the sandbox.

    Every path is checked twice: as written, and after its links are followed. A path that
    leaves the sandbox in either form raises ``ValueError``. Links that stay inside work.
    The recursive methods skip links that lead outside, lead nowhere or form a cycle, and
    visit each directory once.

    Patterns can come from a model, so a regular expression runs in a helper process with a
    time limit. See ``match_timeout``.

    Limits: the check and the use of a path are separate steps. Another process that can
    change the sandbox can put a link there between them. A hard link to an outside file
    looks like any other file. Where untrusted processes share the directory, use the
    isolation of the operating system too.

    Parameters
    ----------
    base_path : str
        The directory that is the sandbox.
    match_timeout : float
        The longest time in seconds that one search can spend on its regular expression. A
        search that takes longer raises ``TimeoutError``. The time to read files and to
        start the helper process does not count.
    start_pattern_engine : Callable[[], PatternEngine], optional
        Starts what matches regular expressions, in place of a helper process. For an
        application that has no Python interpreter to run one, such as a frozen one.
    """

    def __init__(
        self,
        base_path: str,
        match_timeout: float = 1.0,
        *,
        start_pattern_engine: Callable[[], PatternEngine] = PatternProcess,
    ):
        check_time_limit(match_timeout)
        self.base_path = os.path.abspath(base_path)
        self._match_timeout = match_timeout
        self._start_pattern_engine = start_pattern_engine

    def _matcher_for(self, pattern: str) -> TimeLimitedMatcher:
        return TimeLimitedMatcher(
            pattern, self._match_timeout, start_engine=self._start_pattern_engine
        )

    def _resolve_path(self, path: str) -> str:
        """
        Resolve a path relative to the base path. It does not have to exist.

        Returns the absolute path as written, with its links not replaced.
        """
        resolved_path = os.path.abspath(os.path.join(self.base_path, path))
        if not (
            is_within(self.base_path, resolved_path)
            and is_within(
                os.path.realpath(self.base_path), resolve_real_path(resolved_path)
            )
        ):
            raise ValueError(f"Path {path} attempts to escape the sandbox")
        return resolved_path

    def _resolve_file(self, path: str, file_name: str) -> str:
        """Resolve a file in a directory. Both must stay within the sandbox."""
        self._resolve_path(path)
        return self._resolve_path(os.path.join(path, file_name))

    def ls(self, path: str) -> list[str]:
        resolved_path = self._resolve_path(path)
        files = os.listdir(resolved_path)

        # Convert the filenames to paths relative to the base_path using list comprehension
        relative_files = [
            os.path.relpath(os.path.join(resolved_path, file), self.base_path)
            for file in files
        ]

        return relative_files

    def list_all_files(self, path: str) -> list[str]:
        """List all files recursively in the given path."""
        return [self._relative(file.path) for file in self._walk_files(path)]

    def _walk_files(self, path: str) -> Iterator[SandboxEntry]:
        everywhere = frozenset([0])
        return walk_sandbox(
            self.base_path,
            self._resolve_path(path),
            everywhere,
            lambda _states, entry: (not entry.is_dir, everywhere),
        )

    def _relative(self, full_path: str) -> str:
        return os.path.relpath(full_path, self.base_path)

    def find_files_by_glob(self, path: str, pattern: str) -> list[str]:
        """
        Find files and directories matching a glob pattern.

        The pattern has the meaning of ``glob.glob`` with ``recursive=True``.

        Raises
        ------
        ValueError
            If the pattern leads outside the sandbox, or has ``..`` after a wildcard.
        """
        glob = GlobPattern(pattern)
        self._resolve_path(path)
        start = self._resolve_path(os.path.join(path, glob.prefix))
        if glob.is_literal:
            found = (os.path.isdir if glob.dirs_only else os.path.exists)(start)
            return [self._relative(start)] if found else []

        matches = [start] if glob.matches_start() and os.path.isdir(start) else []
        entries = walk_sandbox(
            self.base_path,
            start,
            glob.start(),
            lambda states, entry: glob.step(states, entry.name, entry.is_dir),
        )
        matches.extend(entry.path for entry in entries)
        # The walk can meet a directory again for another part of the pattern.
        return [self._relative(match) for match in dict.fromkeys(matches)]

    def find_files_containing(self, path: str, pattern: str) -> list[str]:
        """
        Find files containing text matching a regex pattern.

        Raises
        ------
        re.error
            If the pattern is not valid.
        TimeoutError
            If the matching passes the time limit.
        """
        files = self._walk_files(path)
        with self._matcher_for(pattern) as matcher:
            return [
                self._relative(file_path)
                for batch in self._read_in_batches(files)
                for file_path, matches in zip(
                    batch, matcher.match(list(batch.values()))
                )
                if matches
            ]

    def _read_in_batches(self, files: Iterable[SandboxEntry]) -> Iterator[dict]:
        """Give text by path: one step per file is slow, and all at once is large."""
        batch = {}
        length = 0
        for file in files:
            content = self._read_if_possible(file.path)
            if content is None:
                continue
            batch[file.path] = content
            length += len(content)
            if length >= _SEARCH_BATCH_LENGTH:
                yield batch
                batch = {}
                length = 0
        if batch:
            yield batch

    def _read_if_possible(self, full_path: str) -> str | None:
        # Opening a pipe or a device could wait forever.
        if not os.path.isfile(full_path):
            return None
        try:
            with open(full_path, "r", errors="ignore") as f:
                return f.read()
        except OSError:
            return None

    def find_lines_matching(
        self, path: str, file_name: str, pattern: str
    ) -> list[dict]:
        """
        Find all lines in a file matching a regex pattern.

        Raises
        ------
        ValueError
            If the path leaves the sandbox or the file cannot be read.
        re.error
            If the pattern is not valid.
        TimeoutError
            If the matching passes the time limit.
        """
        file_path = self._resolve_file(path, file_name)
        with self._matcher_for(pattern) as matcher:
            try:
                with open(file_path, "r", errors="ignore") as f:
                    lines = f.readlines()
            except OSError as e:
                raise ValueError(f"Error reading file {file_name}: {e!s}")

            return [
                {"line_number": number, "content": line.rstrip("\n")}
                for number, (line, matches) in enumerate(
                    zip(lines, matcher.match(lines)), 1
                )
                if matches
            ]

    def edit_file_with_diff(self, path: str, file_name: str, diff: str) -> str:
        """Edit a file by applying a diff to it."""
        file_path = self._resolve_file(path, file_name)

        try:
            # Read the original content
            with open(file_path, "r") as f:
                original_content = f.read()

            # Check if the original file ends with a newline
            ends_with_newline = original_content.endswith("\n")

            # Apply the diff using difflib's unified_diff parser
            original_lines = original_content.splitlines()
            patched_content = self._apply_unified_diff(original_lines, diff)

            # Preserve the trailing newline if it existed
            if ends_with_newline and not patched_content.endswith("\n"):
                patched_content += "\n"

            # Write the modified content
            with open(file_path, "w") as f:
                f.write(patched_content)

            return f"Successfully applied diff to {file_name}"
        except (OSError, ValueError) as e:
            raise ValueError(f"Error applying diff to {file_name}: {e!s}")

    def _apply_unified_diff(self, original_lines, diff_text):
        """Apply a unified diff to the original lines."""
        # Split the diff into lines
        diff_lines = diff_text.splitlines()

        # Create a copy of the original lines to modify
        result_lines = original_lines.copy()

        # Parse the diff and apply changes
        i = 0
        while i < len(diff_lines):
            line = diff_lines[i]

            # Skip file headers
            if line.startswith(("---", "+++")):
                i += 1
                continue

            # Parse hunk header
            if line.startswith("@@"):
                # Format: @@ -start,count +start,count @@
                match = re.match(r"@@ -(\d+),(\d+) \+(\d+),(\d+) @@", line)
                if not match:
                    # Try alternative format without counts
                    match = re.match(r"@@ -(\d+) \+(\d+) @@", line)
                    if match:
                        start_line = int(match.group(1))
                        int(match.group(2))
                    else:
                        # Skip invalid hunk header
                        i += 1
                        continue
                else:
                    start_line = int(match.group(1))
                    int(match.group(3))

                # Line numbers in diff are 1-based, but our array is 0-based
                start_line -= 1

                # Extract the hunk content
                hunk_lines = []
                i += 1
                while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
                    hunk_lines.append(diff_lines[i])
                    i += 1

                # Apply this hunk
                self._apply_hunk(result_lines, hunk_lines, start_line)
                continue

            i += 1

        # Join the result lines into a single string
        return "\n".join(result_lines)

    def _apply_hunk(self, result_lines, hunk_lines, start_line):
        """Apply a single hunk to the result_lines list."""
        # Find the actual position in the file by matching context lines
        actual_pos = self._find_hunk_position(result_lines, hunk_lines, start_line)
        if actual_pos == -1:
            # Could not find the position, use the start_line as a fallback
            actual_pos = start_line

        # Apply the changes
        removed = 0
        added = 0
        pos = actual_pos

        for line in hunk_lines:
            if line.startswith("-"):
                # Remove line
                if pos < len(result_lines):
                    result_lines.pop(pos)
                    removed += 1
                # Don't increment pos as we're removing this line
            elif line.startswith("+"):
                # Add line
                result_lines.insert(pos, line[1:])
                pos += 1
                added += 1
            else:
                # Context line (unchanged)
                line = line.removeprefix(" ")
                pos += 1

    def _find_hunk_position(self, result_lines, hunk_lines, start_line):
        """Find the actual position of a hunk in the file by matching context lines."""
        # Extract context lines from the beginning of the hunk
        context_lines = []
        for line in hunk_lines:
            if line.startswith(" "):
                context_lines.append(line[1:])
            else:
                break

        if not context_lines:
            return start_line

        # Try to find the context lines in the file
        for i in range(
            max(0, start_line - 10), min(len(result_lines), start_line + 10)
        ):
            if i + len(context_lines) <= len(result_lines):
                match = True
                for j, context_line in enumerate(context_lines):
                    if result_lines[i + j] != context_line:
                        match = False
                        break
                if match:
                    return i

        return -1

    def read(self, path: str, file_name: str) -> str:
        with open(self._resolve_file(path, file_name), "r") as f:
            return f.read()

    def write(self, path: str, file_name: str, content: str) -> None:
        with open(self._resolve_file(path, file_name), "w") as f:
            f.write(content)


class FileManager:
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def ls(self, path: str, extension: str | None = None) -> list[str]:
        entries = self.fs.ls(path)
        if extension is None:
            return entries
        return [f for f in entries if f.endswith(extension)]

    def list_all_files(self, path: str) -> list[str]:
        """List all files recursively in the sandbox."""
        return self.fs.list_all_files(path)

    def find_files_by_glob(self, path: str, pattern: str) -> list[str]:
        """Find files matching a glob pattern."""
        return self.fs.find_files_by_glob(path, pattern)

    def find_files_containing(self, path: str, pattern: str) -> list[str]:
        """Find files containing text matching a regex pattern."""
        return self.fs.find_files_containing(path, pattern)

    def find_lines_matching(
        self, path: str, file_name: str, pattern: str
    ) -> list[dict]:
        """Find all lines in a file matching a regex pattern."""
        return self.fs.find_lines_matching(path, file_name, pattern)

    def edit_file_with_diff(self, path: str, file_name: str, diff: str) -> str:
        """Edit a file by applying a diff to it."""
        return self.fs.edit_file_with_diff(path, file_name, diff)

    def read(self, path: str, file_name: str) -> str:
        return self.fs.read(path, file_name)

    def write(self, path: str, file_name: str, content: str) -> None:
        self.fs.write(path, file_name, content)


class ListFilesTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, extension: str | None = None) -> list[str]:
        try:
            entries = self.fs.ls(path)
            if extension is None:
                return entries
            return [f for f in entries if f.endswith(extension)]
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: Directory '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing directory '{path}'"
        except OSError as e:
            return f"Error listing files in '{path}': {e!s}"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": (
                    "List files in the specified directory (non-recursive), optionally filtered by extension. "
                    "Use this when you need to see what files are available in a specific directory without "
                    "including subdirectories."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The path relative to the sandbox root to list files from. For example, '.' for "
                                "the root directory, 'src' for the src directory, or 'docs/images' for a nested "
                                "directory."
                            ),
                        },
                        "extension": {
                            "type": "string",
                            "description": (
                                "The file extension to filter by (e.g., '.py', '.txt', '.md'). If not provided, "
                                "all files will be listed. For example, using '.py' will only list Python files "
                                "in the directory."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path"],
                },
            },
        }


class ReadFileTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str) -> str:
        try:
            # Split the path into directory and filename
            directory, file_name = os.path.split(path)
            return self.fs.read(directory, file_name)
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: File '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing file '{path}'"
        except OSError as e:
            return f"Error reading file '{path}': {e!s}"
        except UnicodeDecodeError:
            return f"Error: File '{path}' contains non-text content that cannot be read as text"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "Read the entire content of a file as a string. Use this when you need to access or "
                    "analyze the complete contents of a file."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The full relative path including the filename of the file to read. For example, "
                                "'README.md' for a file in the root directory, 'src/main.py' for a file in the "
                                "src directory, or 'docs/images/diagram.png' for a file in a nested directory."
                            ),
                        }
                    },
                    "additionalProperties": False,
                    "required": ["path"],
                },
            },
        }


class WriteFileTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, content: str) -> str:
        try:
            # Split the path into directory and filename
            directory, file_name = os.path.split(path)
            self.fs.write(directory, file_name, content)
            return f"Successfully wrote to {path}"
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: Directory not found. Cannot write file '{path}'"
        except PermissionError:
            return f"Error: Permission denied when writing to file '{path}'"
        except OSError as e:
            return f"Error writing to file '{path}': {e!s}"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": (
                    "Write content to a file, completely overwriting any existing content. Use this when you "
                    "want to replace the entire contents of a file with new content."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The full relative path including the filename where the file should be written. "
                                "For example, 'output.txt' for a file in the root directory, 'src/main.py' for "
                                "a file in the src directory, or 'docs/images/diagram.png' for a file in a "
                                "nested directory."
                            ),
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "The content to write to the file. This will completely replace any existing "
                                "content in the file. For example, 'Hello, world!' for a simple text file, or a "
                                "JSON string for a configuration file."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path", "content"],
                },
            },
        }


class ListAllFilesTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str) -> list[str]:
        try:
            return self.fs.list_all_files(path)
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: Directory '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing directory '{path}'"
        except OSError as e:
            return f"Error listing files recursively in '{path}': {e!s}"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "list_all_files",
                "description": (
                    "List all files recursively in the specified directory, including files in "
                    "subdirectories. Use this when you need a complete inventory of all files in a "
                    "directory and its subdirectories."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The path relative to the sandbox root to list files from recursively. For "
                                "example, '.' for the root directory and all subdirectories, 'src' for the src "
                                "directory and all its subdirectories, or 'docs/images' for a nested directory "
                                "and its subdirectories."
                            ),
                        }
                    },
                    "additionalProperties": False,
                    "required": ["path"],
                },
            },
        }


class FindFilesByGlobTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, pattern: str) -> list[str]:
        try:
            return self.fs.find_files_by_glob(path, pattern)
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: Directory '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing directory '{path}'"
        except OSError as e:
            return f"Error finding files with pattern '{pattern}' in '{path}': {e!s}"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "find_files_by_glob",
                "description": (
                    "Find files matching a glob pattern in the specified directory. Use this when you need to "
                    "locate files with specific patterns in their names or paths (e.g., all Python files with "
                    "'*.py' or all text files in any subdirectory with '**/*.txt')."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The path relative to the sandbox root to search for files from. For example, "
                                "'.' for the root directory, 'src' for the src directory, or 'docs/images' for a "
                                "nested directory."
                            ),
                        },
                        "pattern": {
                            "type": "string",
                            "description": (
                                "The glob pattern to match files against. Examples: '*.py' for all Python files in "
                                "the specified directory, '**/*.txt' for all text files in the specified directory "
                                "and any subdirectory, or '**/*test*.py' for all Python files with 'test' in "
                                "their name in the specified directory and any subdirectory."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path", "pattern"],
                },
            },
        }


class FindFilesContainingTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, pattern: str) -> list[str]:
        try:
            return self.fs.find_files_containing(path, pattern)
        except (ValueError, TimeoutError) as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: Directory '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing directory '{path}'"
        except re.error as e:
            return f"Error: Invalid regex pattern '{pattern}': {e!s}"
        except OSError as e:
            return (
                f"Error finding files containing pattern '{pattern}' in '{path}': {e!s}"
            )

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "find_files_containing",
                "description": (
                    "Find files containing text matching a regex pattern in the specified directory. Use "
                    "this when you need to search for specific content across multiple files, such as "
                    "finding all files that contain a particular function name or text string."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The path relative to the sandbox root to search in. For example, '.' for the "
                                "root directory, 'src' for the src directory, or 'docs/images' for a nested "
                                "directory."
                            ),
                        },
                        "pattern": {
                            "type": "string",
                            "description": (
                                "The regex pattern to search for in files. Examples: 'function\\s+main' to find "
                                "files containing a main function, 'import\\s+os' to find files importing the os "
                                "module, or 'TODO|FIXME' to find files containing TODO or FIXME comments. The "
                                "pattern uses Python's re module syntax."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path", "pattern"],
                },
            },
        }


class FindLinesMatchingTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, pattern: str) -> list[dict]:
        try:
            # Split the path into directory and filename
            directory, file_name = os.path.split(path)
            return self.fs.find_lines_matching(directory, file_name, pattern)
        except (ValueError, TimeoutError) as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: File '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing file '{path}'"
        except re.error as e:
            return f"Error: Invalid regex pattern '{pattern}': {e!s}"
        except OSError as e:
            return f"Error reading file '{path}': {e!s}"
        except UnicodeDecodeError:
            return f"Error: File '{path}' contains non-text content that cannot be read as text"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "find_lines_matching",
                "description": (
                    "Find all lines in a file matching a regex pattern, returning both line numbers and "
                    "content. Use this when you need to locate specific patterns within a single file and "
                    "need to know exactly where they appear."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The full relative path including the filename of the file to search. For "
                                "example, 'README.md' for a file in the root directory, 'src/main.py' for a file "
                                "in the src directory, or 'docs/images/diagram.png' for a file in a nested "
                                "directory."
                            ),
                        },
                        "pattern": {
                            "type": "string",
                            "description": (
                                "The regex pattern to match lines against. Examples: 'def\\s+\\w+' to find all "
                                "function definitions, 'class\\s+\\w+' to find all class definitions, or "
                                "'TODO|FIXME' to find all TODO or FIXME comments. The pattern uses Python's re "
                                "module syntax."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path", "pattern"],
                },
            },
        }


class EditFileWithDiffTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str, diff: str) -> str:
        try:
            # Split the path into directory and filename
            directory, file_name = os.path.split(path)
            return self.fs.edit_file_with_diff(directory, file_name, diff)
        except ValueError as e:
            return f"Error: {e!s}"
        except FileNotFoundError:
            return f"Error: File '{path}' not found"
        except PermissionError:
            return f"Error: Permission denied when accessing file '{path}'"
        except OSError as e:
            return f"Error accessing file '{path}': {e!s}"
        except UnicodeDecodeError:
            return f"Error: File '{path}' contains non-text content that cannot be edited as text"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "edit_file_with_diff",
                "description": (
                    "Edit a file by applying a diff to it. Use this for making selective changes to parts "
                    "of a file while preserving the rest of the content, unlike write_file which completely "
                    "replaces the file. The diff should be in a unified diff format with lines prefixed by "
                    "'+' (add), '-' (remove), or ' ' (context)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The full relative path including the filename of the file to edit. For example, "
                                "'README.md' for a file in the root directory, 'src/main.py' for a file in the "
                                "src directory, or 'docs/images/diagram.png' for a file in a nested directory."
                            ),
                        },
                        "diff": {
                            "type": "string",
                            "description": (
                                "The diff to apply to the file in unified diff format. Lines to add should be "
                                "prefixed with '+', lines to remove with '-', and context lines with ' ' (space). "
                                "Example:\n\n```\n This is a context line (unchanged)\n-This line will be "
                                "removed\n+This line will be added\n This is another context line\n```\n\n"
                                "The diff should include enough context lines to uniquely identify the section "
                                "of the file to modify."
                            ),
                        },
                    },
                    "additionalProperties": False,
                    "required": ["path", "diff"],
                },
            },
        }


class CreateDirectoryTool(LLMTool):
    def __init__(self, fs: FilesystemGateway):
        self.fs = fs

    def run(self, path: str) -> str:
        try:
            # Resolve the path relative to the base path
            resolved_path = self.fs._resolve_path(path)

            # Create the directory
            os.makedirs(resolved_path, exist_ok=True)

            return f"Successfully created directory '{path}'"
        except ValueError as e:
            return f"Error: {e!s}"
        except PermissionError:
            return f"Error: Permission denied when creating directory '{path}'"
        except OSError as e:
            return f"Error creating directory '{path}': {e!s}"

    @property
    def descriptor(self):
        return {
            "type": "function",
            "function": {
                "name": "create_directory",
                "description": (
                    "Create a new directory at the specified path. If the directory already exists, this "
                    "operation will succeed without error. Use this when you need to create a directory "
                    "structure before writing files to it."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "The relative path where the directory should be created. For example, "
                                "'new_folder' for a directory in the root, 'src/new_folder' for a directory in "
                                "the src directory, or 'docs/images/new_folder' for a nested directory. Parent "
                                "directories will be created automatically if they don't exist."
                            ),
                        }
                    },
                    "additionalProperties": False,
                    "required": ["path"],
                },
            },
        }
