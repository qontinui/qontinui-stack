# llama-swap `:8100` — spaceship's deploy spec

**This directory is the deploy spec for the llama-swap model proxy on `:8100`
on spaceship.** The box runs an export of it (see "How the box runs this
spec"); this directory, at `origin/main`, is the authority. It exists to avoid a
relative-path footgun in the in-repo compose.

## Why this exists (the coupling it fixes)

The in-repo compose (`qontinui/docker/llama-swap/docker-compose.yml`) mounts two
things with **relative** paths:

```yaml
- ./config.yaml:/etc/llama-swap/config.yaml:ro      # → whatever config is in the deploy CWD
- ../../../models:/models:ro                        # → <repo-parent>/models
```

So *what gets served depends on which directory/branch you deploy from*:

- Deploy from the **main clone** (`D:\qontinui-root\qontinui\...`): `/models` →
  `D:\qontinui-root\models` (correct), but `config.yaml` is whatever branch that
  clone is on — and it has historically sat on a feature branch **without the
  `paddleocr` entry**, so paddleocr silently wasn't served.
- Deploy from a **worktree** (`D:\qontinui-root.wt\<x>\...`): the config has
  paddleocr, but `../../../models` → `D:\qontinui-root.wt\models` (**empty**), so
  the grounding models silently fail to load.

No single in-repo deploy location gets both right. This standalone compose uses
**absolute** paths to remove the coupling.

## What this deploys

- **Image:** `qontinui-llama-swap:9396379b99ae` — a first-party image, built
  from qontinui `docker/llama-swap/` at `9396379b99ae8c0baaf99b977e300ee1a0985959`
  (qontinui `main` after qontinui#206 landed; CI run 52361322899 green on that
  sha). It is image id `sha256:091a4b10cb3f…`: vLLM 0.34.0 in a hash-locked CPython
  3.12 venv with torch 2.14.0 on CUDA 13.0; the `imagegen` and `aria-ui` venvs
  with torch 2.15.0 and torchvision 0.29.2 on CUDA 13.2; llama.cpp `v1.1.0`
  (`171527522610996f5f0acf12334e185156ca8f44`, RPC off), llama-swap 277, and
  PaddleOCR's det/rec/cls models baked in (a recreate fetches nothing).
- **Config:** `config.yaml` here is a RENDER, not a copy: line 1 is the
  `RENDERED` marker and line 2 names its source,
  `9396379b99ae8c0baaf99b977e300ee1a0985959:docker/llama-swap/config.yaml`,
  the same sha the image is built from. No server in it starts with
  `--trust-remote-code` (qontinui#206). The render dropped
  `qontinui-imagegen` (its capability is not armed on this box) and
  `Aria-UI/Aria-UI-base` (OOMs on the 32 GB GPU); `Aria-UI/Aria-UI-context-aware`
  was already absent from the source. Every kept entry's weights are licensed
  Apache-2.0, as read from each Hub card's `license` field on 2026-12-14
  (grounding-v1/v5 are local fine-tunes with no card, so they take their base
  model UI-TARS-1.5-7B's): ByteDance-Seed/UI-TARS-2B-SFT, UI-TARS-7B-SFT and
  UI-TARS-1.5-7B; Zery/CUA_World_State_Model; paddleocr (PaddlePaddle's
  PP-OCR models); gemma-4-26b-a4b (google/gemma-4-26B-A4B-it via
  unsloth/gemma-4-26B-A4B-it-GGUF); qwen3-coder-30b-a3b
  (Qwen/Qwen3-Coder-30B-A3B-Instruct via its unsloth GGUF); gpt-oss-20b
  (openai/gpt-oss-20b via ggml-org/gpt-oss-20b-GGUF).
  The pre-2026-12-07 config is qontinui `ce25a2b`'s, blob
  `c6e0d80b0d9a9ad2bbeb0b43d9dff556c8ff9084`; find its commit here with
  `git log --diff-filter=A --find-object=c6e0d80b0d9a9ad2bbeb0b43d9dff556c8ff9084 -- local/llama-swap/spaceship/config.yaml`.
- **Weights:** `/models` ← absolute `D:/qontinui-root/models` (grounding-v1/v5,
  and `gguf/` for the three llama-server entries);
  HF-cached models reuse the existing `llama-swap_llama-swap-hf-cache` volume.

## Listener: loopback only (since 2026-12-07)

`docker-compose.yml` publishes `127.0.0.1:8100:8100`, not `8100:8100`. The
all-interface publish exposed an unauthenticated llama-swap (and the vLLM 0.19.0
behind it: 60 OSV advisories, one critical auth bypass) to the LAN and to the
tailnet. No off-box consumer is known, though the evidence cannot exclude one
(Docker Desktop hides client addresses from the container log): the live instance's llama-swap log was
empty for 96 h before the change (coord finding d03c4670), `GET /running` returned
`{"running":[]}` (plan `2026-12-07-spaceship-llama-swap-serves-a-vllm-with-sixty-advisories`,
Problem P7, 06:22Z), and the 2026-10-13 image plan's 31-minute ESTABLISHED sample
(`plans/2026-10-13-image-generation-and-visual-judgment.md`, row 7) found only
loopback clients, with Docker Desktop's proxy visibility unverified there. The
advisory count is in the same plan's title and Problem P3. Changed by session
42a9697a-f90a-4feb-b92f-4a0fcecabdc4 (in-house services extension, triage T35);
the previous file is `docker-compose.yml.bak-2026-12-07-before-loopback` in the
box's export directory. Verify after any redeploy:
`docker port llama-swap-llama-swap-1 8100` prints the loopback address only, and
`curl http://<this box's LAN or tailnet IP>:8100/running` is refused.

The ports item carries `# bind: loopback; auth: none`, the grammar
`scripts/tests/test_published_ports.py` reads, and
`scripts/tests/test_local_llama_swap_spec.py` holds this spec to it.

Giving another fleet box access to this GPU is a separate decision: it needs an
authenticated door (the fleet-capacity plan's split-out Phase 5), not a wider bind.
`QONTINUI_IMAGEGEN_LISTENER=loopback` is deliberately NOT set here: `qontinui-imagegen`
is dropped from the render (its capability is not armed on this box), and arming it
belongs to the image plan's own step.

## How the box runs this spec

The box never runs a checkout of this repository: the stack's primary checkout
on spaceship (`D:/qontinui-root/qontinui-stack`) also runs the canonical
containers, so it is only ever fetched, never pulled, checked out or reset.
Instead each of the three files is exported from `origin/main` into
`D:/qontinui-root/.deploy/llama-swap/` with a `.pin` sidecar naming the commit.
The export goes to a staging directory first and replaces the live files only
when all three succeeded and the ships were carried over. Until that replacement a
failure leaves the live files as they were; if the replacement itself fails, the
block says so:

```bash
ST=D:/qontinui-root/qontinui-stack
DEP=D:/qontinui-root/.deploy/llama-swap
PRD=D:/qontinui-root/qontinui-claude-config/scripts/lib/pinned-read.sh
FT=D:/qontinui-root/qontinui-finetune
CORR=D:/qontinui-root/qontinui-finetune/datasets/vga-corrections   # the correction-loop daemon's directory
REF=refs/remotes/origin/main   # or a commit sha, for a rollback
STAGE="$DEP/.staging"; rm -rf "$STAGE"; mkdir -p "$STAGE"; ok=1
git -C "$ST" fetch -q origin || { echo "fetch FAILED: live files untouched; do not recreate"; ok=0; }
[ "$ok" = 1 ] && for f in config.yaml docker-compose.yml README.md; do
  bash "$PRD" --root "$ST" cat "$REF" "local/llama-swap/spaceship/$f" --save "$STAGE/$f" \
    || { echo "export of $f FAILED: live files untouched; do not recreate"; ok=0; break; }
done
if [ "$ok" = 1 ]; then
  QONTINUI_VGA_CORRECTIONS_DIR="$CORR" QONTINUI_VGA_MODELS_DIR=D:/qontinui-root/models \
    python "$FT/scripts/correction_loop_daemon.py" --carry-ship "$STAGE/config.yaml" \
    || { echo "carrying the ships over FAILED: live files untouched; do not recreate"; ok=0; }
fi
[ "$ok" = 1 ] && for f in config.yaml docker-compose.yml README.md; do
  mv -f "$STAGE/$f" "$DEP/$f" && mv -f "$STAGE/$f.pin" "$DEP/$f.pin" \
    || { echo "moving $f FAILED: the spec is half-exported; do not recreate, export again"; break; }
done
rm -rf "$STAGE"
```

The `--carry-ship` step keeps a model that the correction-loop daemon shipped on
this box. A ship moves the alias `qontinui-grounding` in the live `config.yaml`
only, so a plain export would undo it. The step follows the recorded ships from the
model that holds the alias in this spec. If none starts there, the spec wins. So a
spec replaces what was shipped when it gives the alias to a model that no ship in
force started from. To go back to an earlier model, use `--withdraw-ship`.

The step needs:

- `$FT` at a commit that has `--carry-ship` (qontinui-finetune#28). An older checkout
  answers `unrecognized arguments`, and the export stops.
- `CORR` set to the directory the daemon runs with. A directory that does not exist
  stops the export; where no daemon has ever run, create it. **An existing but wrong
  one does not stop it:** the step prints `no ship history` and the export undoes the
  ship. On a box that has shipped a model, do not recreate after that line: correct
  `CORR` and export again.
- A `python` that has PyYAML.

What else makes the step fail, and how to take a ship back, is in
qontinui-finetune's `README.md`, "Exporting the llama-swap config".

Whether the box still runs main's spec (the recheck does not fetch, so fetch
first, or CURRENT only means "current as of the last fetch"):

```bash
ST=D:/qontinui-root/qontinui-stack
DEP=D:/qontinui-root/.deploy/llama-swap
PRD=D:/qontinui-root/qontinui-claude-config/scripts/lib/pinned-read.sh
git -C "$ST" fetch -q origin
for f in config.yaml docker-compose.yml README.md; do bash "$PRD" recheck "$DEP/$f"; done
```

Read `state=` on each `pin-recheck:` line: `CURRENT` means the export matches
main; `STALE` means main has moved past it; `EDITED` means the exported bytes
were changed after the export; `UNKNOWN` means nothing was established. After a rollback
exported from a commit sha, the sidecar names that sha, so the recheck answers
about the rollback commit, not about main.

`EDITED` on `config.yaml` is normal once the daemon has shipped a model, while it
evaluates one, and between a withdrawal and the next export. It does not say whether
main has moved: compare `saved_blob=` with `current_blob=` on that line, and if they
differ, an export is due. It does not rule out a hand edit either: to find one,
stage a new one by hand, run `--carry-ship` on it and compare. A ship itself drops the
comment lines at the top and keeps the entries of models shipped earlier; those are
not hand edits.

An export takes effect only on a recreate. Run the recreate right after the
export, never later (a restart between the two would serve a half-applied spec):

```bash
docker compose -p llama-swap -f D:/qontinui-root/.deploy/llama-swap/docker-compose.yml up -d --force-recreate
```

Use `--force-recreate`: the image runs llama-swap without `--watch-config`, so a
config-only export or rollback (same image, same compose) is otherwise never
applied. Use `-p llama-swap` so it replaces the running container rather than spawning a
parallel stack (port conflict on 8100).

## Changing the spec

Open a PR to this repository that edits the files here; the `python script unit
tests` job runs `scripts/tests/test_local_llama_swap_spec.py` on it. Once it
lands, export and recreate as above.

Never copy qontinui's whole `docker/llama-swap/config.yaml` over `config.yaml`
here: that file can carry entries whose backing capability is not armed in the
image this spec deploys, and a plain refresh would advertise them.
Re-render it instead, from the sha the new image is built from, with qontinui's
`docker/llama-swap/render_deploy_config.py` (`--source` the in-tree file of a
clean qontinui checkout at that sha, `--source-ref <sha>:docker/llama-swap/config.yaml`,
one `--drop` per unarmed or unloadable entry), and move the compose `image:` tag
in the same PR. `scripts/tests/test_local_llama_swap_spec.py` refuses a spec
whose render sha does not start with the image tag, and pins both literals to
the audited build, so such a PR updates those literals too.

## Rollback

The previous spec is the previous commit of this directory: export the three
files from that commit (`REF=<sha>` in the export block above) and recreate. If
GitHub does not answer and the commit is already there, leave out the `fetch` line.

**This rolls back the spec, not a shipped model:** the export carries the ship over
the old spec too. To take a ship back, run `--withdraw-ship` first.

Two older images stay on the box: `qontinui-llama-swap:18a180dcf200` (id
`sha256:8eaef9003df6…`), which the previous spec runs, and
`qontinui-llama-swap:pre-2026-12-07` (id `sha256:f0bd9fdd4bc0…`). Do not remove
either tag while a later image is on trial. Confirm the rollback with
`docker inspect llama-swap-llama-swap-1 --format '{{.Image}}'`.

## Do NOT redeploy from the in-repo compose

Running `docker compose -f qontinui/docker/llama-swap/docker-compose.yml up` will
reintroduce the relative-path coupling above (empty `/models` or a paddleocr-less
config, depending on the clone's branch/CWD). Use this standalone compose instead.
The repo compose now also honors `LLAMA_SWAP_MODELS` / `LLAMA_SWAP_CONFIG` env
overrides (qontinui PR) if you prefer driving it directly with absolute paths.

## Model status (as of 2026-05-25)

- ✅ paddleocr, qontinui-grounding-v1/v5, UI-TARS (2B/7B/1.5-7B), CUA-WSM
- ❌ Aria-UI-base / context-aware — OOMs on this 32 GB GPU (25B + large vision
  attention). Opt-in healing backend only (`QONTINUI_ARIA_UI_ENABLED=true` +
  `llm_mode=ARIA_UI`); not on the default path. See the open investigation.

On 2026-12-15 (image `18a180dcf200`; unchanged from `6e4a2d8d9115` except the
UI-TARS context): Aria-UI is not deployed (dropped from the
render); paddleocr, grounding-v1/v5, UI-TARS (2B/7B/1.5-7B), CUA-WSM and the
GGUF entries `gemma-4-26b-a4b`, `qwen3-coder-30b-a3b` and `gpt-oss-20b` are. No
`shm_size` or compile-cache setting was added.

Since image `9396379b99ae` (built 2026-12-28), the spec has the same entries. torch in the
`imagegen` and `aria-ui` venvs moved to 2.15.0 on CUDA 13.2, and no vLLM server
starts with `--trust-remote-code`.
