---
name: notepad-writing
description: Compose a paragraph about a topic and write it in Notepad
triggers: ["draft {input}", "draft a note about {input}"]
permissions: [control]
steps:
  - tool: notepad_write_generated
    args: {topic: "{input}"}
---
The text is composed by the local model, typed into Notepad and read back. It is not saved
until you say "save it as" and a file name.
