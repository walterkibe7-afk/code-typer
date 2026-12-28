# Code Typer

Easiest: double-click `start.bat`. It runs the queue from this folder with a fresh
random seed and a shuffled file order on every run, so each run types the files in
a different order with different timing and typos. It loops forever: after a pass
completes, or if it fails mid-way, it starts the next random pass automatically.
Press Ctrl+C in the terminal to stop it.

From PowerShell:

```powershell
cd 'D:\Programs\AUTOMATION\code-typer'
python typer.py config.json --preview
python typer.py config.json
python typer.py config.json --random            # fresh seed + shuffled queue
python typer.py config.json --random --seed N   # replay a specific random run
python typer.py config.json --random --loop     # keep starting new random passes
```

The preview validates the queue and estimates its duration without changing the
workspace or opening VS Code. The run uses the original configured snippets and
source files in the three projects listed in `config.json`. It skips hidden
directories, dependencies, build output, media, non-source files, and empty files.
Project output is organized under `.workspace\projects` by project name; original
projects are not edited. Existing files in the output workspace that are in the
queue are overwritten when their turn starts.

The configured queue can take many days. Keep Windows awake and leave the terminal
running. Press Ctrl+C in the terminal to stop the loop; without `--loop` the queue
stops after one pass. Without `--random`, the run uses the fixed `typing.seed` from
`config.json`, so it repeats the same plan every time. Every run prints the seed it
used, so you can reproduce any shuffled run with `--seed N` (together with `--random`).
While looping, the same VS Code window is reused as long as its extension heartbeat
is alive; if the window is closed or stops responding, the next pass opens a new one.
Typing pauses for a mouse move at random intervals
of 7–10 seconds, then resumes; movements can be skipped if you are using the mouse.
Adjust `mouse.idle_min_ms` and `mouse.idle_max_ms` to change the interval, and
`typing.chars_per_second` and
`typing.burst_chars_per_second` in `config.json` to change the typing speed.
The typing window uses a separate VS Code profile to avoid interfering with
existing editor windows. If it fails to start, check `%TEMP%\code-typer\editor.log`.
If VS Code is being updated, finish the update and restart VS Code before retrying.
