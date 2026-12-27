---
name: desktop-control
description: Set up a quiet desk for focused work
triggers: ["focus mode", "start focus mode"]
permissions: [control]
steps:
  - tool: media_control
    args: {command: pause}
    optional: true
  - tool: mute
  - tool: set_brightness
    args: {percent: 60}
---
Pauses anything playing, mutes the speakers and sets a comfortable brightness.
Say "unmute" and "brightness full" to undo it.
