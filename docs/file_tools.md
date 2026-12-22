# Example: File Tools

The file tools let a model work with files inside one directory, the sandbox. They are
reference implementations: use them directly, or adapt them.

Each tool takes a `FilesystemGateway`, which holds the sandbox and checks every path.

## Available Tools

| Class | Tool name | Purpose |
|-------|-----------|---------|
| `ListFilesTool` | `list_files` | List one directory, with an optional extension filter |
| `ListAllFilesTool` | `list_all_files` | List the files in a directory and its subdirectories |
| `ReadFileTool` | `read_file` | Read a file |
| `WriteFileTool` | `write_file` | Write a file and replace its content |
| `EditFileWithDiffTool` | `edit_file_with_diff` | Change parts of a file with a unified diff |
| `CreateDirectoryTool` | `create_directory` | Create a directory and its parents |
| `FindFilesByGlobTool` | `find_files_by_glob` | Find files and directories by path |
| `FindFilesContainingTool` | `find_files_containing` | Find files by content, with a regular expression |
| `FindLinesMatchingTool` | `find_lines_matching` | Find lines in a file, with a regular expression |

## Usage

```python
from mojentic.llm import LLMBroker
from mojentic.llm.gateways import OllamaGateway
from mojentic.llm.gateways.models import LLMMessage
from mojentic.llm.tools.file_manager import (
    FilesystemGateway,
    ReadFileTool,
    WriteFileTool,
)

broker = LLMBroker(model="qwen3:32b", gateway=OllamaGateway())

files = FilesystemGateway("./workspace")
tools = [ReadFileTool(files), WriteFileTool(files)]

messages = [
    LLMMessage(content="Create a file named 'hello.txt' with the content 'Hello, World!'")
]

print(broker.generate(messages, tools=tools))
```

## Security

### Paths

The gateway refuses a path that leads outside the sandbox. It checks the path as written, and
again after it follows the links in it. This includes paths of new files and folders. The
gateway raises `ValueError`, and the tool returns the error so that the model can read it.

Links that stay inside the sandbox work. The recursive searches treat links in this way:

- They skip a link that leads outside, leads nowhere or forms a cycle.
- They visit each directory once. Files in a linked directory have the path without the link,
  if the search finds that path too.

`list_files` shows the name of every entry, also of a link that leads outside. The target stays
closed.

The sandbox has these limits:

- The gateway checks a path and then uses it. Another process that can change the sandbox can
  put a link there between the two steps.
- A hard link to an outside file looks like any other file.

If untrusted processes can write to the directory, use the isolation of the operating system too,
such as a container.

### Globs

A glob has the meaning of `glob.glob` with `recursive=True`. The gateway raises `ValueError` for a
glob that leads outside the sandbox, and for one with `..` after a wildcard.

### Regular expressions

Regular expressions have the syntax of the `re` module. Some take a very long time to match, and
Python cannot interrupt a match in its own process. Each search thus starts a helper process,
which it ends when the search is done or passes its time limit.

A search can spend at most 1 second on its pattern. The time to read files and to start the helper
does not count. A search that passes the limit raises `TimeoutError`, and gives no partial result.
Change the limit for large directories:

```python
files = FilesystemGateway("./workspace", match_timeout=5.0)
```

A search blocks its thread, and other threads continue to run. In async code, call it with
`asyncio.to_thread`. `AsyncParallelToolRunner` runs the tools in worker threads for you.

The helper needs `sys.executable` to be a Python interpreter. Without one, such as in a frozen
application, the two search methods raise `ChildProcessError`. Such an application can pass its
own engine as `start_pattern_engine`. The engine must then enforce the limit.
