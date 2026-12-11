---
name: agentslicer
description: Slice 3D models with OrcaSlicer, inspect the result, and print on a Bambu Lab printer over LAN using the agentslicer MCP tools. Use when the user wants to slice an STL/3MF/STEP/OBJ, tune print settings, check a print for problems, start, watch or stop a print, or ask what their printer is doing.
---

# AgentSlicer

The `agentslicer` MCP tools sit on top of the user's own OrcaSlicer: profiles,
printers (IP, serial, access code) and filament ids all come from their Orca
install. Nothing to configure here. If a printer tool says no printer is found,
the user must connect it in Orca's Device tab (LAN mode) first.

## Safety rules (never skip)

- Never start a print, or anything that heats or moves the printer
  (`start_print`, `resume_print`), without the user's explicit OK **in this
  conversation** for this specific job.
- Before `start_print`: call `camera_frame` and look. The bed must be empty and
  the right plate installed. Tell the user what you saw.
- Say which printer, file, plate, filament and AMS slots you will use, plus the
  estimated time and weight, and wait for "yes". Read the `used` blocks back in
  that message: from `slice`, the machine, nozzle, process, filaments and bed
  type; from `start_print`, timelapse and the calibrations. Name anything whose
  source is not "caller" as picked for them ("printer" = read from the actual
  printer, "orca" = their saved choice in OrcaSlicer, "default" = a fallback),
  and repeat any `orca_skipped` or `printer_skipped` reason.
- Never pass `accept_ams_warnings=true`, or pass a refused plan back as
  `ams_slots`, on your own: show the user the warnings first and get their OK.
  A wrong-printer or wrong-nozzle refusal has no override: re-slice.
- `pause_print` and `stop_print` are always allowed. Not sure what you see:
  `pause_print`, show the user the camera frame and ask. Sure something is
  wrong (spaghetti, detached part, crash), or the user asks: `stop_print`,
  which cannot be undone. Say what you saw either way.
- `resume_print` only with the user's OK for this paused print
  (`user_confirmed=true`), after they have seen why it was paused.
- `load_filament` and `unload_filament` heat the nozzle and move filament: only
  with the user's OK for that load or unload (`user_confirmed=true`), naming the
  slot. Never to "tidy up" on your own.

## Filament in the printer

- **The user loads or swaps a spool:** record it with
  `set_ams_filament(slot, filament, color)` (slot 0 = AMS 1 slot 1;
  `external_spool=true` for the spool holder) so the printer, the slice and the
  AMS matching all know what is there. Bambu spools with an RFID tag set
  themselves and can't be changed. Only change slots the user told you about.
- **Before slicing for a printer:** pass `printer` to `slice` and leave
  `filaments` out. The filament profile and colour are then the spool loaded in
  that printer: the tray feeding the nozzle, else the first loaded tray. Read
  `used.filaments` back: the tray it named, why (`picked_because`), the other
  loaded trays (`other_trays`) and, when set, `printer_skipped` (that tray has no
  filament set or no profile for this machine, so Orca's saved filament or the
  default was used: ask the user). Want another spool, or a model with several
  filaments: pass `filaments` and `filament_colors` yourself, one per slot.
- **Will the spool last?** `plan_ams_mapping` and `start_print` warn when a
  tray holds less than the plate needs. Only spools that report what is left do
  (Bambu RFID spools with `ams_settings`' `remaining_estimate` on); for any
  other spool, ask the user if a long print is at stake.
- **Feeding and pulling back:** `load_filament(slot=...)` or
  `load_filament(external_spool=true)`, and `unload_filament()`, each with the
  user's OK. They take a minute or two: watch `step` in `printer_status`.
- **AMS behaviour:** `ams_settings()` shows read-on-insert, read-on-power-up,
  remaining estimate, auto refill and air-print detection; pass one to change it
  when the user asks. Null means the printer doesn't report it.
- **Pressure advance:** `ams_k_profile(slot=...)` lists the printer's saved K
  profiles for the filament in a slot; `cali_idx=N` selects one, -1 the default.

## Several printers

`list_printers` shows the printers connected in Orca and which one is selected
there; that one is the default for every tool. With more than one:

- Call `list_printers(status=true)` to see each printer's state, current job,
  nozzle size and loaded filaments (type and colour per tray). A printer with
  `reachable: false` is off or offline; the others are still listed. Pick the
  idle one with the right filament, or ask the user.
- Say which printer you will use, by name, before slicing and again before
  printing.
- Pass that `printer` to `slice` (the machine profile then matches its model and
  installed nozzle; `used.machine.source` is "printer") and to every printer
  tool: `printer_status`, `camera_frame`, `plan_ams_mapping`, `start_print`,
  `check_progress`, `pause_print`, `stop_print`, `monitor_events`... Leaving it
  out anywhere means the printer selected in Orca, which may be another one.
- If `used.machine.printer_skipped` is set, the printer could not be read and the
  machine came from Orca or a default: tell the user, and check it is the right
  model and nozzle before printing (`start_print` refuses a mismatch).
- Each printer has its own monitor. `start_print` starts the one for the printer
  it printed on; `monitor_events(printer=...)` reads one printer's events, and
  its sequence numbers are per printer.

## Slicing workflow

1. `list_profiles` for machine / process / filament names (filter with
   `contains`, e.g. "@BBL P2S"). Whatever you leave out of `slice` (machine,
   process, filaments, bed_type) follows the user's own OrcaSlicer setup: the
   printer selected there and the process, filament and plate last used with
   it. Without a saved choice: P2S 0.4 nozzle, the machine's default process
   and PLA, Supertack. Pass a value only when the user asked for it or the job
   needs it (e.g. the filament that is actually loaded).
   **Check the plate first** (see "Bed plate check"): bed type sets the bed
   temperatures in the G-code, so a wrong one found later means a re-slice.
2. Before slicing for a printer, pass `printer` to `slice` and leave `filaments`
   out: the filament and its colour then match the spool loaded there (see
   "Filament in the printer"), and AMS matching finds it again. Passing
   `filaments` yourself: also pass the loaded spool colours as `filament_colors`
   (from `printer_status`).
3. `slice(models=[absolute paths], ..., overrides={...})`. Only use setting keys
   you got from `find_settings`; an unknown key fails the slice. For a project
   `.3mf` (MakerWorld downloads), the maker's own print settings (supports,
   walls, infill, seam...) are kept by default and listed in `kept_from_model`:
   tell the user, and don't drop them unless asked. A `kept_note` without
   `kept_from_model` means the file's base profile is unknown here, so none of
   its settings were applied: tell the user. Every slice writes a new, uniquely
   named file; always use the `file` the slice returned.
   A project `.3mf` also returns `model_wants`: the filaments it was made for
   (slot, type, colour, used or not), its printer, nozzle and bed type. Tell the
   user what it needs and read every `model_warnings` sentence to them. Pass one
   filament profile per used slot, with the same material types, and the
   colours as `filament_colors`. A model that prints in more filaments than you
   gave is refused with the slots and types it needs: ask the user which
   spools to use, then slice again. Don't pass `keep_model_filaments=true`
   unless the user wants the file's own filament settings for those slots.
4. **Show the user the previews.** `slice` returns an iso preview of the
   toolpaths (`preview_image`) and a plate view of the whole bed with each part
   labelled where it sits (`plate_image`). Always put both in your reply as
   Markdown images with their absolute paths, e.g. `![plate](/abs/path.png)`,
   so the user sees what will print before deciding. Do the same for any
   `preview` you discuss. For a multi-colour print also show the by-filament
   preview (`filament_preview_image` from `slice`, or
   `preview(color_by="filament")`), so the user can check which colour prints where.
5. **Plate layout.** Several parts are arranged by Orca by default. If `slice`
   returns `plate_warning`, the file has more than one plate (Orca put some
   parts on plate 2+, or the project has several plates). Each plate is a
   separate print job: `plates_detail` gives every plate's print time, weight,
   filaments and parts, `total` their sum, and the top-level `print_time`,
   `weight_g` and `filaments` are plate 1 only, so quote per-plate numbers and
   the total, never plate 1's as the whole job. Show every plate view
   (`plate_images`; `plate_images_note` names plates beyond the first 6, render
   those with `preview(view="plate", plate=N)`). Print them one at a time with
   `start_print(plate=N)`, each with its own bed check and OK;
   `sliced_info(file, plate=N)` and `plan_ams_mapping(file, plate=N)` give one
   plate's numbers and spools. Tell the user and,
   when they want one plate, re-slice with `arrange="pack"` (tight packing onto
   one plate; lower `spacing`, default 3 mm, packs tighter) or exact
   `placements`. To lay out a plate yourself, call `plate_layout(models)` for
   the bed size and each part's footprint, then
   `slice(models, placements=[{"x", "y", "rotation"}, ...])`, one entry per
   part in `plate_layout`'s order. `arrange="off"` keeps a 3MF's own layout.
   Each placement may also change the part itself:
   - `"scale"`: `1.5`, or `[x, y, z]` per axis of the file.
   - `"mirror"`: `"x"`, `"y"` or `"z"` (a left-hand version of a right-hand part).
   - `"rotate_x"` / `"rotate_y"` (degrees) to lay it on another face:
     `rotate_x=90` puts the front (-Y) face on the bed, `-90` the back,
     `rotate_y=90` the right (+X) face, `-90` the left, `180` the top.
   - `"filament"`: the slot in `filaments` it prints in (1 = first). Pass one
     profile per slot and `filament_colors`; a slot you didn't give is an error.
   Order: scale, mirror, rotate_x, rotate_y, then `rotation` about Z; the part
   then sits on the bed with its footprint centred on `x`, `y`. For
   `arrange="pack"`, or to see the new sizes first, pass the same keys (without
   x, y, rotation) as `parts`, one entry per part (`{}` for an unchanged one):
   `plate_layout(models, parts=[{"scale": 2}, {"rotate_x": 90, "filament": 2}])`
   returns the transformed sizes and a `packed` layout that already carries
   them, ready for `slice(placements=packed)`.
   A project 3MF keeps everything (modifiers, negative parts, per-object
   settings, paint, colours) under `pack` or `placements` only when it is the
   one model, was saved for this printer's bed with one plate, and its parts
   are just moved and turned about Z; the result then says
   `layout_kept_project`. Any scale, mirror, `rotate_x`/`rotate_y` or
   `filament`, a second model, or another bed re-writes the parts as plain
   meshes: modifiers and support blockers or enforcers are dropped (listed in
   `layout_warnings`: tell the user), the file's colours are lost
   (`model_warnings`), and a 3MF with a negative part is refused: slice that
   one with `arrange="orca"` or `"off"` instead.
   Check the plate view before printing.
6. **Lint the model.** Before the first slice of a new model, run
   `check_model(models, filament=...)` and read every error and warning to the
   user (holes, inside-out faces, self-intersections, nested shells, floating
   pieces, too-thin walls, gaps that fuse, poor bed contact, tipping, warping,
   wrong unit, too big). Pass the filament so warping is judged for it. Don't
   slice past an error without the user's OK; for bed_contact, tipping or
   warping, suggest a brim (`overrides={"brim_type": "outer_only"}`) or a better
   face down.
6b. **Supports.** Never tell the user a part "doesn't need support" from
   overhang counts in `analyze_print`; they can't show that. Orca's own check is
   authoritative. If `slice` returns `needs_support: true` (Orca's own check found
   floating regions, a cantilever or large overhangs with support off), never
   just print it: tell the user, then re-slice with
   `overrides={"enable_support": "1"}` (or re-orient) and show the new preview.
   Also read every `orca_warnings` entry and pass it on.
7. Check the result: `analyze_print` (bridge, overhang and support layers,
   first layer footprint, seams; a `solid_infill_warning` means the inside prints
   solid instead of as infill: read its text to the user and fix the cause) and `preview` (iso, top, plate, or a single layer). Fix problems with
   overrides and slice again rather than printing a known-bad slice.
8. `plan_ams_mapping` to show which spool each filament will use; resolve any
   warning (no matching type, colour far off, spool under 10%, a spool that
   holds less than the plate needs) with the user.
   If the user says a slot holds something else than the printer reports (a new
   spool, wrong colour), fix it with `set_ams_filament(slot, filament, color)`
   (slot 0 = AMS 1 slot 1; `external_spool=true` for the external spool), then
   plan again. Only change slots the user told you about.

## The user's own presets

## Bed plate check

Before slicing, check the plate on the bed against the bed type the slice will
use (the one you pass, else the user's last choice in Orca; `slice` reports it
in `used.bed_type`).

1. `chamber_light(on=true)`, then `camera_frame`.
2. Answer one question only: does the bed look like that plate? Yes, no, or
   can't tell.
   - Supertack (`supertack`): a bright, saturated blue sheet. This is the one
     case the camera shows reliably: blue means Supertack, any other colour
     means not Supertack.
   - Every other plate (`cool`, `textured_cool`, `engineering`, `smooth_pei`,
     `textured_pei`, third-party and double-sided sheets): don't try to tell
     them apart. They look alike on camera, so the answer is "can't tell"
     unless the bed is clearly blue (then: no).
3. The camera never decides. Yes: carry on and say so ("the bed looks like the
   blue Supertack plate the slice uses"). No or can't tell (dark frame, colour
   cast, bed covered, a look-alike plate): ask the user which plate is on the
   bed, and slice with their answer as `bed_type`.

`list_profiles` returns `system` and `custom`: the user's own filament and process
presets from Orca (e.g. their tuned "OVERTURE PLA Basic @Bambu Lab P2S 0.4 nozzle"
or "0.20mm Gridfinity Bins @BBL P2S"). When the user names a brand or a job that a
custom preset matches, use it for `slice`, `find_settings` and `set_ams_filament`
rather than a generic system preset, and say which one you used.

For filaments it also returns `library`: Orca's filament library of other brands
(Overture, eSUN, Polymaker, Elegoo...). Look there when the user's brand has no
system or custom preset: search by brand or material (`contains="Overture"`), since
the ones ending "@System" fit every printer and don't match a printer name. Prefer
one made for the user's printer ("... @BBL P2S") over the "@System" one, and a
custom preset over both. `slice` and `set_ams_filament` take them by name.

## Finding settings

`find_settings` covers all of Orca's 600+ settings:
- no args: Orca's tabs and pages (process / filament / machine)
- `page` (+ `kind`): every setting on a page
- `search`: names, groups and Orca's descriptions; problem words work
  ("stringing", "warping", "stronger", "supports easier to remove", "seam")
- `keys`: type, unit, range, allowed values, default and the profile's value

Common fixes: stringing -> retraction_length, nozzle_temperature, wipe;
warping -> brim_type/brim_width, bed temperature, raft_layers; weak parts ->
wall_loops, sparse_infill_density; hard-to-remove supports ->
support_top_z_distance, support_interface_spacing.

## Printing and watching

- Timelapse and the calibrations (bed leveling, flow, nozzle offset) default to
  what the user last chose in Orca's Print dialog for this printer. Call
  `start_print(file)` without `user_confirmed` first: nothing starts, and the
  result's `used` block shows each option and its source. Tell the user, then
  start. Pass `timelapse` or a calibration only when the user asked for it.
- `start_print(file, user_confirmed=true)` re-uploads the file every time and
  maps AMS slots automatically. It returns `error: "not started, ..."` instead
  of printing when:
  - the file was sliced for another printer model or nozzle size: slice again
    with this printer's machine profile, don't work around it.
  - a filament has no matching spool, or the AMS plan has any warning (colour
    far off, spool under 10%, two filaments on one spool). The result holds the
    plan: show it to the user. If they want it as it is, call again with the
    returned `ams_slots` or `accept_ams_warnings=true`; otherwise fix the spool
    (`set_ams_filament`, load another) and call again.
- Your own `ams_slots` or `external_spool=true` is not checked for warnings, so
  only pass them with a mapping the user has seen.
- If the result has `warnings`, a check could not run (older file without a
  printer id, printer not reporting its nozzle): tell the user which.
- `start_print` starts the background watcher itself. It does not look at the
  print: **you** must. Call `check_progress` after the first layer and then
  every few minutes while you can (use your environment's scheduling or loop
  feature if it has one). Spaghetti, webbing/stringing between parts, a
  detached or shifted part, or a missing section: `stop_print` and tell the
  user what you saw. If it only might be one of those (dark or blurry frame,
  a shadow, something you can't name): `pause_print`, show the user the frame
  and let them decide between `resume_print` and `stop_print`. Both refuse
  with a reason when the printer's state doesn't fit (pause needs RUNNING,
  resume needs PAUSE).
- If you can't keep checking (your turn is ending, no scheduling), say so
  plainly: "No one is watching this print except the printer's own spaghetti
  detector." Never imply you are watching when you aren't.
- `monitor_events(since_seq, printer)` lists one printer's state/step/layer
  changes, errors and saved camera frames since you last looked. If that
  printer has no monitor, the error names the printers that are being watched.
- `check_progress` returns the live camera frame next to a render of what the
  print should look like at the current layer, from the same viewpoint: compare
  them to spot failures. Pass the file the print was started from. If the
  printer is running a different job (`file_matches: false`) or hasn't reached
  layer 1, you get the camera frame only: say so, don't judge the print from it.
- Errors come explained: `error_text` for the print error code, and each
  entry of `errors` (the printer's HMS messages) has a `level` and a `text`.
  Explain them in plain words and suggest the fix. A `text` of null means no
  explanation is known: give the user the `code`, don't guess its meaning.
- `clear_error` only dismisses the error message; it does not resume a paused
  print. Use `resume_print` for that.

## Upload times out: send the file over HTTP instead

**Symptom:** `start_print` fails before starting with `TimeoutError: ... The
handshake operation timed out`, and retries fail the same way, while
`printer_status`, `chamber_light` and `camera_frame` still work. The printer's
FTPS upload service (port 990) has frozen: the port accepts connections but
never answers. It stayed frozen for a week on a P2S.

**Don't ask the user to restart the printer.** Use this route straight away,
after the usual checks (bed and plate on camera, AMS plan) and the user's OK
for this job. It worked every time it was tried (P2S, Dec 2026).

The printer can download the job itself: send the same `project_file` command
`start_print` sends, with an `http://` URL on this computer in place of
`ftp://`. This computer and the printer must be on the same LAN.

1. Serve the sliced file from an empty scratch folder. Keep the `.gcode.3mf`
   ending:
   `cp FILE.gcode.3mf DIR/ && cd DIR && python3 -m http.server 8765 --bind 0.0.0.0`
   (in the background). This computer's LAN IP: `ipconfig getifaddr en0` on a
   Mac.
2. Send the command through agentslicer's own printer connection:
   `uvx --from agentslicer@0.2.0 python -I send.py DIR/NAME.gcode.3mf http://IP:8765 LayerDaddy 1`

   ```python
   # send.py FILE BASE_URL PRINTER PLATE
   import hashlib, sys
   from pathlib import Path
   from agentslicer.server import _printer, plan_ams_mapping
   from agentslicer.bridge.ams import tray_address
   from agentslicer.bridge.bambu import bed_type_of, job_name
   f, base, printer, plate = Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4])
   plan = plan_ams_mapping(str(f), plate=plate, printer=printer)
   assert not plan["warnings"], plan["warnings"]   # same rule as start_print
   mapping = [m["tray_index"] for m in plan["mapping"]]
   ack = _printer(printer).request({"print": {
       "sequence_id": "0", "command": "project_file",
       "param": f"Metadata/plate_{plate}.gcode",
       "file": f.name, "url": f"{base}/{f.name}",
       "subtask_name": job_name(f), "project_id": "0", "profile_id": "0",
       "task_id": "0", "subtask_id": "0",
       "md5": hashlib.md5(f.read_bytes()).hexdigest().upper(), "cfg": "0",
       "timelapse": False, "bed_type": bed_type_of(f), "bed_leveling": False,
       "auto_bed_leveling": 2, "extrude_cali_flag": 2, "flow_cali": False,
       "nozzle_offset_cali": 2, "vibration_cali": False, "layer_inspect": True,
       "use_ams": True, "ams_mapping": mapping,
       "ams_mapping2": [tray_address(s) for s in mapping]}},
       wait_for=lambda d: d.get("print", {}).get("command") == "project_file"
                          and "result" in d["print"], timeout=30)
   print(ack["print"].get("result"), ack["print"].get("reason"))
   ```

   Every field except `url` is what `start_print` sends (2 = "auto" for the
   calibrations, as Orca's defaults). Use the user's timelapse and calibration
   choices if they differ.
3. Check: the script prints `SUCCESS`, the server log shows a `HEAD` and a
   `GET ... 200` from the printer's IP, and `printer_status` says `RUNNING`.
4. Stop the server once the `GET` is done (`lsof -ti tcp:8765 -sTCP:LISTEN |
   xargs kill`), and delete the copy.
5. This route skips `start_print`'s checks and watcher: check the file was
   sliced for this printer and nozzle yourself, and call `start_monitoring`.

Not yet tried: a plan that uses the external spool, and a macOS firewall that
blocks the printer's download (then no `GET` appears in the log).
