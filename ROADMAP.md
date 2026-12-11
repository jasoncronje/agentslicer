# AgentSlicer roadmap

Findings from an independent review of AgentSlicer against OrcaSlicer (2026-11-30, at commit `55b08f8`, version 0.1.5 in `pyproject.toml`). Bugs and missing features are in one list, ranked by what to do first.

How the findings were checked:

- Everything comes from reading the code. Nothing was reproduced on a printer.
- Two items were checked against Orca v2.5.3's source: the Windows config checksum (item 12) and the AMS matching port (item 2).
- Items marked *unverified* are likely from the code but depend on printer or Orca behaviour that wasn't tested.

Ranking rule: things that can ruin or mis-start a print come first, then the owner's three priorities (items 6 to 8), then wrong answers and broken platforms, then the features most people will hit, then everything else.

## Tier 1: can ruin or mis-start a print

Fix these before adding features. All five were built on 2026-11-30; see each item's status.

### 1. `start_print` doesn't check the file matches the printer

- **Status:** done, merged 2026-11-30 (`1d29ff6`). Verified on the P2S on 2026-11-30: a real print started through it with the automatic AMS plan.
- **Type:** bug
- **Where:** `agentslicer/server.py`, `start_print`
- **Problem:** the sliced file's printer model and nozzle size are never compared with the real printer. A file sliced for a P2S with a 0.4 mm nozzle is sent to whichever Bambu printer is selected. Orca blocks this in its Print dialog.
- **Fix:** read `printer_model_id` and the nozzle diameter from the 3MF, compare with the printer's report (`nozzle_diameter`, model from the serial or Orca's config) and refuse on a mismatch.

### 2. `start_print` starts even when AMS matching has warnings

- **Status:** done, merged 2026-11-30 (`1d29ff6`). Override with `accept_ams_warnings=true` or by passing `ams_slots`.
- **Type:** bug
- **Where:** `agentslicer/server.py`, `start_print`; `agentslicer/bridge/ams.py`, `plan`
- **Problem:** the print is refused only when no spool of the right material is loaded. A colour far from the file's, two file colours mapped to one spool, or a spool under 10% all start the print, and the warning only arrives in the result. Orca's matching does the same mapping, but it shows it to the user before printing.
- **Fix:** when `plan` returns warnings, return them without starting, and require the caller to pass the mapping back (`ams_slots`) or an explicit `accept_ams_warnings=true`.

### 3. Negative and modifier parts print as solid plastic with `pack` or `placements`

- **Status:** done, merged 2026-11-30 (`176172d`). Tested with synthetic 3MFs only; a real 3MF with a negative part is still to be added to the smoke test.
- **Type:** bug
- **Where:** `agentslicer/slicer/layout.py`, `_read_3mf` (the `components` loop)
- **Problem:** every component of a 3MF object is merged into one mesh. Orca and Bambu Studio store negative parts, modifiers, support blockers and enforcers as components, with their type in `Metadata/model_settings.config` (`subtype`). They all become printed geometry.
- **Fix:** read each part's `subtype` and keep only `normal_part`. Refuse (or fall back to `arrange="orca"`) when an object has negative parts, since dropping them also changes the shape. Add a 3MF with a negative part to the smoke test.

### 4. A project 3MF's settings can silently override the chosen process profile

- **Status:** done, merged 2026-11-30 (`42d75d4`). Uses `different_settings_to_system`, then a diff against a known base, else applies nothing and says so.
- **Type:** bug
- **Where:** `agentslicer/slicer/orca.py`, `project_process_settings`
- **Problem:** the maker's changes are found by comparing against the profile the file names. When that profile isn't a Bambu system profile (a custom preset, or another brand's printer), there is nothing to compare with, so every Strength, Support and layer-height value in the file is carried over. Asking for 0.12 mm Fine can produce the file's 0.20 mm.
- **Fix:** use the file's own `different_settings_to_system` list and `inherits` to find what the maker changed. When neither resolves, carry nothing over and say so, instead of carrying everything.

### 5. `check_progress` can compare the camera against the wrong file

- **Status:** done, merged 2026-11-30 (`997b2a5`). Verified on the P2S on 2026-11-30: `check_progress` matched the job and the render lined up with the camera at layer 5. A 27-character job name was reported in full; longer names are untested, so a 16+ character prefix is accepted.
- **Type:** bug
- **Where:** `agentslicer/server.py`, `check_progress`; `agentslicer/slicer/orca.py`, `slice_models`
- **Problem:** it never checks that the printer is printing the file it was given. The sliced file is also named after the first model and overwritten on every slice, so re-slicing a model mid-print replaces the toolpaths being compared.
- **Fix:** compare the printer's `subtask_name` with the file and refuse on a mismatch. Give every slice a unique output name (timestamp or short hash), as previews already have.

## Tier 2: owner priorities, wrong answers, broken platforms

### 6. More printers than the P2S

- **Type:** feature (owner priority)
- **Problem:** only Bambu printers work (`VENDOR = "BBL"`), and only the P2S is tested. Known or likely breaks on other Bambu models:
  - `camera_frame` reads RTSPS on port 322. The A1 and P1 series send JPEG frames over their own protocol on port 6000, so the camera, the bed-empty check and `check_progress` won't work there (*unverified*).
  - The `project_file` start command (`url: ftp://...`) is the wire format captured from a P2S.
  - Two-nozzle printers (H2D) need a nozzle per filament in the mapping.
  - `check_progress` draws with the P2S lens and bed (item 24).
- **Build:** in this order:
  1. Verify each Bambu model (A1, A1 mini, P1S, X1C, H2D) end to end and record what was tested per model in the README.
  2. Add the port 6000 camera reader for A1 and P1.
  3. Capture each family's `project_file` payload from Orca as a fixture, like `orca-project_file-p2s.json`.
  4. Other brands (Klipper/Moonraker, OctoPrint, Prusa Connect): unpack their vendor profiles for slicing, then a second bridge for printing.

### 7. Multiple connected printers

- **Status:** mostly done, merged 2026-11-30 (`485d41c`): one monitor per printer, `slice(printer=...)`, `list_printers(status=true)`. Tested with fakes only, never with a second real printer. Left: filament defaults from what is loaded; `plate_layout` and `find_settings` don't take `printer`; cloud-bound printers still don't appear.
- **Type:** feature and bug (owner priority)
- **Where:** `agentslicer/server.py` (tool defaults, the `_monitor` global)
- **Problem:** every printer tool takes `printer`, but the rest assumes one P2S:
  - `list_profiles`, `find_settings`, `slice` and `plate_layout` default to P2S profiles whatever printer is chosen.
  - There is one background watcher. Starting monitoring on a second printer returns `already_running` for the first, and `start_print` on printer B reports printer A's monitor as its own.
  - Nothing shows all printers at once, so an agent can't pick the idle one or the one with the right filament loaded.
  - Only printers in Orca's LAN list are found; cloud-bound printers don't appear.
- **Build:**
  1. `slice(printer=...)` picks the machine profile from that printer's model and nozzle (`_machine_model` already resolves the model), and its filament defaults from what is loaded.
  2. One monitor per printer serial; `monitor_events` and `stop_monitoring` take `printer`.
  3. `list_printers` returns each printer's state, nozzle and loaded filaments.
  4. Item 1's match check, so a file can't go to the wrong printer.

### 8. AMS filament management

- **Status:** mostly built, merged 2026-11-30 (`362edec`): slicing with what is loaded (`slice(printer=...)`), a remaining-filament warning, `load_filament` / `unload_filament`, `ams_settings`, `ams_k_profile`, and library names in `set_ams_filament`. Verified on the P2S, read only: `slice(printer=...)` picked the 0.6 mm machine profile and the external TPU spool feeding the nozzle; `ams_settings` returned all five values; `ams_k_profile` answered with an empty list. Never sent to a printer: load, unload, changing a setting, selecting a K profile. Left: AMS drying (payload notes are in the task report: `ams_filament_drying` in Orca's `DevFilaSystemCtrl.cpp`), printers with more than one extruder, and the remaining-filament warning on a real low spool. Open choice: a tray set to a generic filament picks the system profile even when a user preset shares its filament id (the preset is listed under `also_matching`).
- **Type:** feature (owner priority, in progress)
- **Done:** `set_ams_filament` sets or clears what a slot or the external spool holds (commit `55b08f8`, released in 0.1.5), refusing RFID spools and busy printers.
- **Still missing:**
  - Load and unload a filament (heats and moves, so it needs the user's OK).
  - Slice with what is loaded: pick filament profiles and colours for `slice` from the AMS trays instead of passing them by hand.
  - Pressure advance (K) profile per slot, as Orca's slot editor offers.
  - AMS settings: read on insert, read on power-up, auto-refill from a matching spool.
  - Drying on AMS units that support it.
  - Remaining filament against the sliced job: warn when a spool won't finish the print, not only under 10%.
- **Also:** `start_print` should refuse on mapping warnings (item 2), and manual `ams_slots` must be right for AMS HT units (Tier 5).

### 9. User presets

- **Type:** feature (seen in real use)
- **Status:** built in commit `c0bd223` (2026-11-30). Not re-reviewed here.
- **Where:** `agentslicer/slicer/orca.py`, `_manifest` and `_profile_path` (system profiles only)
- **Problem:** custom filament, process and machine presets saved in Orca can't be listed or used. In real use an agent sliced with Generic PETG instead of the user's Overture PETG preset, and only re-applied the preset's changes as overrides after the user asked. That workaround is fragile: it depends on the agent noticing, reading the preset by hand and copying every changed value. `set_ams_filament` has the same limit, so a slot can't be set to a custom filament either.
- **Build:** the presets are plain JSON in Orca's data dir, `user/<account id or default>/{filament,process,machine}/*.json`, each with `inherits` naming a system profile.
  1. List them in `list_profiles`, marked as the user's, ahead of system profiles.
  2. Resolve them in `_profile_path` and `profile_value`, following `inherits` into the system tree, and pass them to the CLI (flattened to one file if the CLI can't resolve a user preset's parent itself).
  3. Use the account folder Orca is signed in to, falling back to `default`.
  4. In the skill: when the user names a filament or process, look for their own preset first, and say which profile was used in every slice result.
  5. Let `set_ams_filament` and AMS matching use a custom filament's id.

### 10. Follow the user's Orca choices instead of fixed defaults

- **Status:** mostly done, merged 2026-11-30 (`b73dcdb`). `slice`, `start_print`, `find_settings` and `plate_layout` follow Orca's saved choices and return a `used` block. A real default slice resolved every value from Orca. Left: `list_profiles` still filters on "P2S" by default; `compatible_printers_condition` is not evaluated; the camera plate check is skill wording for Supertack only; whether the P2S reads the plate marker itself is not checked.
- **Type:** bug (same family as item 9: the user's own setup is silently ignored)
- **Where:** `agentslicer/server.py`, the defaults of `slice`, `start_print`, `find_settings`, `plate_layout`, `list_profiles`
- **Problem:** the tools fall back to fixed values without saying so, although Orca's config already holds the user's choices:
  - **Bed type:** `slice` defaults to Supertack. Orca saves the plate the user last chose (`app.curr_bed_type`). A wrong plate type means wrong bed temperatures.
  - **Print options:** `start_print` hard-codes timelapse off and its own leveling and flow defaults. Orca saves the user's (`print.timelapse`, `print.bed_leveling`, `print.flow_cali`).
  - **Printer and nozzle:** the machine defaults to `Bambu Lab P2S 0.4 nozzle`, whatever is selected in Orca (`presets.machine`) or fitted to the printer.
  - **Filament:** omitted filaments become `Bambu PLA Basic`, whatever is loaded. A wrong type is refused at `start_print`; a wrong brand of the same type is not.
- **Fix:** default each of these from Orca's config or the printer's report, and return a `used` block in every slice and print result naming the machine, nozzle, process, filaments, bed type and print options, each marked as chosen by the caller or defaulted. The skill tells the agent to read that block back to the user before printing.
- **Bed plate cross-check by camera:** once the bed type defaults from Orca, have the agent confirm it against the camera. The agent already has to look at a frame before every print, so this is mostly skill wording.
  1. Take the frame before slicing, not only before printing: bed type sets the bed temperatures in the G-code, so a mismatch found later means a re-slice.
  2. Ask one question only: does the bed look like the plate the slice expects (yes / no / can't tell)? Supertack's bright blue is the reliable case. Don't try to tell look-alike plates apart (smooth PEI, engineering, third-party, double-sided).
  3. The camera never decides. If it agrees, carry on and say so. If it disagrees or can't tell (dark frame, colour cast, bed covered), ask the user.
  4. Give the skill a short description of each plate's look, and turn the chamber light on first.
  5. Check first whether the printer already does this: some Bambu models read the plate's marker and pause on a mismatch (step "Identifying build plate type"). Not checked for the P2S.

### 11. A project 3MF's own filaments and printer are ignored

- **Status:** done, merged 2026-11-30 (`b3f8454`). Checked with a real two-filament project: the refusal fires, and both the opt-out and a two-filament slice work. Known false alarm: that file names two filaments on its objects but its plate prints with one, so it was refused until given two profiles or `keep_model_filaments=true`. Left: `support_filament` and similar process-level filaments aren't counted as used.
- **Type:** bug (*unverified*)
- **Where:** `agentslicer/server.py`, `slice`; `agentslicer/slicer/orca.py`, `project_process_settings`
- **Problem:** only a project's process settings are read. Its filament list (how many, which materials and colours) and the printer it was made for are not. A four-colour MakerWorld file sliced with the default single PLA may come out in one colour or fail, and a file made for PETG is sliced as PLA, without a word.
- **Fix:** read the project's filaments and printer, return them as `model_wants`, and refuse or warn when the filament count or material differs from what `slice` was given. Test with a multi-colour project.

### 12. Printer tools likely fail on Windows

- **Status:** done, fixed 2026-11-30 (`63e55b4`). Not run on Windows.
- **Type:** bug (checked against Orca's source, not run on Windows)
- **Where:** `agentslicer/bridge/orca_printers.py`, `_load`
- **Problem:** on Windows, Orca appends a `# MD5 checksum ...` line to `OrcaSlicer.conf`. The plain `json.loads` rejects it, so every printer tool errors. CI doesn't catch it because the smoke test uses no printer.
- **Fix:** strip a trailing `# MD5 checksum` line before parsing. Add a fixture config with the checksum line to the smoke test.

### 13. Pause and resume

- **Status:** built, merged 2026-11-30 (`31c7979`). Verified on the P2S on 2026-11-30: pause at layer 9 gave `PAUSE`, resume continued the print, and each refused in the wrong state and resume refused without confirmation.
- **Type:** feature
- **Problem:** the only response to a suspected failure is `stop_print`, which can't be undone. An agent that isn't sure what it sees in the camera has no safe option.
- **Build:** `pause_print` and `resume_print` (Orca's `command_task_pause` / `command_task_resume`). Resume moves the printer, so it needs the user's OK like `start_print`. Update the skill: pause when unsure, stop when sure.

### 14. Parallel slices collide

- **Status:** done, merged 2026-11-30 (`997b2a5`): one scratch folder per slice, unique output names, `sliced/` pruned to the 50 newest.
- **Type:** bug
- **Where:** `agentslicer/server.py` (`WORK / "sliced"`, `WORK / "placed"`), `agentslicer/slicer/orca.py` (`orca.log`), `agentslicer/slicer/layout.py` (`write_placed` deletes every `*.stl`)
- **Problem:** two `slice` calls at once share one output folder, one log file and one `placed` folder that is wiped on each call. Agents do call tools in parallel.
- **Fix:** one working folder per slice. This also gives item 5 its unique file names.

### 15. HMS errors aren't explained

- **Status:** done, merged 2026-11-30 (`31c7979`). Verified on the P2S on 2026-11-30 with a live message ("Front door open").
- **Type:** bug
- **Where:** `agentslicer/server.py`, `_error_text`
- **Problem:** `error_text` only translates `print_error`. The `errors` list (HMS codes) is passed through raw, although the downloaded table already holds the `device_hms` texts. The MCP instructions say error codes are explained.
- **Fix:** build each HMS code from its `attr` and `code` fields and look it up in `device_hms`.

### 16. Multi-plate results are mixed and incomplete

- **Status:** done, merged 2026-11-30 (`ea618af`). Verified with a real two-plate slice (130 cubes): per-plate time, weight and parts, totals, and one plate view per plate.
- **Type:** bug, then feature
- **Where:** `agentslicer/slicer/orca.py`, `slice_info`
- **Problem:** time and weight are plate 1's, but the filament list adds every plate's entries. The previews returned with a slice are plate 1 only.
- **Fix:** report estimates per plate, plus totals. Return a plate view for each plate.

### 17. The CLI's `print` skips AMS matching

- **Status:** done, merged 2026-11-30 (`1d29ff6`), with `--accept-ams-warnings`.
- **Type:** bug
- **Where:** `agentslicer/bridge/bambu.py`, `main`
- **Problem:** `agentslicer-printer print` without `--ams-mapping` sends AMS on with an empty mapping. The MCP tool plans the mapping; the CLI doesn't.
- **Fix:** run `ams.plan` in the CLI path too, with the same refusal rules as item 2.

### 18. The skill promises things the tools don't do

- **Status:** done, merged 2026-11-30 (`31c7979`).
- **Type:** docs
- **Where:** `skills/agentslicer/SKILL.md`
- **Problem:** it mentions thin-wall checks in `analyze_print`, "`clear_error` with resume" and raw moves. None exist.
- **Fix:** remove them, or build them (resume comes with item 13).

### 18b. `start_print` can't print when the printer's FTPS upload freezes

- **Status:** proposal. Manual workaround documented in the skill ("Upload times out: send the file over HTTP instead").
- **Type:** feature
- **Where:** `agentslicer/bridge/bambu.py`, `print_file`, `upload`, `start_print`
- **Problem:** on a P2S (Dec 2026) the FTPS service on port 990 froze for over a week: TCP connects, the TLS handshake never answers, while MQTT and the camera keep working. `start_print` fails with a handshake timeout every time.
- **Fix (proposal):** when the upload times out, serve the file from a short-lived HTTP server on the LAN interface that reaches the printer, send `project_file` with that `http://` URL, wait for the printer's `GET`, then stop the server. Keep every check `start_print` runs today. Worked by hand 5 times on the P2S; untested on other models, and needs a clear error when a firewall blocks the download.

## Tier 3: the features most users will hit

### 19. Scale, mirror and orientation

- **Status:** done, merged 2026-11-30 (`449211e`): placements take `scale`, `mirror`, `rotate_x`, `rotate_y`; `plate_layout` and `pack` use the transformed sizes. Verified by real slices.
- **Type:** feature
- **Problem:** parts can only be moved in X/Y and rotated about Z. There is no scale, mirror, or choice of which face sits on the bed (only Orca's auto-orient).
- **Build:** add `scale`, `mirror` and a full rotation to `placements`; `layout.py` already transforms the meshes.

### 20. Assign filaments to parts

- **Status:** done, merged 2026-11-30 (`449211e`): a `filament` per placement, written as a 3MF with per-object extruder. Verified by a real two-filament slice through the `slice` tool.
- **Type:** feature
- **Problem:** several filaments can be listed, but nothing says which part prints in which. Multi-colour only works with a 3MF that was already painted.
- **Build:** a `filament` per part in `placements`, written as a 3MF with per-object extruder instead of plain STLs.

### 21. Keep per-object settings, modifiers and paint through `pack` and `placements`

- **Status:** partly done, merged 2026-11-30 (`449211e`): a single one-plate Orca/Bambu project made for the same bed is now sliced as the file itself with only its transforms rewritten, so negative parts survive (verified by a real slice). Left: multi-plate projects and projects for another bed still lose modifiers and paint; paint and per-object settings surviving was not checked on a real painted file.
- **Type:** feature (follows item 3)
- **Problem:** these layouts re-write parts as plain STL, so per-object settings, painted supports, seams and colours are lost.
- **Build:** write the placed plate as a 3MF that changes only each object's transform, keeping everything else in the file.

### 22. Print options: timelapse, speed mode, skip object

- **Type:** feature
- **Problem:** timelapse is hard-coded off. Print speed (silent / standard / sport / ludicrous) and skipping a failed object mid-print aren't available.
- **Build:** `timelapse` on `start_print`; `set_print_speed`; `skip_objects` using the object ids in the sliced file.

### 23. Packing ignores the prime tower and brims

- **Type:** bug (*unverified*)
- **Where:** `agentslicer/slicer/layout.py`, `pack` and `check`
- **Problem:** `pack` places bounding boxes only. With several filaments the prime tower isn't reserved, and brims wider than the spacing merge.
- **Fix:** reserve the tower's footprint when more than one filament is used, and add the brim width to the spacing.

### 24. `check_progress` only knows the P2S camera

- **Type:** bug / feature
- **Where:** `agentslicer/render/preview.py`, `render_camera` (`camera_name="p2s"`, `bed=(256, 256)`)
- **Problem:** on any other printer the expected render is drawn with the P2S lens and bed, so it won't line up.
- **Fix:** pick the camera model from the printer's model, take the bed from the sliced file, and say plainly when there is no calibration for that model.

### 25. Previews by filament

- **Status:** done, merged 2026-11-30 (`e15e263`): `preview(color_by="filament")`, per-filament numbers and filament-change counts in `analyze_print`, and an automatic by-filament preview for multi-filament slices. Checked on a real two-filament slice, prime tower included.
- **Type:** feature
- **Problem:** previews colour by feature only. A multi-colour print can't be checked for which colour goes where.
- **Build:** track tool changes in `render/gcode.py` and add a `color_by="filament"` option.

## Tier 4: wider scope

### 26. Calibration prints

- **Type:** feature
- **Problem:** none of Orca's calibration tests (flow rate, pressure advance, temperature tower, retraction, max volumetric speed) can be made.
- **Build:** start with temperature tower and flow rate; an agent that can read the camera could guide the user through reading the result.

### 27. Layer features

- **Type:** feature
- **Problem:** no pause at a layer, colour change at a layer, or variable layer height.
- **Build:** pause and colour change as per-layer custom G-code written into the project 3MF.

### 28. More live control

- **Type:** feature
- **Problem:** no nozzle or bed temperature, fans or homing. (AMS load/unload is in item 8.)
- **Build:** each as its own tool, all behind the user's OK, since they heat or move the printer.

### 29. Verify the printer's certificate

- **Type:** security
- **Where:** `agentslicer/bridge/bambu.py` (MQTT, FTPS, RTSPS all skip verification)
- **Problem:** anyone on the LAN who can intercept the connection gets the access code.
- **Fix:** verify against Bambu's device CA, as Orca's network plugin does, with an opt-out for printers where that fails.

## Tier 5: small fixes

Each is small; batch them.

**Status (2026-11-30, `a25d12a`):** fixed in one batch, each checked against Orca v2.5.3's source: idle step 255, manual `ams_slots` on an AMS HT, `external_spool=true` mappings, readable errors for a slice timeout and a non-3MF file, the missed final frame, the filament library (1,063 other-brand filaments now listed under `library` and usable in `slice`), and cleanup of the old `placed` folder. None of the printer-side ones were tried on a printer. Still open below: uploads piling up on the printer, a new connection per call, Orca warnings other than NON_CRITICAL, and the filament/printer compatibility check. `set_ams_filament` doesn't take library names yet.

- **Done (2026-11-30):** ~~Projects saved by a newer slicer fail with no reason given~~: found while testing item 11. Orca's CLI refuses a 3MF with a newer file version and only says "run found error". `slice_models` now retries with `--allow-newer-file`, adds a warning to `orca_warnings`, and puts the log's error lines into every slice error.
- **Some Orca warnings may be dropped** (*unverified*): only lines matching "NON_CRITICAL slicing warnings" are read from Orca's log. Path conflicts between objects, parts outside the plate and filament temperature mismatches may be logged differently and lost. `agentslicer/slicer/orca.py`, `_slicing_warnings`.
- **Filament and printer compatibility isn't checked** (*unverified*): a filament profile for one nozzle size can be combined with a machine profile for another. Check `compatible_printers` before slicing.
- **Idle step reads "unknown (255)"** (*unverified*): some Bambu firmware reports `stg_cur` 255 when idle. Treat it as no step. `agentslicer/bridge/bambu.py`, `summarize`.
- **Manual `ams_slots` on an AMS HT:** the fallback `ams_mapping2` uses `slot // 4`, which is wrong for tray indexes from 128. `agentslicer/bridge/bambu.py`, `start_print`.
- **`external_spool=true` sends empty mappings** (*unverified*): the planned path sends `-1` and `{255, 0}` for the external spool; the flag sends `[]`. Make them the same.
- **Done (`176172d`):** ~~3MF units and non-printable items ignored~~: units are honoured and `printable=\"0\"` items skipped.
- **Slice timeout and bad zip give raw errors:** `subprocess.TimeoutExpired` and `zipfile.BadZipFile` aren't in `_readable`'s list. `agentslicer/server.py`.
- **`check_progress` image name is reused:** the same path is rewritten for the same layer, against the rule that a shown image never changes. Before layer 1 it also shows layer 1 as expected.
- **Uploads pile up on the printer:** every `start_print` uploads again and nothing is removed from the printer's storage.
- **A new connection per call:** every status read opens MQTT and sends `pushall`. Bambu advises against frequent `pushall` on P1 and A1 printers (*unverified* there). Reuse the monitor's connection when it is running.
- **A final frame can be missed:** the monitor skips a frame when one is already being captured, including the one on finish or fail. `agentslicer/bridge/monitor.py`, `_grab`.
- **Generic filaments can't be chosen:** `OrcaFilamentLibrary` is unpacked but `list_profiles` reads only the Bambu manifest.

## What already works well

Kept here so the roadmap doesn't trade these away.

- Slicing goes through Orca's own CLI, so output and all 600+ settings match the app.
- AMS matching is a faithful port of Orca's, so it picks the same slots as the Print dialog.
- Orca's own "needs support" check is surfaced, and the skill tells agents not to guess.
- `find_settings` finds settings by problem ("stringing", "warping"), which Orca can't do.
- `check_progress` puts the live camera next to the expected print from the same viewpoint; Orca has nothing like it.
- `pack` fits parts on one plate where Orca's CLI arrange spills to a second.
- Nothing is configured twice: profiles and printers come from the user's Orca install.
