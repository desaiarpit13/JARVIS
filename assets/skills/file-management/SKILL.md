---
name: file-management
description: Find a file by name and open the folder that holds it
triggers: ["find and show {input}", "show me where {input} is saved"]
permissions: [control]
steps:
  - tool: search_files
    args: {query: "{input}"}
    save_as: found
  - tool: open_directory
    args: {path: "{found.folder}"}
---
Only looks in your own Desktop, Documents, Downloads, Pictures, Music and Videos folders.
It never moves, renames or deletes anything.
