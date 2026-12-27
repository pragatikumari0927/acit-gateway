# Optional development tools

A fresh clone can run the demo and tests with Python and uv. The Gateway has no dependency on an editor, coding agent, memory service or model.

## Files available in a clone

| Location | Purpose |
| --- | --- |
| [AGENTS.md](../AGENTS.md) and [QWEN.md](../QWEN.md) | Managed instructions followed by local project guidance |
| [Qwen skills](../.qwen/skills/) and [Grok skills](../.grok/skills/) | Shared ECC files plus tool-specific material. Each mirror lists its managed subset in `.ecc-managed` |
| [Skill lock](../skills-lock.json) | Source metadata for separately installed skills. It does not enumerate the contents of the two mirrors |
| [Grok configuration](../.grok/config.toml) and [hooks](../.grok/hooks/) | Local permissions and optional command hooks. Review before enabling them |
| [Pre-commit configuration](../.pre-commit-config.yaml) | Optional local hooks. The pinned tool versions differ from [CI](../.github/workflows/test.yml). Use the locked project environment to reproduce CI |

The six managed skills are `tdd-workflow`, `verification-loop`, `security-review`, `search-first`, `python-patterns` and `backend-patterns`. Qwen includes additional writing and simplification guidance. A difference outside the managed set can be intentional.

## Maintaining the mirrors

The canonical maintainer copy in `.agents/skills/`, ECC rules in `.agents/rules/ecc/` and Cursor settings in `.cursor/` are [ignored by Git](../.gitignore). The managed blocks in the root instructions assume these local files exist.

To compare the tracked copies from the repository root, use a shell with `diff`.

```sh
diff -u .grok/skills/.ecc-managed .qwen/skills/.ecc-managed
while read -r name; do
  diff -ru ".grok/skills/$name" ".qwen/skills/$name" || exit 1
done < .grok/skills/.ecc-managed
```

Only maintainers with a complete local source should run `bash scripts/sync-skills.sh`. The [script](../scripts/sync-skills.sh) stops when the source is missing. A partial source can prune previously managed folders. Review local changes before and after synchronization.

## Tool boundaries

The Grok command hook reads JSON with `jq` and uses substring matching. Its `nc` check also matches `uv sync`. A denial from that hook is a local tooling issue. The session and post-tool hooks call the optional `mempalace` executable and may index the working directory. Review their scope and data handling before enabling them.

The ignore files for each editor affect discovery. Keep private credentials outside tracked files and out of transcripts. Never send the local memory store or a database as a diagnostic attachment.
