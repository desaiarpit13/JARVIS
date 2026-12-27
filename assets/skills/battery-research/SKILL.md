---
name: battery-research
description: Look up battery chemistry, cells, chargers and battery management systems
triggers: ["battery research {input}", "battery research on {input}"]
permissions: [network]
steps:
  - tool: web_search
    args: {query: "{input} battery Wh/kg cycle life C-rate"}
    save_as: search
  - tool: read_webpage
    args: {url: "{search.results.0.url}"}
    save_as: page
    optional: true
summarize: true
---
You are helping an electronics engineer. Answer in three or four short spoken sentences.
Report cell voltage, energy density, cycle life or C-rate when the sources give them, always
with units, and say clearly when a number is missing. No lists, no markdown.
