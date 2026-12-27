---
name: system-monitoring
description: Report processor, memory, disk and battery state
triggers: ["system check", "check my system", "how is my computer doing", "system status"]
steps:
  - tool: system_status
---
Reads Windows counters. Changes nothing.
