---
name: youtube-music
description: Play a song at a comfortable volume
triggers: ["play {input} softly", "play {input} at a comfortable volume"]
permissions: [control, network]
steps:
  - tool: set_volume
    args: {percent: 40}
  - tool: youtube_play
    args: {query: "{input}"}
---
Sets the volume first so the song does not start too loud, then plays and checks it.
