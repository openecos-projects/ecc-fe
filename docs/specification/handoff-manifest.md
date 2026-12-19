# ECC-FE Handoff Manifest

The handoff manifest is the contract between ECC-FE and whatever takes a
design next, such as ECC. A consumer reads this file and nothing else of an
ECC-FE project: not `ecc-fe.toml`, not `runs/`, not `merged_rtl.f`.

`ecc-fe handoff` writes it for one run:

```bash
ecc-fe handoff                         # handoff/<run-id>/handoff.json, RTL by reference
ecc-fe handoff --bundle -o ./export    # self-contained directory
ecc-fe handoff --run-id fast --allow-incomplete
```

## Output Directory

| File | Content |
| --- | --- |
| `handoff.json` | The manifest described below. |
| `design.f` | Filelist for Slang and Verilator with `+incdir+`, `+define+`, `-y`, `+libext+`, `-GNAME=value` from `design.parameters`, then the sources. |
| `standalone_check.log` | Output of the standalone elaboration, when it ran. |
| `rtl/` | Only with `--bundle`: a copy of the sources and headers. |

The default directory is `handoff/<run-id>` in the project (`handoff/` in a
direct workspace); `--output` chooses another.

## What Is Handed Off

Only the user's design.

- An RTL project hands off everything its filelist names.
- A CPU project hands off the CPU: the content of the CPU filelist, with the
  CPU top as `design.top`. The SoC harness the CPU is simulated in is a
  simulation environment; it is counted under `excluded` and not listed.

The design is read from the filelist it was created with, using the same
parser as the flow. Three things the frontend does implicitly are written out
so that a consumer needs no knowledge of them:

- the directory of every source and every listed header is an include
  directory, in addition to the `+incdir+` entries;
- headers are found by following `` `include `` from the sources through the
  include directories, whether or not the filelist names them;
- library directories and suffixes (`-y`, `+libext+`).

For a literal include, Slang looks beside the including file first, while
Verilator searches the ordered include directories. If the local file and
the first directory match resolve to different files, handoff fails with
`handoff_inputs_unavailable` and names both paths. This conservative check
also covers inline directives, nested includes, conditional branches and library sources.
The importer copies resolved files under a new root. Handoff rejects literal
matches that depend on absolute names, symlink aliases or paths that leave
that root. Relative paths between exported directories remain valid.

For nonliteral include names, handoff requests Slang's active include dependencies
with both lookup orders. It checks that the dependency sets agree, that the run
tracked the selected files, and that parsing a relocated copy finds the same
dependencies. A missing dependency report prevents handoff. This input check
also applies with `--no-check`, which skips standalone elaboration.

For ECC import, list the required library files explicitly in the original
filelist and rerun the flow. The pinned ECC importer rejects `-y` directories.

## Readiness

The recorded steps and tools must match the ordered flow for the run's
design and simulation settings. A complete handoff requires a successful
result and verifiable input and output fingerprints for each step. This
also applies to runs merged for coverage. Use `run --rerun` to regenerate
missing provenance in legacy runs. An unsuccessful freshness inspection
blocks a complete handoff.

Before publishing a complete manifest, ECC-FE checks freshness again and
compares the exported RTL, headers, library files, filelist and SDC with the
inputs captured for export. This also applies without an approval policy and
with `--no-check`. Later changes to files outside the workspace lock are
still possible. Consumers should verify the recorded digests at import.

| Error | Meaning |
| --- | --- |
| `handoff_not_ready` | A step failed, has not run, or is stale; or a CPU was simulated on a selection of its test suite and not all of it (`sim.cases` is not `all`). `blockers` lists them. |
| `handoff_design_incomplete` | The design as described does not elaborate standalone; see `standalone_check.log`. |
| `handoff_inputs_unavailable` | The recorded filelist or a file it lists is missing. |
| `handoff_clock_port_not_found` | The clock named for the design is not an input of `top`. `inputs` lists the inputs. |
| `handoff_clock_port_ambiguous` | No clock is named and several inputs of `top` look like one. `candidates` lists them. |

Both clock errors are fixed by naming the clock: `handoff --clock <port>`.

`--allow-incomplete` writes the manifest anyway, with `flow.status` set to
`incomplete` and the reasons in `flow.blockers`. A consumer must check
`flow.status`.

The standalone check (`--check`, on by default) runs slang on exactly what
the manifest lists: the files, include and library directories, defines and
parameter overrides, plus the frontend conventions below, with the design's
own top. Inside the flow a CPU is only ever elaborated together with its
harness; this is what shows that it also stands alone. It is `skipped` when
slang is not installed or with `--no-check`.

### Project requirements

The optional `[handoff]` table in `ecc-fe.toml` is read at export time,
including for a direct `--workspace` inside a project. Each setting is optional.

| Setting | Meaning |
| --- | --- |
| `min_line`, `min_toggle` | Minimum percentage from 0 to 100 of measured design points. Line includes branches. A required metric with no points fails. |
| `merge_runs` | Unique earlier run names, oldest first. By default only the current run contributes. All runs must pass the verification requirements and agree on design inputs, ownership and points. |
| `fail_on_regression` | Require a baseline in `merge_runs` and reject any decrease in either metric from the first run to the current run alone. |
| `required_cases` | Exact passing case names, including expanded seeds. |
| `require_difftest` | Defaults to false. Require a full `cpu_tests` run with successful differential comparison for every reported case. Pair with `required_cases` to pin the program list. |
| `require_strict` | Require RTL verification with `testbench.strict`. |
| `require_plan` | Require a passing functional coverage plan. |
| `allow_waivers` | Set to false to reject waived functional goals. Defaults to true. |
| `require_approvals` | Verify all supported waivers against an external decision ledger. Defaults to false. Does not override other gates. |
| `external_checks` | Unique check names (same syntax as run IDs). A nonempty list requires `require_approvals=true` and a passing, approved report for each check on the exported run. |
| `require_standalone` | Require successful standalone elaboration, including when the tool is missing or the caller requests `--no-check`. |

A failed verification gate returns `handoff_not_ready` and retires an earlier
manifest for this workspace at the selected destination. With
`--allow-incomplete` the export records the blockers instead. Check the
command result and `flow.status` before consuming the manifest.

Every CPU handoff requires a passing `cpu_tests` report with unique case names.
For programs built from source, the recorded selection must be in `all` mode
and match both the simulation report and the executed cases. For prebuilt
images, the full image selection must be nonempty and match the reported
case names and paths. These checks apply even without a project policy.

With `require_difftest`, every case must also have enabled comparison,
passed status, no first mismatch and integer counts satisfying
`0 < compared <= commits`. The difference must equal the sum of the positive
integer counts in `metrics.difftest.skipped`. Only boot code (`boot`) and
serial output stores (`uart`) are accepted for strict handoff. Rerun an older
report if any exclusions lack reasons. The CPU driver must receive one absolute `--ref`
path. The reference and selected C++ sources must match the SHA-256 digests
recorded before simulation. Each case must report `register_round_trip=true` from
the driver's PC, GPR and mstatus probe. Rerun older simulations without this evidence.
The `reference` object records the reference `sha256`, `isa`, `abi`, program
`march` and `mabi`. External reference declarations also bind the sidecar file
by `reference_manifest_sha256`. Handoff rechecks these inputs.
The manifest records `cases`, `commits`, `compared`, the aggregated `skipped` counts, `reference_sha256` and
`harness_sha256` under `flow.handoff_policy.evidence.difftest`. With coverage
thresholds or merged runs, each entry of `flow.handoff_policy.evidence.trend`
carries its own `difftest` evidence. Some commits may be excluded by the
adapter, so the two instruction counts can differ.

#### Approval evidence

In approval mode the full flow must be successful, current and fingerprinted.
The caller must protect the policy, run artifacts, environment and ledger.
ECC-FE trusts the issuing system to authenticate reviewers, maintain grants
and verify the origin and meaning of third-party results. This is not a
signature verifier. Local history, project-supplied reviewer labels and
diagnostic exports are not proof of approval.

Before writing a complete manifest in approval mode, ECC-FE checks the
policy and approval evidence again after standalone elaboration. An expired
decision, changed ledger digest, modified external report or changed binding
blocks export. Retry handoff against the current evidence.

An unmatched Review waiver requires complete structural and crossing analysis
in approval mode. If coverage is incomplete, restore the checks or review and
remove obsolete waivers. Projects without unmatched waivers retain the normal
optional tool behavior.

`flow.handoff_policy.evidence.approvals` (or `evidence.approvals` on a blocked
request) contains:

- `bindings`: run IDs to SHA-256 digests of export inputs, effective clock and
  constraints, tool identities, project handoff requirements and recorded flow
  signatures/output hashes. The current run also binds all merged run digests.
  These are local, path-sensitive identities, not portable design IDs.
- `requests`: exact `run`, `scope` (design top), `binding`, `rule`, `target`,
  `rule_version`, `evidence` and their context-specific `fingerprint`.
  Internal rules are `review:<category>` (issue fingerprint), `functional`
  (goal), `lint:file` (whole waiver file) and `lint:<disabled-rule>`.
  Internal versions are step tool fingerprints, including runner sources;
  `output_fingerprint` identifies the recorded step output. Merged runs
  require separate decisions for their own waivers.
- `approved`: matched requests plus `owner`, `reviewer`, `reason` and `expires`.
  `ledger_sha256` identifies the exact ledger read when requests exist.
  `failures` must be empty for complete handoff.

Each external report is a regular, non-symlinked project file at
`evidence/<run>/<name>.json`. Required nonempty string fields are `rule` (the
configured name), `rule_version`, `scope`, `binding`, `tool`, `tool_version`,
`status` (must be `pass`) and `result` (inline check output). The request rule
is `external:<name>`; it carries the tool, version and full-file `report_sha256`.
Changing even formatting requires reapproval. A missing report still returns
the binding needed by the external checker.

`ECOS_FE_APPROVALS` names an absolute JSON file outside the project. It contains
`schema_version: 1`, `grants` (exact `reviewer`, `rule`, `scope` triples) and
`approvals` (one decision per `fingerprint`, with the four fields above).
The reviewer must differ from the owner and hold a current grant. Expiration
is exclusive and requires a timezone-aware ISO 8601 timestamp. Check at export
time; rerun handoff to evaluate revocation or expiration again.
See the [worked example](../ecc-fe-cli.cn.md#交接审批与外部检查).

## Schema (version 1)

Top-level fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1`. A consumer must refuse a version it does not know. |
| `kind` | string | `ecc-fe-handoff`. |
| `generator` | object | `name` (`ecc-fe`) and `version`. |
| `created_at` | string | UTC, ISO 8601. |
| `source` | object | `project`, `run`, `workspace` the manifest was made from. Informational. |
| `design` | object | See below. |
| `constraints` | object | `sdc`: `null`, or `path` and `sha256` of the timing constraints handed off with the design. See below. Absent in manifests written before it was added. |
| `rtl` | object | See below. |
| `excluded` | object | What was left out and why; `soc_harness` for a CPU project. |
| `standalone_check` | object | `status` (`pass`, `fail`, `skipped`), and `tool`, `errors`, `log`, `defines` or `reason`. |
| `flow` | object | See below. |
| `tools` | object | Each tool used by the flow has a `path` and `version`. When simulation uses Verilator, `tools.verilator.build_tools` can also record `cxx` and `make`, each with its own `path` and `version`. |
| `conventions` | object | `frontend_defines` (`["SYNTHESIS"]`) and `default_timescale` (`1ns/1ps`): what the frontend added when it compiled the design. |

`design`:

| Field | Meaning |
| --- | --- |
| `name` | Design name. |
| `kind` | `rtl` or `cpu`. |
| `top` | Top module of what is handed off. |
| `clock_port` | Clock input of `top`, or `null` when there is none or it is not known. |
| `clock_port_source` | `parameter` (named with `init --clock` or `handoff --clock`), `detected` (the only clock-named input of `top`), `none` (the design has no clock), or `null` (not known). |
| `frequency_mhz` | Target clock frequency. |
| `parameters` | Top-level parameter overrides, `NAME=value`. |
| `sdc` | Always `null` in version 1. Constraints are described by the top-level `constraints`. |

The clock is decided by one rule, at `init` and again at `handoff`:

1. A port named with `handoff --clock`, else with `init --clock`, must be an
   input of `top` (`parameter`).
2. Otherwise the only input named like a clock is taken (`detected`):
   `clk`, `clock`, `clk_i`, `clk_in`, `i_clk` or `in_clk`, in any case.
3. Several clock-named inputs are an error (`handoff_clock_port_ambiguous`).
4. Otherwise, when an input still has `clk` or `clock` in its name, such as
   `wb_clk_i` or `HCLK`, it may be a clock: the clock is left open (`null`)
   and a `handoff_issue` warning `clock_port_unknown` names those inputs.
5. Otherwise the initial assumption is a clockless RTL design (`none`).
   A successful standalone elaboration also checks this claim against the
   exported RTL. Edge controls or an unresolved clock prevent a complete
   handoff. Use `--clock` to select the primary input. Skipping elaboration
   skips this check. A clockless export reports `no_clock_port`.

`null` also stands for what cannot be told at all: the ports of `top` could
not be read, or a CPU has no single clock-named input. In a CPU project the
project's clock names the SoC harness port, so only `handoff --clock` names
the CPU's. A consumer must not treat `null` as `none`.

`constraints`:

The handoff passes the timing file through unchanged. The file is
the one given to `handoff --sdc <file>`, otherwise the run's `design.sdc`
parameter (a path relative to the project is resolved from it). `sdc.path` is
absolute, or `constraints/<file name>` beside the manifest in a bundle.
The bundle may prefix the file name with a number to avoid an existing file.
Always use the recorded path. A new export retains the selected input, edited
copies and unrelated files in the constraints directory.
`handoff` fails with `handoff_sdc_not_found` when the file named does not
exist. The CLI reports advisory `handoff_issue` records before the final
`handoff` result. They do not change the manifest or its readiness status.

- `ecc_timing_format` flags inputs outside ECC's five-string TOML
  [template](../../test/riscv/ysyx-timing.toml), including raw SDC scripts.
- `ecc_clock_unverified` means that the frontend could not read all the
  primary clocks as literal `create_clock -name NAME -period NS [get_ports PORT]`
  declarations, one per line. Options can appear in any order and may include
  a literal two-edge waveform. Simple quoted or braced words and
  `get_ports -quiet` are supported. No Tcl is evaluated.
- `ecc_clock_port_invalid` lists literal targets absent from the known
  top-level inputs, including targets after the first declaration. The input
  scan uses the frontend defines (including `SYNTHESIS`). This checks port
  membership only. It cannot establish clock usage or constraint coverage.
- `ecc_clock_mismatch` compares the first such declaration with
  `design.clock_port` and `design.frequency_mhz`. On successful timing import
  ECC uses the declared clock. Check the effective frequency in the import
  result. The consumer remains responsible for validating all constraints.

`rtl`:

| Field | Meaning |
| --- | --- |
| `bundled` | `true` when the files are in `rtl/` beside the manifest. |
| `root` | `rtl` when bundled, otherwise `null`. |
| `files` | Compilation units in order: `path`, `sha256`. |
| `headers` | Headers the design reads: `path`, `sha256`. |
| `incdirs`, `libdirs`, `libexts`, `defines` | As passed to the tools. |
| `filelist` | `design.f`. |
| `unresolved_includes` | `` `include `` names that could not be found: `include`, `from`. |
| `not_passed_on` | Filelist entries ECC-FE does not act on (tool options, other file types). |
| `source_filelist` | The filelist the design came from. Informational. |

Paths are absolute when `bundled` is `false`, and relative to the directory of
the manifest when it is `true`. A bundle keeps the directory layout below the
common directory of all inputs, so equally named files do not collide and
relative includes keep working.

`flow`:

| Field | Meaning |
| --- | --- |
| `status` | `complete` or `incomplete`. |
| `state` | The flow state as `ecc-fe status` reports it. |
| `blockers` | Why it is incomplete: `step`, `reason`. |
| `handoff_policy` | Optional project `requirements` and evaluated `evidence`. Coverage gates include the contributing runs, combined counts, individual trend and failures. Earlier blockers can leave evidence empty. |
| `steps` | Per step: `step`, `tool`, `state`, `stale`, `stale_reason`, `quality`, `score`, `signature`, `input_fingerprint`, `finished_at`. |
| `lint` | `status`, `errors`, `warnings`, `actionable_diagnostics`, `baseline_gate`, `new_warnings`; `null` without a lint result. |

`quality` and `score` are reported, not enforced: a step can succeed with
`quality` `blocked`. For a CPU project the lint counts cover the CPU together
with its harness, because that is what was linted.

## Compatibility

- Fields may be added within a schema version; a consumer ignores fields it
  does not know.
- Removing a field, or changing the meaning or type of one, raises
  `schema_version`.
