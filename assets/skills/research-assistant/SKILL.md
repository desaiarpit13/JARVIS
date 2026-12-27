---
name: research-assistant
description: Search the web, read the best result and summarise it
triggers: ["research {input}", "do some research on {input}", "do research on {input}"]
permissions: [network]
steps:
  - tool: web_search
    args: {query: "{input}"}
    save_as: search
  - tool: read_webpage
    args: {url: "{search.results.0.url}"}
    save_as: page
    optional: true
summarize: true
---
Answer in three or four short spoken sentences. Give the main finding first, then the most
useful number or fact, and say if the sources disagree. No lists, no markdown, no web addresses.
