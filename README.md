# Uasset-Diff

`Uasset-Diff` is a small Unreal-independent, read-only diff helper for `.uasset` files.

It does not modify assets and it does not require Unreal Editor. The current goal is practical review support:

- show package/header fields that can be read safely
- extract readable object paths and stable tokens from binary assets
- provide a rough text diff for Git
- provide simple Blueprint heuristics such as events, node types, and likely callable nodes

This is a heuristic tool, not a full Unreal serializer.

## What It Can Do

- Summarize a single `.uasset`
- Compare two `.uasset` files and print a readable text diff
- Surface Unreal object paths such as `/Game/...` and `/Script/...`
- Extract the package name map when offsets are readable
- Show simple Blueprint hints like:
  - events: `BeginPlay`, `Tick`, `ActorBeginOverlap`
  - node types: `K2Node_Event`, `K2Node_CallFunction`
  - callable hints: `PrintString`, `SetActorLocation`, `CreateWidget`
  - heuristic flows: `BeginPlay -> PrintString`
  - warnings: `contains disabled Blueprint nodes`

## What It Does Not Do

- No asset editing
- No full import/export table decoding
- No full Blueprint graph reconstruction
- No guaranteed compatibility with every UE4/UE5 version
- No perfect semantic understanding of custom serialized assets

When parsing fails or is incomplete, the tool falls back to best-effort header fields and embedded strings instead of silently returning nothing.

## Requirements

- Python 3.9+
- Windows if you want to use the included `uasset-diff.js` wrapper with TortoiseGit

The core script itself is plain Python and has no third-party dependencies.

## Quick Start

Clone the repo:

```powershell
git clone https://github.com/GuangminJu/Uasset-Diff.git
cd Uasset-Diff
```

Summarize one asset:

```powershell
python .\uasset_diff.py summary D:\Path\To\Asset.uasset
```

Verbose summary with low-level extracted lists:

```powershell
python .\uasset_diff.py summary --verbose D:\Path\To\Asset.uasset
```

Compare two assets:

```powershell
python .\uasset_diff.py diff D:\Path\Old.uasset D:\Path\New.uasset
```

## Example Output

```text
old: D:\Assets\BP_Old.uasset
new: D:\Assets\BP_New.uasset
file size: 30018 -> 25717
object_paths added (1):
  + /Game/BP_New
object_paths removed (1):
  - /Game/BP_Old
blueprint callable hints removed (1):
  - PrintString
blueprint heuristic flows removed (1):
  - BeginPlay -> PrintString
```

## Output Notes

If you see a line like this:

```text
... 156 more (showing 40/196)
```

it means the tool intentionally truncated a noisy list and only showed the first 40 items.

The goal is to keep the diff readable. The underlying asset still contains more extracted tokens, but printing all of them usually makes review worse.

By default, the summary output now hides low-value raw lists such as `tokens` and `name_map`. Use `--verbose` if you want the low-level extraction view.

## TortoiseGit Integration

The repository includes a simple wrapper script for TortoiseGit:

- [`uasset-diff.js`](./uasset-diff.js)

It converts both `.uasset` files into temporary text summaries and then opens them in `TortoiseGitMerge.exe` as a normal left/right text diff.

### Advanced Diff Settings

In TortoiseGit:

1. Open `Settings`
2. Go to `Diff Viewer` -> `Advanced`
3. Add an extension rule

Use:

Extension:

```text
.uasset
```

Program:

```text
wscript.exe "C:\Path\To\Uasset-Diff\uasset-diff.js" %base %mine //E:javascript
```

If you also want `.umap` to use the same viewer, add another rule with `.umap`.

### Notes

- `uasset-diff.js` expects `python` to be available in `PATH`
- it also expects TortoiseGitMerge at:

```text
C:\Program Files\TortoiseGit\bin\TortoiseGitMerge.exe
```

If your setup is different, edit the paths at the top of `uasset-diff.js`.

## Git Textconv Integration

You can also use the Python script directly through Git textconv:

```ini
[diff "uassettext"]
    textconv = python C:/Path/To/Uasset-Diff/uasset_diff.py summary
    binary = true
```

Then add an attributes rule:

```gitattributes
*.uasset diff=uassettext
```

## How The Blueprint Heuristics Work

The tool does not decode Blueprint graphs structurally. Instead, it scans readable binary strings and tries to recognize:

- known Blueprint events
- common node class names such as `K2Node_Event`
- common callable function names such as `PrintString`

From that it builds a rough flow summary such as:

```text
BeginPlay -> PrintString
```

This is useful for review, but it is only a best-effort guess.

When the tool sees Blueprint call nodes but cannot resolve the actual function target, it now reports that explicitly instead of inventing a likely flow:

```text
warnings:
  call-function nodes detected, but callable target could not be resolved
```

## Roadmap

- Better filtering of Blueprint metadata noise
- More stable callable-node detection
- Better handling of `.uexp` sidecar data
- Optional JSON output
- Better heuristics for DataAssets and DataTables

## License

No license has been added yet.
